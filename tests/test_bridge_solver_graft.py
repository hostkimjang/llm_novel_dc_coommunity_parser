"""브리지 접목 통합 시험 — 게이트가 재시도·차단 취급 계층에 붙은 동작과 기본 off 불변을 본다.

모의 HTTP는 기존 브리지 시험(test_mcp_bridge_optional_engines.py) 체계와 같다. 단위 시험은
tests/test_solver_gate.py(게이트 모듈 경계), 이 파일은 서버 배선(관측→필터→응답 필드→준비
상태)을 고정한다. 핵심 계약: 게이트가 꺼져 있으면 응답·디스패치·엔진 선택이 전부 기존과
같고(불변), 켜면 차단 신호가 엔진·엔드포인트 선택에 반영되고 준비 상태는 별도 필드로만
노출된다(전체 ok/degraded 판정 불변 — 커밋 142b76e 계열 정합).
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from llm_batch.mcp_bridge import server
from llm_batch.mcp_bridge import solver_gate as sg
from llm_batch.search.client import MCPClient
from solverkit import StubPage
from solverkit.chain import SolverSettings
from solverkit.classify import ProviderConfig
from solverkit.ledger import JsonlLedger


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200
        self.content = b"{}"

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


_BASE_ENV = {
    "SEARCHXNG_URL": "http://searxng.test:8080",
    "SEARCHXNG_URLS": "http://searxng.test:8080",
    "MCP_SEARCH_ENGINES": "bing,naver",
    "MCP_SEARCH_FALLBACK_ENGINES": "bing,naver",
    "MCP_SEARCH_MAX_RETRIES": "0",
    "MCP_SEARCH_MAX_PAGES": "1",
    "MCP_SEARCH_RETRY_ON_EMPTY": "0",
    "MCP_SEARCH_SOFT_FAIL": "1",
    "MCP_SEARCH_TIMEOUT_SEC": "20",
    "MCP_SEARCH_OPTIONAL_ENGINES": "",
    "MCP_SEARCH_CSE_PRIORITY_ONLY": "0",
    "MCP_SEARCH_CSE_MIN_INTERVAL_SEC": "0",
    "MCP_SEARCH_DIAGNOSTIC_LOG": "",
    "MCP_OPENSERP_GOOGLE_URL": "",
    "HEADLESS_SEARCH_ENABLED": "0",
    "MCP_DIRECT_SEARCH_FALLBACK": "0",
    "MCP_DIRECT_SEARCH_EXACT_TITLE_ONLY": "0",
    "MCP_DISCOVER_PUBLIC_INSTANCES": "0",
}


def _results(engine: str, count: int = 4):
    """한글 필터·폴백 조건을 피하는 충분한 결과 — 도메인은 저장소 한국어 허용 목록에 있다."""
    return [
        {
            "title": f"테스트 결과 {index} - 노벨피아",
            "url": f"https://novelpia.com/novel/{100000 + index}",
            "content": "웹소설 결과",
            "engine": engine,
            "engines": [engine],
        }
        for index in range(count)
    ]


def _enabled_gate(**kwargs) -> sg.SolverGate:
    kwargs.setdefault("strike_threshold", 2)
    kwargs.setdefault("cooldown_sec", 900.0)
    kwargs.setdefault("cooldown_max_sec", 7200.0)
    return sg.SolverGate(enabled=True, **kwargs)


class BridgeSolverGraftTest(unittest.TestCase):
    def setUp(self):
        for name, value in (
            ("_OPTIONAL_ENGINE_STATE", {}),
            ("_ENDPOINT_BACKOFF_UNTIL", {}),
            ("HEADLESS_SEARCH_ENABLED", False),
            ("_HEADLESS_BACKOFF_UNTIL", 0.0),
            ("SOLVER_PAGE_FACTORY", None),
        ):
            mocked = patch.object(server, name, value)
            mocked.start()
            self.addCleanup(mocked.stop)

    def _search(self, gate, responses, *, query="test query", num_results=10, extra_env=None):
        env = dict(_BASE_ENV)
        env.update(extra_env or {})
        with (
            patch.dict(os.environ, env),
            patch.object(server, "_SOLVER_GATE", gate),
            patch.object(server.httpx, "get", side_effect=responses) as get,
            patch.object(server.time, "sleep"),
        ):
            out = server.mcp_search(server.SearchRequest(query=query, num_results=num_results, purpose=""))
        return out, get


class DefaultOffInvarianceTest(BridgeSolverGraftTest):
    """게이트가 꺼져 있으면 접목 이전의 동작과 응답을 유지한다."""

    def test_disabled_gate_leaves_dispatch_and_response_untouched(self):
        gate = sg.SolverGate(enabled=False)
        payload = {"results": _results("bing"), "unresponsive_engines": [["naver", "timeout"]]}
        out, get = self._search(gate, [_FakeResponse(payload)])

        self.assertEqual(out["search_dispatches"][0]["sent_engines"], ["bing", "naver"])
        self.assertNotIn("solver_dropped", out["search_dispatches"][0])
        self.assertTrue(out["degraded"])  # 기존 의미 그대로(핵심 엔진 정지)
        self.assertEqual(len(out["results"]), 4)
        self.assertEqual(gate.status()["routes"], {})  # 관측도 일어나지 않는다
        self.assertEqual(get.call_count, 1)

    def test_enabled_gate_with_no_signals_also_sends_all_engines(self):
        gate = _enabled_gate()
        payload = {"results": _results("bing"), "unresponsive_engines": []}
        out, _ = self._search(gate, [_FakeResponse(payload)])

        self.assertEqual(out["search_dispatches"][0]["sent_engines"], ["bing", "naver"])
        self.assertNotIn("solver_dropped", out["search_dispatches"][0])
        self.assertFalse(out["degraded"])


class EngineGatingTest(BridgeSolverGraftTest):
    def test_each_page_uses_current_gate_and_preserves_optional_engine_budget(self):
        gate = _enabled_gate()
        env = {
            "MCP_SEARCH_ENGINES": "bing,naver,google cse",
            "MCP_SEARCH_OPTIONAL_ENGINES": "google cse",
            "MCP_SEARCH_OPTIONAL_BUCKET": "1",
            "MCP_SEARCH_MAX_PAGES": "2",
        }
        first = _FakeResponse({"results": _results("naver", 1),
                               "unresponsive_engines": [["bing", "timeout"], ["google cse", "limited"]]})
        second = _FakeResponse({"results": _results("naver", 2)})
        out, get = self._search(gate, [first, second], extra_env=env)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args_list[1].kwargs["params"]["engines"], "naver")
        page = out["search_dispatches"][1]
        self.assertEqual(page["requested_engines"], ["bing", "naver", "google cse"])
        self.assertEqual(page["solver_dropped"][0]["engine"], "bing")
        self.assertEqual(page["optional_skipped"][0]["reason"], "cooldown")
        self.assertEqual(page["optional_used"], [])
        self.assertEqual(out["optional_unresponsive_engines"], [["google cse", "limited"]])
        self.assertEqual(out["unresponsive_engines"], [["bing", "timeout"]])
        self.assertNotIn("google cse", gate.status()["routes"])
        self.assertTrue(out["partial"])

    def test_cse_only_stays_on_requested_instance_and_keeps_its_own_cooldown(self):
        gate = _enabled_gate()
        gate.observe_http_status(_BASE_ENV["SEARCHXNG_URL"], 429)
        env = {**_BASE_ENV, "SEARCHXNG_URLS": "http://alternative.test", "MCP_SEARCH_ENGINES": "naver,google cse"}
        request = server.SearchRequest(query="work", cse_only=True)
        with (
            patch.dict(os.environ, env),
            patch.object(server, "_SOLVER_GATE", gate),
            patch.object(server.httpx, "get", return_value=_FakeResponse(
                {"results": [], "unresponsive_engines": [["google cse", "limited"]]})) as get,
        ):
            first = server.mcp_search(request)
            second = server.mcp_search(request)
        get.assert_called_once()
        self.assertEqual(get.call_args.args[0], _BASE_ENV["SEARCHXNG_URL"] + "/search")
        self.assertEqual(first["engines"], "google cse")
        self.assertEqual(second["optional_engines_skipped"][0]["reason"], "cooldown")
        self.assertEqual(second["search_dispatches"][0]["status"], "skipped")
        self.assertNotIn("google cse", gate.status()["routes"])

    def test_unresponsive_engine_blocks_next_request_and_is_recorded(self):
        gate = _enabled_gate()
        first_payload = {"results": _results("bing"), "unresponsive_engines": [["naver", "timeout"]]}
        out1, get1 = self._search(gate, [_FakeResponse(first_payload)])
        self.assertEqual(out1["search_dispatches"][0]["sent_engines"], ["bing", "naver"])
        self.assertNotIn("solver_dropped", out1["search_dispatches"][0])
        routes = gate.status()["routes"]
        self.assertIn("naver", routes)
        self.assertEqual(routes["naver"]["blocked_reason"], "engine_unresponsive")

        second_payload = {"results": _results("bing"), "unresponsive_engines": []}
        out2, get2 = self._search(gate, [_FakeResponse(second_payload)])
        record = out2["search_dispatches"][0]
        self.assertEqual(record["sent_engines"], ["bing"])  # naver가 전송에서 빠진다
        dropped = record["solver_dropped"]
        self.assertEqual(len(dropped), 1)
        self.assertEqual(dropped[0]["engine"], "naver")
        self.assertEqual(dropped[0]["reason"], "engine_unresponsive")
        self.assertGreater(dropped[0]["retry_after_sec"], 0)
        self.assertEqual(get1.call_count, 1)
        self.assertEqual(get2.call_count, 1)

    def test_successful_engine_resets_previous_strikes(self):
        gate = _enabled_gate(cooldown_sec=0.0, cooldown_max_sec=0.0)  # 즉시 만료되는 차단
        gate.observe_unresponsive("naver", "timeout")  # 사전 차단 상태
        self.assertEqual(gate.status()["routes"]["naver"]["strikes"], 1)
        payload = {"results": _results("naver"), "unresponsive_engines": []}
        out, _ = self._search(gate, [_FakeResponse(payload)])
        # naver가 결과를 내면 차단 카운터가 리셋되고 다음 전송에 다시 나선다.
        self.assertEqual(gate.status()["routes"]["naver"]["strikes"], 0)
        self.assertEqual(out["search_dispatches"][0]["sent_engines"], ["bing", "naver"])


class HttpStatusObservationTest(BridgeSolverGraftTest):
    def test_later_page_failure_keeps_first_page_and_records_endpoint(self):
        gate = _enabled_gate()
        first = _FakeResponse({"results": _results("naver", 1)})
        second = httpx.Response(403, request=httpx.Request("GET", "http://searxng.test:8080/search"))
        out, _ = self._search(gate, [first, second], extra_env={"MCP_SEARCH_MAX_PAGES": "2"})
        self.assertEqual(len(out["results"]), 1)
        self.assertIn("page2:http:403", out["engine_errors"])
        self.assertTrue(out["partial"])
        self.assertEqual(gate.status()["routes"][_BASE_ENV["SEARCHXNG_URL"]]["strikes"], 1)

    def test_hard_failure_flushes_state_without_losing_request_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {**_BASE_ENV, "SOLVERKIT_SOLVER_ENABLED": "1", "MCP_SEARCH_SOFT_FAIL": "0",
                   "MCP_SOLVER_GATE_STATE": str(Path(tmp) / "gate.sqlite")}
            with patch.dict(os.environ, env):
                gate = server._load_solver_gate()
                limited = httpx.Response(429, request=httpx.Request("GET", "http://searxng.test:8080/search"))
                with patch.object(server, "_SOLVER_GATE", gate), patch.object(server.httpx, "get", return_value=limited):
                    with TestClient(server.app) as client:
                        result = client.post("/mcp/search", json={"query": "work"})
                        self.assertEqual(result.status_code, 502)
                        self.assertRegex(result.headers["X-Search-Request-Id"], r"^[0-9a-f]{12}$")
                        self.assertIn(_BASE_ENV["SEARCHXNG_URL"], server._load_solver_gate().status()["routes"])
                        gate.observe_unresponsive("bing", "timeout")
                    self.assertEqual(server._load_solver_gate().status()["routes"]["bing"]["strikes"], 1)

    def test_429_records_endpoint_route_and_keeps_soft_fail_semantics(self):
        gate = _enabled_gate()
        unavailable = httpx.Response(429, request=httpx.Request("GET", "http://searxng.test:8080/search"))
        out, _ = self._search(gate, [unavailable])

        self.assertTrue(out["degraded"])  # 기존 soft-fail 의미 그대로
        self.assertEqual(out["results"], [])
        routes = gate.status()["routes"]
        self.assertIn("http://searxng.test:8080", routes)
        self.assertEqual(routes["http://searxng.test:8080"]["blocked_reason"], "http_429_rate_limit")


class ReadinessAlignmentTest(BridgeSolverGraftTest):
    """준비 상태 정합 — 솔버 신호는 별도 필드로만 노출되고 전체 판정을 뒤집지 않는다."""

    def _readyz(self, gate, *, searxng_status=200):
        health = httpx.Response(searxng_status, json={"status": "ok"})
        with (
            patch.dict(os.environ, _BASE_ENV),
            patch.object(server, "_SOLVER_GATE", gate),
            patch.object(server.httpx, "get", return_value=health),
        ):
            return server.readyz()

    def test_readyz_has_no_solver_field_when_disabled(self):
        payload = self._readyz(sg.SolverGate(enabled=False))
        self.assertNotIn("solver", payload)
        self.assertEqual(payload["status"], "ok")
        self.assertTrue(payload["searxng"])

    def test_readyz_exposes_solver_only_and_never_flips_status(self):
        gate = _enabled_gate()
        gate.observe_unresponsive("naver", "timeout")
        gate.note_vlm_health(False, "conn refused")  # VLM이 죽어도 전체 판정은 불변
        payload = self._readyz(gate)
        self.assertEqual(payload["status"], "ok")  # SearXNG가 준비되면 그대로 ok
        self.assertTrue(payload["searxng"])
        solver = payload["solver"]
        self.assertTrue(solver["enabled"])
        self.assertIn("naver", solver["routes"])
        self.assertFalse(solver["vlm"]["last_health"]["ok"])
        self.assertFalse(solver["persist"]["degraded"])

    def test_readyz_degraded_semantics_unchanged_with_solver_on(self):
        gate = _enabled_gate()
        payload = self._readyz(gate, searxng_status=503)
        self.assertEqual(payload["status"], "degraded")  # 기존 degraded 판정 그대로
        self.assertFalse(payload["searxng"])
        self.assertIn("solver", payload)  # 솔버 필드는 붙되 판정에 개입하지 않는다


class HeadlessBlockJoinTest(BridgeSolverGraftTest):
    def test_both_services_share_budget_and_do_not_count_a_cached_block_twice(self):
        from llm_batch.browser_search import server as browser

        gate = _enabled_gate()
        reports = []

        async def call_browser(body, timeout):
            self.assertEqual(body["budget_sec"], timeout)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=browser.app)) as client:
                response = await client.post("http://browser.test/search", json=body)
                response.raise_for_status()
                reports.append(response.json())
                return response

        blocked = {"provider": "cloak", "blocked": True, "results": [],
                   "diagnostic": {"provider": "cloak", "outcome": "blocked", "solver_cleared": False},
                   "solver": {"attempted": True, "cleared": False}}
        success = {"provider": "naver", "results": _results("headless_naver"), "blocked": False}
        env = {**_BASE_ENV, "MCP_SEARCH_ENGINES": "google,naver", "MCP_BRIDGE_BROWSER_TIMEOUT_SEC": "7"}
        with (
            patch.dict(os.environ, env),
            patch.object(server, "_SOLVER_GATE", gate),
            patch.object(server, "HEADLESS_SEARCH_ENABLED", True),
            patch.object(server, "_post_headless_search", side_effect=call_browser),
            patch.object(server.httpx, "get", return_value=_FakeResponse({"results": []})),
            patch.object(browser, "PROVIDER_ORDER", ("cloak", "naver")),
            patch.object(browser, "_PROVIDER_BLOCKED_UNTIL", {}),
            patch.object(browser, "_CACHE", {}),
            patch.object(browser, "_perform_search_cloak", return_value=blocked) as cloak,
            patch.object(browser, "_perform_search_naver", return_value=success) as naver,
            TestClient(server.app) as api,
        ):
            replies = [api.post("/mcp/search", json={"query": "테스트 결과 노벨피아"}).json() for _ in range(2)]
            self.assertEqual([r["cached"] for r in reports], [False, True])
            self.assertIn("solver", reports[0])
            self.assertNotIn("solver", reports[1])
            self.assertEqual([r["engines"] for r in replies], ["google,naver", "naver"])
            self.assertEqual([r["headless_count"] for r in replies], [4, 4])
            self.assertEqual(gate.status()["routes"]["google"]["strikes"], 1)
            cloak.assert_called_once()
            naver.assert_called_once()
            self.assertIsNotNone(cloak.call_args.kwargs["deadline"])
            self.assertEqual(cloak.call_args.kwargs["deadline"], naver.call_args.kwargs["deadline"])

    def test_only_new_blocks_are_counted_and_the_failed_provider_is_identified(self):
        gate = _enabled_gate()
        report = {"provider": "naver", "results": _results("naver"), "blocked": False,
                  "blocked_providers": ["cloak", "playwright"],
                  "diagnostics": [{"provider": "cloak", "outcome": "blocked"},
                                  {"provider": "playwright", "outcome": "cooldown"}]}
        sg.observe_browser_response(gate, report)
        sg.observe_browser_response(gate, {**report, "cached": True})
        sg.observe_browser_response(gate, {"blocked": True, "error": "all_providers_cooldown",
                                           "diagnostics": [{"outcome": "cooldown"}]})
        sg.observe_browser_response(gate, {"blocked": True, "provider": "naver",
                                           "diagnostics": [{"outcome": "cooldown", "provider": "naver"}]})
        self.assertEqual(gate.status()["routes"]["google"]["strikes"], 1)
        self.assertNotIn("naver", gate.status()["routes"])
        sg.observe_browser_response(gate, {"provider": "cloak", "results": _results("google"),
                                          "diagnostics": [{"provider": "cloak", "outcome": "blocked",
                                                           "solver_cleared": True}]})
        self.assertEqual(gate.blocked_routes(), [])

    def test_browser_budget_is_the_remaining_request_timeout(self):
        original = {"results": [], "blocked": False}
        for enabled in (False, True):
            with (
                self.subTest(enabled=enabled),
                patch.object(server, "_SOLVER_GATE", sg.SolverGate(enabled=enabled)),
                patch.object(server, "_post_headless_search", return_value=_FakeResponse(original)) as post,
            ):
                server._call_headless_search("work", 1, "probe", timeout=4.5)
                post.assert_awaited_once()
                body, timeout = post.await_args.args
                self.assertEqual(body.get("budget_sec"), 4.5)

    def test_headless_blocked_report_joins_gate_with_browser_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            gate = _enabled_gate(ledger=JsonlLedger(tmp))
            blocked_payload = {"results": [], "blocked": True, "provider": "cloak", "raw_total": 0}
            direct_silent = {"results": [], "providers": [], "attempted_providers": [], "errors": []}
            empty = _FakeResponse({"results": [], "unresponsive_engines": []})
            with (
                patch.object(server, "HEADLESS_SEARCH_ENABLED", True),
                patch.object(server, "_call_direct_search_fallback", return_value=direct_silent),
                patch.dict(os.environ, _BASE_ENV),
                patch.object(server, "_SOLVER_GATE", gate),
                patch.object(server, "_post_headless_search", return_value=_FakeResponse(blocked_payload)),
                patch.object(server.httpx, "get", return_value=empty),
                patch.object(server.time, "sleep"),
            ):
                out = server.mcp_search(server.SearchRequest(query="죽깨수", num_results=10, purpose=""))
            self.assertTrue(out["headless_blocked"])  # 기존 동작 그대로
            routes = gate.status()["routes"]
            self.assertIn("google", routes)  # 브라우저 길 차단이 엔진 길 게이트에 합류
            rows = gate.ledger.read("attempts.jsonl")
            self.assertTrue(rows)
            self.assertEqual(rows[-1]["aid"], "google")
            self.assertEqual(rows[-1]["block_path"], "browser")  # 정규화 축: 관측 경로 보존


class EndpointGatingTest(BridgeSolverGraftTest):
    def test_retry_skips_just_limited_endpoint_without_marking_empty_alternative(self):
        gate = _enabled_gate()
        a, b = "http://a.test:8080", "http://b.test:8080"
        env = {"SEARCHXNG_URL": a, "SEARCHXNG_URLS": f"{a},{b}", "MCP_SEARCH_MAX_RETRIES": "1"}
        limited = httpx.Response(429, request=httpx.Request("GET", a + "/search"))
        out, get = self._search(gate, [limited, _FakeResponse({"results": []})], extra_env=env)
        self.assertEqual([call.args[0] for call in get.call_args_list], [a + "/search", b + "/search"])
        self.assertEqual(out["search_dispatches"][1]["solver_dropped"][0]["endpoint"], a)
        self.assertNotIn(b, gate.status()["routes"])

    def test_next_result_clears_the_single_endpoint_when_no_alternative_exists(self):
        gate = _enabled_gate()
        endpoint = _BASE_ENV["SEARCHXNG_URL"]
        gate.observe_http_status(endpoint, 429)
        out, _ = self._search(gate, [_FakeResponse({"results": _results("naver")})])
        self.assertEqual(out["provider_url"], endpoint)
        self.assertEqual(gate.status()["routes"][endpoint]["strikes"], 0)

    def test_gated_endpoint_is_skipped_in_favor_of_next_candidate(self):
        gate = _enabled_gate()
        gate.observe_http_status("http://a.test:8080", 429)  # 사전 차단
        env = {"SEARCHXNG_URL": "http://a.test:8080",
               "SEARCHXNG_URLS": "http://a.test:8080,http://b.test:8080"}
        out, get = self._search(gate, [_FakeResponse({"results": _results("bing"), "unresponsive_engines": []})],
                                extra_env=env)
        self.assertTrue(get.call_args_list[0].args[0].startswith("http://b.test"))
        self.assertEqual(out["provider_url"], "http://b.test:8080")

    def test_all_endpoints_gated_bypasses_to_avoid_dead_search(self):
        gate = _enabled_gate()
        gate.observe_http_status("http://a.test:8080", 429)
        gate.observe_http_status("http://b.test:8080", 429)
        env = {"SEARCHXNG_URL": "http://a.test:8080",
               "SEARCHXNG_URLS": "http://a.test:8080,http://b.test:8080"}
        out, get = self._search(gate, [_FakeResponse({"results": _results("bing"), "unresponsive_engines": []})],
                                extra_env=env)
        self.assertTrue(get.call_args_list[0].args[0].startswith("http://a.test"))
        self.assertEqual(out["provider_url"], "http://a.test:8080")


class ParserClientIntegrationTest(BridgeSolverGraftTest):
    def test_search_and_fetch_share_the_same_bridge_after_gating(self):
        gate = _enabled_gate()
        gate.observe_unresponsive("bing", "timeout")
        seen = []
        with (
            patch.dict(os.environ, {**_BASE_ENV, "MCP_CLIENT_ENDPOINT_FAILOVER": "0"}),
            patch.object(server, "_SOLVER_GATE", gate),
            patch.object(server.httpx, "get", return_value=_FakeResponse({"results": _results("naver", 1)})),
            patch.object(server, "_crawl4ai_fetch", return_value={"markdown": "# Example work", "html": None}),
            TestClient(server.app, base_url="http://parser.test") as api,
        ):
            def post(url, *, json, timeout):
                seen.append(url)
                return api.post(url, json=json)

            with patch.object(httpx, "post", side_effect=post):
                parser = MCPClient(endpoint="http://parser.test")
                search = parser.search("test query", num_results=1)
                fetch = parser.fetch(search["results"][0]["url"])
            self.assertEqual(search["engines"], "naver")
            self.assertEqual(fetch["url"], search["results"][0]["url"])
            self.assertEqual(fetch["structured_info"]["fetch_method"], "crawl4ai")
            self.assertEqual(seen, ["http://parser.test/mcp/search", "http://parser.test/mcp/fetch"])
            for path in ("/readyz", "/healthz/deep"):
                self.assertEqual(api.get(path).json()["solver"]["routes"]["bing"]["strikes"], 1)
            self.assertNotIn("solver", api.get("/healthz").json())


class ChainHookIntegrationTest(BridgeSolverGraftTest):
    def test_page_factory_clears_stale_gate_via_server_flow(self):
        settings = SolverSettings(enabled=True, budget_s=20.0, retry_jitter_s=0.0,
                                  provider=ProviderConfig())  # 미설정 — 네트워크 0
        gate = _enabled_gate(settings=settings)
        gate.observe_unresponsive("google", "captcha")
        page = StubPage(url="https://www.google.com/search?q=x", text="정상적인 검색 결과")
        page.solver_count_results = lambda: 5
        calls = []

        def factory():
            calls.append(1)
            return page

        payload = {"results": _results("bing"), "unresponsive_engines": []}
        with patch.object(server, "SOLVER_PAGE_FACTORY", factory):
            out, _ = self._search(gate, [_FakeResponse(payload)])
        self.assertEqual(len(calls), 1)  # 서버가 차단 경로에 체인 연결을 탔다
        self.assertEqual(gate.blocked_routes(), [])  # 페이지가 정상이면 낡은 신호 리셋
        self.assertEqual(out["search_dispatches"][0]["sent_engines"], ["bing", "naver"])


if __name__ == "__main__":
    unittest.main()
