"""Offline solver contract tests: synthetic executables, browser stubs, loopback HTTP."""
from __future__ import annotations

import asyncio
import copy
import http.client
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest


UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/150.0.7871.189 Safari/537.36")
IDENTITY = {
    "ua": UA, "platform": "Win32", "locale": "zh-CN", "languages": ["zh-CN", "zh", "en-US"],
    "accept_language": "zh-CN,zh;q=0.9,en-US;q=0.6", "timezone": "Asia/Shanghai",
    "screen_w": 1536, "screen_h": 864, "viewport_w": 1280, "viewport_h": 720,
    "avail_w": 1500, "avail_h": 824, "dpr": 1.25, "cores": 12, "memory": 16,
    "max_touch_points": 0, "color_depth": 24, "pixel_depth": 24,
    "client_hints": {
        "sec-ch-ua": '"Chromium";v="150", "Recorded Browser";v="150"',
        "sec-ch-ua-platform": '"Windows"', "sec-ch-ua-platform-version": '"15.0.0"',
        "sec-ch-ua-mobile": "?0", "sec-ch-ua-arch": '"x86"', "sec-ch-ua-bitness": '"64"',
        "sec-ch-ua-full-version": '"150.0.7871.189"',
        "sec-ch-ua-full-version-list": '"Chromium";v="150.0.7871.189", "Recorded Browser";v="150.0.7871.189"',
        "sec-ch-ua-model": '""',
    },
}


@pytest.fixture
def solver(monkeypatch):
    path = Path(__file__).resolve().parents[2] / "tools" / "llm-solver" / "server.py"
    spec = importlib.util.spec_from_file_location("llm_solver_identity_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.delenv("GSS_CHROME_PATHS", raising=False)
    monkeypatch.delenv("GSS_CHROME_PATH", raising=False)
    monkeypatch.setattr(module, "CHROME", "/nonexistent/synthetic-browser")
    return module


@pytest.fixture
def binary(tmp_path):
    def make(version="150.0.7871.189", name="browser", product="Google Chrome"):
        path = tmp_path / name
        # This executable supports --version only and has no browser/network behavior.
        path.write_text(f'#!/bin/sh\n[ "$1" = "--version" ] || exit 75\nprintf "%s\\n" "{product} {version}"\n')
        path.chmod(0o755)
        return str(path)
    return make


@pytest.fixture
def configured(solver, binary, monkeypatch):
    path = binary()
    monkeypatch.setenv("GSS_CHROME_PATHS", json.dumps({"150": path}))
    return path


def fail_if_called(*args, **kwargs):
    raise AssertionError("unexpected browser, probe, or upstream call")


def test_registry_selects_matching_browser_over_mismatching_default(solver, binary, monkeypatch):
    selected = binary(name="chrome150", product="Google Chrome for Testing")
    fallback = binary("157.0.8103.78", name="chrome157")
    monkeypatch.setenv("GSS_CHROME_PATHS", json.dumps({"150": selected}))
    monkeypatch.setenv("GSS_CHROME_PATH", fallback)
    result = solver.preflight(IDENTITY)
    assert result["browser"] == {"family": "chromium", "major": 150, "version": "150.0.7871.189", "source": "registry"}
    assert result["schema_version"] == 1
    assert "executable_path" not in result["browser"]
    assert result["identity_fields"] == [key for key in solver.IDENTITY_FIELDS if key in IDENTITY]
    assert selected not in json.dumps(result)


def test_default_browser_is_used_only_when_actual_major_matches(solver, binary, monkeypatch):
    path = binary(product="Chromium")
    monkeypatch.setenv("GSS_CHROME_PATH", path)
    assert solver.preflight({"ua": UA})["browser"]["source"] == "default"
    monkeypatch.setenv("GSS_CHROME_PATH", binary("157.0.8103.78", "newer"))
    with pytest.raises(solver.SolverError) as caught:
        solver.preflight({"ua": UA})
    assert caught.value.status == 409
    assert caught.value.code == "browser_version_mismatch"
    assert caught.value.details == {"expected_major": 150, "actual_major": 157, "source": "default"}


def test_bad_registry_entry_is_authoritative_and_does_not_fall_back(solver, binary, monkeypatch):
    monkeypatch.setenv("GSS_CHROME_PATH", binary())
    monkeypatch.setenv("GSS_CHROME_PATHS", json.dumps({"150": binary("157.0.8103.78", "wrong")}))
    with pytest.raises(solver.SolverError, match="does not match") as caught:
        solver.preflight(IDENTITY)
    assert caught.value.details["source"] == "registry"


@pytest.mark.parametrize("raw", ["not-json", "[]", '{"0150":"/browser"}', '{"150":"relative/browser"}', '{"150":3}'])
def test_invalid_registry_is_structured_service_failure(solver, monkeypatch, raw):
    monkeypatch.setenv("GSS_CHROME_PATHS", raw)
    with pytest.raises(solver.SolverError) as caught:
        solver.preflight(IDENTITY)
    assert caught.value.code == "browser_registry_invalid"
    assert caught.value.status == 503


def test_missing_executable_is_structured_service_failure(solver):
    with pytest.raises(solver.SolverError) as caught:
        solver.preflight(IDENTITY)
    assert caught.value.code == "browser_binary_unavailable"
    assert caught.value.status == 503


def test_probe_cache_rechecks_changed_binary_and_expired_entry(solver, binary, monkeypatch):
    path = binary()
    original = solver.subprocess.run
    calls = []

    def settle_fixture():
        # On macOS, the first execution of a newly written fixture can update
        # ctime. Measure cache hits only after that legitimate identity change.
        original([path, "--version"], capture_output=True, text=True, check=True, timeout=5)

    settle_fixture()

    def run(*args, **kwargs):
        calls.append(args[0])
        return original(*args, **kwargs)

    clock = [100.0]
    monkeypatch.setattr(solver.subprocess, "run", run)
    monkeypatch.setattr(solver.time, "monotonic", lambda: clock[0])
    assert solver.probe_browser(path)["major"] == 150
    assert solver.probe_browser(path)["major"] == 150
    assert len(calls) == 1
    binary("157.0.8103.78")
    settle_fixture()
    # Guarantee a changed stat key even on filesystems with coarse timestamp resolution.
    stamp = os.stat(path).st_mtime_ns
    os.utime(path, ns=(stamp, stamp + 1_000_000_000))
    assert solver.probe_browser(path)["major"] == 157
    assert len(calls) == 2
    clock[0] += solver.PROBE_CACHE_SECONDS + 1
    assert solver.probe_browser(path)["major"] == 157
    assert len(calls) == 3
    assert all(command == [path, "--version"] for command in calls)


def test_probe_failure_does_not_echo_executable_output(solver, binary, monkeypatch):
    path = binary()
    monkeypatch.setattr(solver.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(
        returncode=1, stdout="proxy-password access-token", stderr="session-cookie"))
    with pytest.raises(solver.SolverError) as caught:
        solver.probe_browser(path)
    assert caught.value.code == "browser_probe_failed"
    assert not any(secret in json.dumps(caught.value.payload()) for secret in ("proxy-password", "access-token", "session-cookie"))


@pytest.mark.parametrize("identity,code", [
    (None, "missing_browser_identity"), ({}, "missing_browser_identity"),
    ({"locale": "en-US"}, "missing_browser_identity"), ({"ua": ""}, "missing_browser_identity"),
    ({"ua": "Firefox/160.0"}, "unsupported_browser_family"),
    ({"ua": UA + " Edg/150.0.1.2"}, "unsupported_browser_family"),
    ({"ua": UA + " OPR/150.0.1.2"}, "unsupported_browser_family"),
    ({"ua": "Mozilla/5.0 CriOS/150.0.1.2 Safari/604.1"}, "unsupported_browser_family"),
])
def test_missing_or_unsupported_identity_rejected_before_probe_or_browser(solver, monkeypatch, identity, code):
    monkeypatch.setattr(solver, "probe_browser", fail_if_called)
    with pytest.raises(solver.SolverError) as caught:
        asyncio.run(solver.solve_passive("synthetic-sitekey", "", "", "", identity))
    assert caught.value.code == code


@pytest.mark.parametrize("update", [
    {"cores": True}, {"cores": 3.5}, {"memory": float("nan")}, {"avail_h": 865},
    {"avail_w": 1600}, {"max_touch_points": -1}, {"color_depth": 0}, {"pixel_depth": 0},
    {"languages": "en-US,en"}, {"languages": ["en-US;q=0.8"]},
    {"accept_language": "en-US\r\nAuthorization: secret"}, {"timezone": "Not/A_Timezone"},
    {"client_hints": []}, {"client_hints": {"Authorization": "secret"}},
    {"client_hints": {"sec-ch-ua-mobile": "true"}},
    {"client_hints": {"sec-ch-ua": '"Chromium";v="150",garbage'}},
])
def test_malformed_supplied_fields_fail_before_probe(solver, monkeypatch, update):
    monkeypatch.setattr(solver, "probe_browser", fail_if_called)
    with pytest.raises(solver.SolverError) as caught:
        solver.preflight({**IDENTITY, **update})
    assert caught.value.status == 400
    assert caught.value.code == "invalid_browser_identity"


@pytest.mark.parametrize("hints", [
    {"sec-ch-ua": '"Chromium";v="157"'},
    {"sec-ch-ua-full-version": '"157.0.8103.78"'},
    {"sec-ch-ua-full-version-list": '"Google Chrome";v="157.0.8103.78"'},
])
def test_conflicting_hints_fail_before_probe(solver, monkeypatch, hints):
    monkeypatch.setattr(solver, "probe_browser", fail_if_called)
    with pytest.raises(solver.SolverError) as caught:
        solver.preflight({"ua": UA, "client_hints": hints})
    assert caught.value.status == 409
    assert caught.value.code == "browser_identity_mismatch"


def test_ua_only_identity_is_supported_without_inventing_hardware(solver, configured):
    result = solver.preflight({"ua": UA})
    assert result["identity_fields"] == ["ua"]
    assert result["browser"]["major"] == 150
    options = solver.browser_context_options({"ua": UA, "screen_h": 864, "viewport_w": 800})
    assert options["screen"] == {"width": 1280, "height": 864}
    assert options["viewport"] == {"width": 800, "height": 864}
    assert "hardwareConcurrency" not in solver.identity_init_script({"ua": UA})
    assert "deviceMemory" not in solver.identity_init_script({"ua": UA})


@pytest.mark.parametrize("proxy", ["socks4://secret-user@127.0.0.1:1080"])
def test_authenticated_socks4_rejected_without_direct_fallback(solver, monkeypatch, proxy):
    monkeypatch.setattr(solver, "probe_browser", fail_if_called)
    with pytest.raises(solver.SolverError) as caught:
        solver.preflight(IDENTITY, proxy)
    assert caught.value.code == "unsupported_proxy_auth"
    assert caught.value.status == 409
    assert "secret" not in json.dumps(caught.value.payload())


@pytest.mark.parametrize("proxy,code", [
    ("127.0.0.1:1080", "unsupported_proxy_scheme"), ("ftp://127.0.0.1", "unsupported_proxy_scheme"),
    ("http://127.0.0.1:0", "invalid_proxy"), ("http://127.0.0.1:65536", "invalid_proxy"),
    ("http://", "invalid_proxy"), ("http://127.0.0.1/path", "invalid_proxy"),
    ("http://127.0.0.1?secret=token", "invalid_proxy"),
])
def test_invalid_proxy_does_not_become_direct(solver, proxy, code):
    with pytest.raises(solver.SolverError) as caught:
        solver.proxy_cfg(proxy)
    assert caught.value.code == code


def test_proxy_credentials_and_socks_dns_binding_are_preserved(solver):
    assert solver.proxy_cfg("http://user%40test:pass%3Aword@[::1]:3010") == {
        "server": "http://[::1]:3010", "username": "user@test", "password": "pass:word"}
    assert solver.proxy_cfg("socks5h://127.0.0.1:1081") == {"server": "socks5://127.0.0.1:1081"}
    assert solver.proxy_cfg("") is None


def test_context_options_preserve_full_recorded_values(solver):
    options = solver.browser_context_options(IDENTITY)
    assert options["user_agent"] == UA
    assert options["locale"] == "zh-CN"
    assert options["timezone_id"] == "Asia/Shanghai"
    assert options["screen"] == {"width": 1536, "height": 864}
    assert options["viewport"] == {"width": 1280, "height": 720}
    assert options["device_scale_factor"] == 1.25
    assert options["extra_http_headers"] == {**IDENTITY["client_hints"], "Accept-Language": IDENTITY["accept_language"]}


def test_metadata_includes_supplied_high_entropy_hints(solver):
    metadata = solver.browser_metadata(IDENTITY)
    assert metadata == {
        "platform": "Windows", "platformVersion": "15.0.0", "architecture": "x86", "model": "",
        "mobile": False, "brands": [{"brand": "Chromium", "version": "150"}, {"brand": "Recorded Browser", "version": "150"}],
        "fullVersionList": [{"brand": "Chromium", "version": "150.0.7871.189"},
                            {"brand": "Recorded Browser", "version": "150.0.7871.189"}],
        "fullVersion": "150.0.7871.189", "bitness": "64",
    }


def test_identity_init_script_applies_page_fields_without_changing_renderers(solver):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is needed to execute the synthetic navigator/screen fixture")
    source = """
      class Navigator {}
      class Screen {}
      class Canvas {toDataURL() {return 'native-canvas';}}
      class GPU {getParameter() {return 'native-renderer';}}
      const navigator = new Navigator(), screen = new Screen();
    """ + solver.identity_init_script({**IDENTITY, "canvas": "opaque-hash", "gpu": "opaque-gpu"}) + """
      console.log(JSON.stringify({ua: navigator.userAgent, platform: navigator.platform,
        language: navigator.language, languages: navigator.languages, cores: navigator.hardwareConcurrency,
        memory: navigator.deviceMemory, touch: navigator.maxTouchPoints, available: [screen.availWidth, screen.availHeight],
        depths: [screen.colorDepth, screen.pixelDepth], canvas: new Canvas().toDataURL(), gpu: new GPU().getParameter()}));
    """
    result = subprocess.run([node, "-e", source], capture_output=True, text=True, check=True, timeout=5)
    assert json.loads(result.stdout) == {
        "ua": UA, "platform": "Win32", "language": "zh-CN", "languages": ["zh-CN", "zh", "en-US"],
        "cores": 12, "memory": 16, "touch": 0, "available": [1500, 824], "depths": [24, 24],
        "canvas": "native-canvas", "gpu": "native-renderer",
    }


class StubPage:
    def __init__(self, context):
        self.context = context
        self.navigations = []
        self.scripts = []

    async def goto(self, url, **kwargs):
        self.navigations.append(url)  # Recorded only; no sockets or browser scripts.
        assert self.context.identities[self][-1][0] == "Network.setUserAgentOverride"

    async def set_content(self, *args, **kwargs):
        pass

    async def add_script_tag(self, *, url):
        self.scripts.append(url)  # Never fetch or execute the real script.

    async def wait_for_timeout(self, *args):
        pass

    async def evaluate(self, expression, *args):
        if expression == "typeof window.hcaptcha !== 'undefined'":
            return True
        if expression == "window.__token || ''":
            return "synthetic-offline-token"
        if expression == "window.__err || ''":
            return ""
        if "hcaptcha.render" in expression:
            return "synthetic-widget"
        if expression == "(id) => hcaptcha.execute(id)":
            return None
        raise AssertionError(expression)


class StubContext:
    def __init__(self, page_failure=False, cdp_failure=None):
        self.pages = []
        self.handlers = {}
        self.routes = {}
        self.scripts = []
        self.identities = {}
        self.page_failure = page_failure
        self.cdp_failure = cdp_failure

    async def add_init_script(self, *, script):
        self.scripts.append(script)

    def on(self, event, callback):
        self.handlers[event] = callback

    async def route(self, pattern, callback):
        self.routes[pattern] = callback

    async def new_page(self):
        assert self.scripts  # Init script must exist before page creation.
        if self.page_failure:
            raise RuntimeError("synthetic new_page failure containing proxy-password")
        page = StubPage(self)
        self.pages.append(page)
        self.handlers["page"](page)
        return page

    async def new_cdp_session(self, page):
        self.identities[page] = []
        context = self

        class Session:
            async def send(self, method, params):
                context.identities[page].append((method, copy.deepcopy(params)))
                if context.cdp_failure:
                    raise RuntimeError(context.cdp_failure)
        return Session()


class StubBrowser:
    def __init__(self, version="150.0.7871.189", context_failure=False, **kwargs):
        self.version = version
        self.context = StubContext(**kwargs)
        self.context_failure = context_failure
        self.context_options = []
        self.closed = 0

    async def new_context(self, **kwargs):
        self.context_options.append(kwargs)
        if self.context_failure:
            raise RuntimeError("synthetic new_context failure containing proxy-password")
        return self.context

    async def close(self):
        self.closed += 1


@pytest.fixture
def playwright_stub(monkeypatch):
    def install(browser):
        launched = []

        class Manager:
            async def __aenter__(self):
                return SimpleNamespace(chromium=self)

            async def __aexit__(self, *args):
                return False

            async def launch(self, **kwargs):
                launched.append(kwargs)
                return browser

        monkeypatch.setitem(sys.modules, "playwright", SimpleNamespace())
        monkeypatch.setitem(sys.modules, "playwright.async_api", SimpleNamespace(async_playwright=Manager))
        return launched
    return install


def test_matching_launch_keeps_identity_and_proxy_and_closes_browser(solver, configured, playwright_stub):
    browser = StubBrowser()
    launched = playwright_stub(browser)
    output = asyncio.run(solver.solve_passive("synthetic-sitekey", "synthetic-rqdata", "http://user:password@127.0.0.1:3010", "", IDENTITY))
    assert output["token"] == "synthetic-offline-token"
    assert launched[0]["executable_path"] == configured
    expected_proxy = {"server": "http://127.0.0.1:3010", "username": "user", "password": "password"}
    assert launched[0]["proxy"] == browser.context_options[0]["proxy"] == expected_proxy
    assert browser.context_options[0]["extra_http_headers"]["Accept-Language"] == IDENTITY["accept_language"]
    page = browser.context.pages[0]
    calls = browser.context.identities[page]
    assert calls[0] == ("Emulation.setHardwareConcurrencyOverride", {"hardwareConcurrency": 12})
    assert calls[-1][1]["acceptLanguage"] == IDENTITY["accept_language"]
    assert calls[-1][1]["platform"] == "Win32"
    assert calls[-1][1]["userAgentMetadata"] == solver.browser_metadata(IDENTITY)
    assert browser.closed == 1


@pytest.mark.parametrize("version,code", [("157.0.8103.78", "browser_version_mismatch"), ("unknown", "browser_version_unknown")])
def test_launch_version_guard_precedes_context_and_navigation(solver, configured, playwright_stub, version, code):
    browser = StubBrowser(version=version)
    playwright_stub(browser)
    with pytest.raises(solver.SolverError) as caught:
        asyncio.run(solver.solve_passive("synthetic-sitekey", "", "", "", IDENTITY))
    assert caught.value.code == code
    assert browser.context_options == []
    assert browser.context.pages == []
    assert browser.closed == 1


@pytest.mark.parametrize("kwargs", [{"context_failure": True}, {"page_failure": True}, {"cdp_failure": "synthetic CDP error"}])
def test_browser_closes_for_context_page_or_identity_failure(solver, configured, playwright_stub, kwargs):
    browser = StubBrowser(**kwargs)
    playwright_stub(browser)
    with pytest.raises(Exception):
        asyncio.run(solver.solve_passive("synthetic-sitekey", "", "", "", IDENTITY))
    assert browser.closed == 1
    assert all(page.navigations == [] for page in browser.context.pages)


def test_all_pages_get_cdp_identity_and_route_waits_for_application(solver):
    async def scenario():
        context = StubContext()
        binding = solver.IdentityBinding(context, IDENTITY)
        await binding.install()
        for _ in range(2):
            page = await context.new_page()
            continued = []

            class Route:
                request = SimpleNamespace(frame=SimpleNamespace(page=page))

                async def continue_(self):
                    assert context.identities[page][-1][1]["userAgent"] == UA
                    continued.append(True)

                async def abort(self, *args):
                    pytest.fail("identity setup unexpectedly aborted")

            await context.routes["**/*"](Route())
            assert continued == [True]
        assert len(context.identities) == 2
        assert len(context.scripts) == 1
        await binding.close()
    asyncio.run(scenario())


def test_identity_failure_aborts_request_without_upstream(solver):
    async def scenario():
        context = StubContext(cdp_failure="synthetic secret-bearing error")
        binding = solver.IdentityBinding(context, IDENTITY)
        await binding.install()
        page = await context.new_page()
        aborted = []

        class Route:
            request = SimpleNamespace(frame=SimpleNamespace(page=page))

            async def continue_(self):
                pytest.fail("failed identity reached the upstream route")

            async def abort(self, reason):
                aborted.append(reason)

        await context.routes["**/*"](Route())
        assert aborted == ["blockedbyclient"]
        with pytest.raises(solver.SolverError) as caught:
            binding.check()
        assert caught.value.code == "identity_apply_failed"
        assert "secret" not in json.dumps(caught.value.payload())
        await binding.close()
    asyncio.run(scenario())


def test_unsupported_hardware_emulation_retains_script_and_ua_override(solver):
    sent = []

    class CDP:
        async def send(self, method, params):
            sent.append((method, params))
            if method == "Emulation.setHardwareConcurrencyOverride":
                raise RuntimeError("Protocol error: method not found (-32601)")

    class Context:
        async def new_cdp_session(self, page):
            return CDP()

    asyncio.run(solver.apply_browser_identity(Context(), object(), IDENTITY))
    assert sent[-1][0] == "Network.setUserAgentOverride"
    assert sent[-1][1]["acceptLanguage"] == "zh-CN,zh;q=0.9,en-US;q=0.6"
    assert "hardwareConcurrency" in solver.identity_init_script(IDENTITY)


@pytest.fixture
def http_solver(solver):
    server = solver.ThreadingHTTPServer(("127.0.0.1", 0), solver.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def request(method, path, body=None):
        connection = http.client.HTTPConnection(*server.server_address, timeout=5)
        try:
            connection.request(method, path, None if body is None else json.dumps(body), {"Content-Type": "application/json"})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()
    yield request
    server.shutdown()
    server.server_close()
    thread.join(timeout=3)


def test_health_stays_compatible_and_does_not_probe(solver, monkeypatch, http_solver):
    monkeypatch.setattr(solver, "probe_browser", fail_if_called)
    assert http_solver("GET", "/health") == (200, {"ok": True, "mode": "passive"})


def test_capabilities_and_preflight_are_read_only_without_browser_import(solver, configured, binary, monkeypatch, http_solver):
    monkeypatch.setenv("GSS_CHROME_PATH", binary("157.0.8103.78", "default"))
    monkeypatch.setattr(solver, "solve_passive", fail_if_called)
    monkeypatch.setitem(sys.modules, "playwright.async_api", None)
    status, result = http_solver("GET", "/capabilities")
    assert status == 200
    assert result["required_identity_fields"] == ["ua"]
    assert result["proxy"]["authenticated_socks"] is True
    assert result["proxy"]["aliases"]["socks5h"] == "socks5"
    assert {item["major"] for item in result["browsers"] if item["usable"]} == {150, 157}
    assert any("Opaque canvas" in value for value in result["limitations"])
    assert configured not in json.dumps(result)
    status, result = http_solver("POST", "/preflight", {**IDENTITY, "proxy": "http://username:password@127.0.0.1:3010"})
    assert status == 200 and result["ok"]
    assert result["browser"]["major"] == 150
    assert result["proxy"] == {"mode": "proxy", "authenticated_socks": False}
    assert "username" not in json.dumps(result) and "password" not in json.dumps(result)


@pytest.mark.parametrize("body,status,code", [
    ([], 400, "bad_json"), ({"sitekey": "synthetic-sitekey"}, 400, "missing_browser_identity"),
    ({"sitekey": "synthetic-sitekey", "ua": "Firefox/160.0"}, 409, "unsupported_browser_family"),
    ({"sitekey": "synthetic-sitekey", "ua": UA, "proxy": "socks4://secret:password@127.0.0.1:1080"}, 409, "unsupported_proxy_auth"),
])
def test_http_identity_errors_do_not_launch_or_call_upstream(solver, monkeypatch, http_solver, body, status, code):
    monkeypatch.setattr(solver, "solve_passive", fail_if_called)
    monkeypatch.setattr(solver, "probe_browser", fail_if_called)
    actual_status, payload = http_solver("POST", "/solve", body)
    assert actual_status == status
    assert payload["error"] == code
    assert "password" not in json.dumps(payload)


def test_http_mismatching_binary_fails_before_solve(solver, binary, monkeypatch, http_solver):
    monkeypatch.setenv("GSS_CHROME_PATH", binary("157.0.8103.78"))
    monkeypatch.setattr(solver, "solve_passive", fail_if_called)
    for endpoint in ("/preflight", "/solve"):
        status, result = http_solver("POST", endpoint, {**IDENTITY, "sitekey": "synthetic-sitekey"})
        assert status == 409
        assert result["error"] == "browser_version_mismatch"


@pytest.mark.parametrize("mode,status,code", [
    ("tokenless", 502, "missing_token"), ("exception", 502, "browser_execution_failed"),
    ("timeout", 504, "passive_timeout"),
])
def test_http_errors_are_not_tokenless_success_and_hide_secrets(solver, configured, monkeypatch, http_solver, capsys, mode, status, code):
    async def stub(*args, **kwargs):
        if mode == "tokenless":
            return {"error": "upstream-secret-token"}
        if mode == "timeout":
            raise solver.SolverError("passive_timeout", "Synthetic verification timeout.", 504)
        raise RuntimeError("proxy-password session-cookie access-token")

    monkeypatch.setattr(solver, "solve_passive", stub)
    actual_status, payload = http_solver("POST", "/solve", {**IDENTITY, "sitekey": "synthetic-sitekey"})
    assert actual_status == status
    assert payload["error"] == code
    combined = json.dumps(payload) + capsys.readouterr().out
    assert not any(secret in combined for secret in ("upstream-secret-token", "proxy-password", "session-cookie", "access-token"))
    assert solver.LOCK.acquire(blocking=False)
    solver.LOCK.release()


@pytest.mark.parametrize("scheme", ["socks5", "socks5h"])
def test_authenticated_socks_preflight_validates_without_socket_io(solver, configured, monkeypatch, scheme):
    monkeypatch.setattr(asyncio, "open_connection", fail_if_called)
    monkeypatch.setattr(asyncio, "start_server", fail_if_called)
    result = solver.preflight(IDENTITY, f"{scheme}://customer-session-SID:secret%3Apassword@127.0.0.1:1080")
    assert result["proxy"] == {"mode": "local_http_to_socks5", "authenticated_socks": True}
    assert "secret" not in json.dumps(result)
    assert "SID" not in json.dumps(result)


@pytest.mark.parametrize("kwargs", [{}, {"version": "157.0.8103.78"}, {"context_failure": True}, {"page_failure": True}])
def test_solve_owns_proxy_bridge_lifetime_on_success_and_failure(solver, configured, playwright_stub, monkeypatch, kwargs):
    module = solver._proxy_bridge_module()
    instances = []

    class ObservedBridge(module.Socks5Bridge):
        async def start(self):
            await super().start()
            self.port = self.server.sockets[0].getsockname()[1]
            instances.append(self)

    monkeypatch.setattr(module, "Socks5Bridge", ObservedBridge)
    browser = StubBrowser(**kwargs)
    launched = playwright_stub(browser)

    async def scenario():
        if kwargs:
            with pytest.raises(Exception):
                await solver.solve_passive("synthetic-sitekey", "", "socks5h://customer-session-SID:secret@127.0.0.1:1080", "", IDENTITY)
        else:
            result = await solver.solve_passive("synthetic-sitekey", "", "socks5h://customer-session-SID:secret@127.0.0.1:1080", "", IDENTITY)
            assert result["token"] == "synthetic-offline-token"
        assert len(instances) == 1
        bridge = instances[0]
        assert launched[0]["proxy"] == {"server": f"http://127.0.0.1:{bridge.port}"}
        assert bridge._config["username"] == "customer-session-SID"
        assert bridge._config["password"] == "secret"
        assert bridge._tasks == set() and bridge._writers == set()
        assert browser.closed == 1
        with pytest.raises(OSError):
            await asyncio.open_connection("127.0.0.1", bridge.port)
    asyncio.run(scenario())


def test_socks_auth_failure_becomes_solver_error_and_closes_browser(solver, configured, playwright_stub, monkeypatch):
    module = solver._proxy_bridge_module()

    class AuthFailureBridge(module.Socks5Bridge):
        async def start(self):
            await super().start()
            self.failure = module.ProxyBridgeError("proxy_auth_failed", "The SOCKS5 upstream rejected the supplied credentials.")

    monkeypatch.setattr(module, "Socks5Bridge", AuthFailureBridge)
    browser = StubBrowser()
    playwright_stub(browser)
    with pytest.raises(solver.SolverError) as caught:
        asyncio.run(solver.solve_passive("synthetic-sitekey", "", "socks5h://customer-session-SID:secret@127.0.0.1:1080", "", IDENTITY))
    assert caught.value.code == "proxy_auth_failed"
    assert caught.value.status == 502
    assert browser.closed == 1
    assert browser.context.pages == []


def test_unbound_navigation_is_aborted_before_upstream(solver):
    async def scenario():
        context = StubContext()
        binding = solver.IdentityBinding(context, IDENTITY)
        await binding.install()
        aborted = []

        class Request:
            service_worker = None

            @property
            def frame(self):
                raise RuntimeError("frame is not available yet")

        class Route:
            request = Request()

            async def continue_(self):
                pytest.fail("unbound navigation reached upstream")

            async def abort(self, reason):
                aborted.append(reason)

        await context.routes["**/*"](Route())
        assert aborted == ["blockedbyclient"]
        with pytest.raises(solver.SolverError):
            binding.check()
        await binding.close()
    asyncio.run(scenario())


def _local_proxy_reset(bridge):
    bridge._record_error(ConnectionResetError(104, "proxy-password session-cookie access-token"),
        connection_id=1, host="fixture.invalid", port=443, phase="relay",
        started=asyncio.get_running_loop().time(), connected=True)


def test_successful_solve_survives_incidental_connection_reset(solver, configured, playwright_stub, monkeypatch, capsys):
    module = solver._proxy_bridge_module()
    instances = []
    class LocalResetBridge(module.Socks5Bridge):
        async def start(self):
            await super().start()
            instances.append(self)
            _local_proxy_reset(self)
    monkeypatch.setattr(module, "Socks5Bridge", LocalResetBridge)
    browser = StubBrowser(); playwright_stub(browser)
    result = asyncio.run(solver.solve_passive("synthetic-sitekey", "", "socks5h://fixture-user:secret@127.0.0.1:1080", "", IDENTITY))
    assert result["token"] == "synthetic-offline-token"
    assert browser.closed == 1 and instances[0].failure is None
    assert instances[0].summary()["connection_errors"] == 1
    logs = capsys.readouterr().out
    assert "proxy_bridge_connection_error" in logs
    assert not any(secret in logs for secret in ("proxy-password", "session-cookie", "access-token", "fixture-user", "secret@"))


@pytest.mark.parametrize("code,status", [("passive_timeout", 504), ("page_load_failed", 502)])
def test_connection_context_preserves_original_solver_error(solver, configured, code, status, capsys):
    prepared = solver.prepare_request(IDENTITY, "socks5h://fixture-user:secret@127.0.0.1:1080")
    async def scenario():
        async with solver.bound_proxy(prepared) as (_, guard):
            _local_proxy_reset(guard.bridge)
            guard()
            raise solver.SolverError(code, "Synthetic primary failure.", status, stage="original")
    with pytest.raises(solver.SolverError) as caught:
        asyncio.run(scenario())
    assert caught.value.code == code and caught.value.status == status
    assert caught.value.message == "Synthetic primary failure."
    assert caught.value.details["stage"] == "original"
    diagnostics = caught.value.details["proxy_diagnostics"]
    assert diagnostics["connection_errors"] == 1 and diagnostics["fatal_error"] is None
    assert diagnostics["last_connection_error"]["errno"] == 104
    assert "solver_proxy_context" in capsys.readouterr().out


def test_generic_browser_failure_is_not_replaced_by_connection_error(solver, configured, monkeypatch, http_solver, capsys):
    async def stub(*args, **kwargs):
        prepared = solver.prepare_request(IDENTITY, "socks5h://fixture-user:secret@127.0.0.1:1080")
        async with solver.bound_proxy(prepared) as (_, guard):
            _local_proxy_reset(guard.bridge)
            raise RuntimeError("proxy-password session-cookie access-token")
    monkeypatch.setattr(solver, "solve_passive", stub)
    status, result = http_solver("POST", "/solve", {**IDENTITY, "sitekey": "synthetic-sitekey"})
    assert status == 502 and result["error"] == "browser_execution_failed"
    combined = json.dumps(result) + capsys.readouterr().out
    assert not any(secret in combined for secret in ("proxy-password", "session-cookie", "access-token", "fixture-user", "secret@"))


def test_browser_teardown_begins_before_reset_can_be_recorded(solver, configured, playwright_stub, monkeypatch):
    module = solver._proxy_bridge_module()
    instances = []
    class ObservedBridge(module.Socks5Bridge):
        async def start(self):
            await super().start(); instances.append(self)
    monkeypatch.setattr(module, "Socks5Bridge", ObservedBridge)
    browser = StubBrowser()
    async def close():
        browser.closed += 1
        assert instances[0]._closing is True
        _local_proxy_reset(instances[0])
    monkeypatch.setattr(browser, "close", close)
    playwright_stub(browser)
    result = asyncio.run(solver.solve_passive("synthetic-sitekey", "", "socks5h://fixture:secret@127.0.0.1:1080", "", IDENTITY))
    assert result["token"] == "synthetic-offline-token" and browser.closed == 1
    assert not instances[0].diagnostics and instances[0].failure is None


def test_cleanup_failure_does_not_overwrite_primary_solver_timeout(solver, configured, playwright_stub, monkeypatch, capsys):
    browser = StubBrowser()
    original_evaluate = StubPage.evaluate
    async def evaluate(page, expression, *args):
        if expression == "window.__token || ''": return ""
        return await original_evaluate(page, expression, *args)
    async def close():
        browser.closed += 1
        raise RuntimeError("private cleanup-secret")
    monkeypatch.setattr(StubPage, "evaluate", evaluate)
    monkeypatch.setattr(browser, "close", close)
    playwright_stub(browser)
    with pytest.raises(solver.SolverError) as caught:
        asyncio.run(solver.solve_passive("synthetic-sitekey", "", "", "", IDENTITY))
    assert caught.value.code == "passive_timeout" and caught.value.status == 504
    assert browser.closed == 1
    logs = capsys.readouterr().out
    assert "solver_cleanup_error" in logs and "cleanup-secret" not in logs


def test_bridge_cleanup_failure_keeps_primary_solver_error(solver, configured, monkeypatch, capsys):
    module = solver._proxy_bridge_module()
    class CloseFailureBridge(module.Socks5Bridge):
        async def close(self):
            await super().close()
            raise RuntimeError("private bridge-cleanup-secret")
    monkeypatch.setattr(module, "Socks5Bridge", CloseFailureBridge)
    prepared = solver.prepare_request(IDENTITY, "socks5h://fixture:secret@127.0.0.1:1080")
    async def scenario():
        async with solver.bound_proxy(prepared):
            raise solver.SolverError("passive_timeout", "Synthetic primary failure.", 504)
    with pytest.raises(solver.SolverError) as caught:
        asyncio.run(scenario())
    assert caught.value.code == "passive_timeout" and caught.value.status == 504
    logs = capsys.readouterr().out
    assert "solver_cleanup_error" in logs and "bridge-cleanup-secret" not in logs
