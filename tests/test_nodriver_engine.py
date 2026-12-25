"""Unit tests for the nodriver engine path and NodriverBrowserManager."""

import json

import pytest

from curlwright.domain import BypassFailure, CurlRequest, FetchResponse
from curlwright.executor import RequestExecutor
from curlwright.infrastructure.nodriver_manager import NodriverBrowserManager


class FakeNodriverManager:
    def __init__(self, response: FetchResponse, *, cookie_names=None, html=""):
        self._response = response
        self._cookie_names = cookie_names or []
        self._html = html
        self.context = None

    async def initialize(self):
        return None

    async def fetch(self, request, *, timeout_ms):
        return self._response, self._cookie_names, self._html

    async def close(self):
        return None


def _executor(tmp_path):
    return RequestExecutor(
        timeout=5,
        persist_cookies=False,
        engine="nodriver",
        profile_dir=str(tmp_path / "profile"),
        artifact_dir=str(tmp_path / "artifacts"),
        bypass_state_file=str(tmp_path / "state.json"),
    )


@pytest.mark.asyncio
async def test_nodriver_success_returns_result(tmp_path):
    executor = _executor(tmp_path)
    executor.browser_manager = FakeNodriverManager(
        FetchResponse(
            status=200, headers={}, body="<html>real content</html>", url="https://example.com/"
        ),
        cookie_names=["cf_clearance"],
    )
    request = CurlRequest(url="https://example.com/")

    result = await executor._execute_request(request)

    assert result.outcome.kind == "success"
    assert result.response.status == 200
    assert "real content" in result.response.body


@pytest.mark.asyncio
async def test_nodriver_blocked_raises_bypass_failure_and_writes_artifact(tmp_path):
    executor = _executor(tmp_path)
    executor.browser_manager = FakeNodriverManager(
        FetchResponse(
            status=403,
            headers={},
            body="<title>Just a moment...</title>",
            url="https://example.com/",
        ),
        html="<title>Just a moment...</title>",
    )
    request = CurlRequest(url="https://example.com/")

    with pytest.raises(BypassFailure) as excinfo:
        await executor._execute_request(request)

    assert excinfo.value.assessment.outcome != "clear"
    assert excinfo.value.artifact_dir is not None


class _FakeCookies:
    def __init__(self, names=None):
        self._names = names or []

    async def get_all(self):
        return [type("Cookie", (), {"name": name})() for name in self._names]


class _FakeTab:
    def __init__(
        self,
        *,
        contents,
        href="https://dest.example/final",
        target_url="",
        fetch_result=None,
        nav_status=200,
    ):
        self._contents = list(contents)
        self._href = href
        self.url = target_url
        self._fetch_result = fetch_result
        self._nav_status = nav_status
        self.evaluated_scripts = []
        self.reloaded = 0

    async def get_content(self):
        if len(self._contents) > 1:
            item = self._contents.pop(0)
        else:
            item = self._contents[0]
        if isinstance(item, Exception):
            raise item
        return item

    async def reload(self):
        self.reloaded += 1

    async def evaluate(self, script, *, await_promise=False, return_by_value=False):
        self.evaluated_scripts.append(script)
        if script == "window.location.href":
            if isinstance(self._href, Exception):
                raise self._href
            return self._href
        if "getEntriesByType('navigation')" in script:
            if isinstance(self._nav_status, Exception):
                raise self._nav_status
            return self._nav_status
        if isinstance(self._fetch_result, Exception):
            raise self._fetch_result
        if callable(self._fetch_result):
            return self._fetch_result(script)
        return self._fetch_result


class _FakeBrowser:
    def __init__(self, tab, cookie_names=None):
        self._tab = tab
        self.cookies = _FakeCookies(cookie_names)
        self.requested_urls = []

    async def get(self, url):
        self.requested_urls.append(url)
        return self._tab

    def stop(self):
        return None


def _manager_with_tab(tmp_path, tab, cookie_names=None) -> NodriverBrowserManager:
    manager = NodriverBrowserManager(profile_dir=str(tmp_path / "profile"))
    manager._browser = _FakeBrowser(tab, cookie_names=cookie_names)
    return manager


@pytest.mark.asyncio
async def test_nodriver_cross_origin_redirect_fetches_settled_tab_url(tmp_path):
    final_url = "https://dest.example/final"
    tab = _FakeTab(
        contents=["<html><body>final destination</body></html>"],
        href=final_url,
        fetch_result=lambda script: json.dumps(
            {
                "url": final_url,
                "status": 200,
                "headers": {"content-type": "text/html"},
                "body": "<html><body>final destination</body></html>",
            }
        ),
    )
    manager = _manager_with_tab(tmp_path, tab, cookie_names=["cf_clearance"])
    request = CurlRequest(url="https://origin.example/redirect", follow_redirects=True)

    response, cookies, html = await manager.fetch(request, timeout_ms=5000)

    assert response.status == 200
    assert response.url == final_url
    assert response.headers == {"content-type": "text/html"}
    assert "final destination" in response.body
    assert cookies == ["cf_clearance"]
    assert "final destination" in html
    fetch_scripts = [s for s in tab.evaluated_scripts if "await fetch(" in s]
    assert len(fetch_scripts) == 1
    assert json.dumps(final_url) in fetch_scripts[0]


@pytest.mark.asyncio
async def test_nodriver_without_follow_redirects_raises_on_fetch_error(tmp_path):
    tab = _FakeTab(
        contents=["<html><body>final destination</body></html>"],
        href="https://dest.example/final",
        fetch_result=json.dumps(
            {
                "url": "https://origin.example/redirect",
                "status": 0,
                "headers": {},
                "body": "",
                "error": "TypeError: Failed to fetch",
            }
        ),
    )
    manager = _manager_with_tab(tmp_path, tab)
    request = CurlRequest(url="https://origin.example/redirect", follow_redirects=False)

    with pytest.raises(RuntimeError, match="TypeError: Failed to fetch"):
        await manager.fetch(request, timeout_ms=5000)

    fetch_scripts = [s for s in tab.evaluated_scripts if "await fetch(" in s]
    assert json.dumps("https://origin.example/redirect") in fetch_scripts[0]


@pytest.mark.asyncio
async def test_nodriver_falls_back_to_navigated_document_when_fetch_fails(tmp_path):
    final_url = "https://dest.example/csp-locked"
    tab = _FakeTab(
        contents=["<html><body>rendered content</body></html>"],
        href=final_url,
        fetch_result=json.dumps(
            {
                "url": final_url,
                "status": 0,
                "headers": {},
                "body": "",
                "error": "TypeError: Failed to fetch",
            }
        ),
        nav_status=200,
    )
    manager = _manager_with_tab(tmp_path, tab)
    request = CurlRequest(url="https://origin.example/start", follow_redirects=True)

    response, _, html = await manager.fetch(request, timeout_ms=5000)

    assert response.status == 200
    assert response.url == final_url
    assert response.body == "<html><body>rendered content</body></html>"
    assert html == response.body


@pytest.mark.asyncio
async def test_nodriver_falls_back_when_evaluate_raises_during_navigation(tmp_path):
    final_url = "https://dest.example/after-nav"
    tab = _FakeTab(
        contents=["<html><body>after nav</body></html>"],
        href=final_url,
        fetch_result=RuntimeError("Execution context was destroyed"),
        nav_status=0,
    )
    manager = _manager_with_tab(tmp_path, tab)
    request = CurlRequest(url="https://origin.example/start", follow_redirects=True)

    response, _, _ = await manager.fetch(request, timeout_ms=5000)

    assert response.status == 200
    assert response.url == final_url
    assert "after nav" in response.body


@pytest.mark.asyncio
async def test_nodriver_does_not_fall_back_to_challenge_html_on_fetch_error(tmp_path):
    tab = _FakeTab(
        contents=["<html><title>Just a moment...</title></html>"],
        href="https://origin.example/challenge",
        fetch_result=json.dumps(
            {
                "url": "https://origin.example/challenge",
                "status": 0,
                "headers": {},
                "body": "",
                "error": "AbortError: timed out",
            }
        ),
    )
    manager = _manager_with_tab(tmp_path, tab)
    request = CurlRequest(url="https://origin.example/challenge", follow_redirects=True)

    with pytest.raises(RuntimeError, match="AbortError"):
        await manager.fetch(request, timeout_ms=100)


@pytest.mark.asyncio
async def test_nodriver_wait_until_cleared_ignores_transient_navigation_errors(
    tmp_path, monkeypatch
):
    async def _fast_sleep(_seconds):
        return None

    monkeypatch.setattr("curlwright.infrastructure.nodriver_manager.asyncio.sleep", _fast_sleep)

    tab = _FakeTab(
        contents=[
            RuntimeError("frame detached during redirect"),
            "",
            "<html><title>Just a moment...</title></html>",
            "<html><body>cleared</body></html>",
        ],
        href="https://dest.example/cleared",
        fetch_result=json.dumps(
            {
                "url": "https://dest.example/cleared",
                "status": 200,
                "headers": {},
                "body": "<html><body>cleared</body></html>",
            }
        ),
    )
    manager = _manager_with_tab(tmp_path, tab)
    request = CurlRequest(url="https://origin.example/start", follow_redirects=True)

    response, _, _ = await manager.fetch(request, timeout_ms=5000)

    assert response.status == 200
    assert response.url == "https://dest.example/cleared"


def test_nodriver_resolve_fetch_url_respects_method_and_cf_token():
    post_req = CurlRequest(url="https://origin.example/api", method="POST", follow_redirects=True)
    assert (
        NodriverBrowserManager._resolve_fetch_url(post_req, "https://dest.example/other")
        == "https://origin.example/api"
    )

    cf_req = CurlRequest(url="https://origin.example/page", method="GET", follow_redirects=True)
    assert (
        NodriverBrowserManager._resolve_fetch_url(
            cf_req, "https://origin.example/page?__cf_chl_rt_tk=abc"
        )
        == "https://origin.example/page"
    )


@pytest.mark.asyncio
async def test_nodriver_current_url_fallback_chain(tmp_path):
    manager = NodriverBrowserManager(profile_dir=str(tmp_path / "profile"))

    tab_with_target = _FakeTab(
        contents=["<html>ok</html>"],
        href=RuntimeError("evaluate unavailable"),
        target_url="https://dest.example/from-target",
    )
    assert (
        await manager._current_url(tab_with_target, "https://origin.example/")
        == "https://dest.example/from-target"
    )

    tab_blank = _FakeTab(
        contents=["<html>ok</html>"],
        href="about:blank",
        target_url="about:blank",
    )
    assert (
        await manager._current_url(tab_blank, "https://origin.example/")
        == "https://origin.example/"
    )


def test_nodriver_normalize_payload_handles_unexpected_and_error(tmp_path):
    manager = NodriverBrowserManager(profile_dir=str(tmp_path / "profile"))

    payload, err = manager._normalize_payload("not-json", "https://origin.example/")
    assert payload == {"status": 0, "headers": {}, "body": "", "url": "https://origin.example/"}
    assert err == "unexpected fetch payload"

    payload, err = manager._normalize_payload(
        json.dumps({"url": "https://origin.example/", "status": 0, "error": "boom"}),
        "https://origin.example/",
    )
    assert payload["status"] == 0
    assert err == "boom"
