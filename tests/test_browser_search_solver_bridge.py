"""solver_bridge 회귀시험 — 브라우저·네트워크 없이 돌린다(키트 StubPage·스텁 전송)."""
import json
import os
import re
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from fastapi.testclient import TestClient

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from solverkit.classify import OpenAICompatProvider, ProviderConfig
from solverkit.host import StubPage
from solverkit.policy import FAILED, PENDING, SOLVED

from llm_batch.browser_search import server, solver_bridge

_SERVER_PY = Path(__file__).resolve().parents[1] / "src" / "llm_batch" / "browser_search" / "server.py"

# 키트 설정과 겹치는 별칭까지 전부 중립화한다(개발 환경의 LLM_MODEL 등 폴백 차단).
_NEUTRAL_PREFIXES = ("SOLVERKIT_", "BROWSER_SEARCH_SOLVER_", "BROWSER_SOLVER_", "VULNFORGE_SOLVER_")
_NEUTRAL_KEYS = ("LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY")


def _solver_env(**overrides):
    env = {key: "" for key in list(os.environ)
           if key.startswith(_NEUTRAL_PREFIXES) or key in _NEUTRAL_KEYS}
    env.update(overrides)
    return mock.patch.dict(os.environ, env, clear=False)


_ENABLED = {"SOLVERKIT_SOLVER_ENABLED": "1",
            "SOLVERKIT_LLM_BASE_URL": "http://solver.test/v1",
            "SOLVERKIT_LLM_MODEL": "stub-model",
            "SOLVERKIT_SOLVER_RETRY_JITTER_S": "0",
            "SOLVERKIT_VISION": "1"}


def _chat_body(content):
    return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7}}


class _Transport:
    def __init__(self, contents):
        self.contents = list(contents)
        self.calls = 0
        self.payloads = []

    def __call__(self, payload, timeout_s, api_key, base_url):
        self.calls += 1
        self.payloads.append(payload)
        content = self.contents.pop(0) if self.contents else '{"type": "unknown"}'
        return _chat_body(content)


def _stub_provider(transport, *, ledger=None):
    return OpenAICompatProvider(
        ProviderConfig(base_url="http://solver.test/v1", model="stub-model", vision=True),
        transport=transport, sleep=lambda _seconds: None, ledger=ledger)


def _blocked_page(url="https://www.google.com/search?q=test"):
    return StubPage(url=url)


def _rows_after_reload(page):
    return 5 if page.reload_calls else 0


class SolverBridgeOffTest(unittest.TestCase):
    def test_default_off_is_noop(self):
        page = _blocked_page()
        with _solver_env():
            summary = solver_bridge.try_solve_blocked_page(
                page, engine="google", route="cloak", query="q", purpose="p",
                count_results=lambda: 5)
        self.assertFalse(summary["attempted"])
        self.assertFalse(summary["cleared"])
        self.assertIsNone(summary["category"])
        self.assertEqual(page.reload_calls, 0)

    def test_engine_outside_allowlist_is_noop(self):
        page = _blocked_page()
        with _solver_env(**_ENABLED):
            summary = solver_bridge.try_solve_blocked_page(page, engine="bing")
        self.assertFalse(summary["attempted"])
        self.assertEqual(page.reload_calls, 0)

    def test_engine_allowlist_override(self):
        with _solver_env(BROWSER_SEARCH_SOLVER_ENGINES="google"):
            self.assertTrue(solver_bridge.engine_allowed("google"))
            self.assertFalse(solver_bridge.engine_allowed("naver"))
        with _solver_env(BROWSER_SEARCH_SOLVER_ENGINES="NAVER, google"):
            self.assertEqual(sorted(solver_bridge.allowed_engines()), ["google", "naver"])

    def test_health_snapshot_reflects_env(self):
        with _solver_env():
            snapshot = solver_bridge.health_snapshot()
        self.assertFalse(snapshot["enabled"])
        self.assertFalse(snapshot["provider_configured"])
        with _solver_env(**_ENABLED, SOLVERKIT_LEDGER_DIR="ledger-dir"):
            snapshot = solver_bridge.health_snapshot()
        self.assertTrue(snapshot["enabled"])
        self.assertTrue(snapshot["provider_configured"])
        self.assertEqual(snapshot["provider_model"], "stub-model")
        self.assertTrue(snapshot["ledger_dir_set"])


class SolverBridgeAttemptTest(unittest.TestCase):
    def test_missing_page_surface_degrades_without_call(self):
        transport = _Transport(['{"type": "normal"}'])
        with _solver_env(**_ENABLED):
            summary = solver_bridge.try_solve_blocked_page(
                object(), engine="google", route="cloak",
                model_provider=_stub_provider(transport))
        self.assertTrue(summary["attempted"])
        self.assertFalse(summary["cleared"])
        self.assertIn("page surface missing", summary["error"] or "")
        self.assertEqual(transport.calls, 0)

    def test_google_cleared_after_retry(self):
        transport = _Transport(['{"type": "normal", "confidence": 0.9}'])
        page = _blocked_page()
        with _solver_env(**_ENABLED):
            summary = solver_bridge.try_solve_blocked_page(
                page, engine="google", route="cloak", query="테스트", purpose="official_title",
                count_results=lambda: _rows_after_reload(page),
                model_provider=_stub_provider(transport),
                health_probe=lambda cfg, timeout_s=None: (True, "stub-ok"))
        self.assertTrue(summary["attempted"])
        self.assertTrue(summary["cleared"])
        self.assertEqual(summary["category"], SOLVED)
        self.assertEqual(summary["normalized_block"], "google_captcha")
        self.assertEqual(summary["block_path"], "browser")
        self.assertEqual(transport.calls, 1)
        self.assertEqual(page.reload_calls, 1)
        self.assertTrue((summary["solver"] or {}).get("passed"))

    def test_naver_cleared_normalizes_to_other(self):
        transport = _Transport(['{"type": "normal", "confidence": 0.9}'])
        page = _blocked_page(url="https://search.naver.com/search.naver?where=web&query=x")
        with _solver_env(**_ENABLED):
            summary = solver_bridge.try_solve_blocked_page(
                page, engine="naver", route="naver",
                count_results=lambda: _rows_after_reload(page),
                model_provider=_stub_provider(transport),
                health_probe=lambda cfg, timeout_s=None: (True, "stub-ok"))
        self.assertTrue(summary["cleared"])
        self.assertEqual(summary["category"], SOLVED)
        self.assertEqual(summary["normalized_block"], "other")
        self.assertEqual(summary["block_path"], "browser")

    def test_not_cleared_reports_failed(self):
        transport = _Transport(['{"type": "normal", "confidence": 0.9}'])
        page = _blocked_page()
        with _solver_env(**_ENABLED):
            summary = solver_bridge.try_solve_blocked_page(
                page, engine="google", route="playwright",
                count_results=lambda: 0,
                model_provider=_stub_provider(transport),
                health_probe=lambda cfg, timeout_s=None: (True, "stub-ok"))
        self.assertTrue(summary["attempted"])
        self.assertFalse(summary["cleared"])
        self.assertEqual(summary["category"], FAILED)
        self.assertEqual(page.reload_calls, 1)

    def test_health_gate_failure_pends_without_vlm_call(self):
        transport = _Transport(['{"type": "normal"}'])
        page = _blocked_page()
        with _solver_env(**_ENABLED):
            summary = solver_bridge.try_solve_blocked_page(
                page, engine="google", route="cloak",
                count_results=lambda: 5,
                model_provider=_stub_provider(transport),
                health_probe=lambda cfg, timeout_s=None: (False, "stub-down"))
        self.assertFalse(summary["cleared"])
        self.assertEqual(summary["category"], PENDING)
        self.assertEqual(summary["gate"], "vlm_unavailable")
        self.assertEqual(transport.calls, 0)
        self.assertEqual(page.reload_calls, 0)

    def test_chain_exception_is_contained(self):
        page = _blocked_page()
        with _solver_env(**_ENABLED), \
                mock.patch.object(solver_bridge, "solve_challenge",
                                  side_effect=RuntimeError("boom")):
            summary = solver_bridge.try_solve_blocked_page(page, engine="google")
        self.assertTrue(summary["attempted"])
        self.assertFalse(summary["cleared"])
        self.assertIn("RuntimeError: boom", summary["error"] or "")

    def test_captcha_selector_override_reaches_chain(self):
        page = _blocked_page()
        outcome = SimpleNamespace(category=SOLVED, cleared=True, solver={"attempts": 1},
                                  widget_png=None, gate=None)
        with _solver_env(**_ENABLED, BROWSER_SEARCH_SOLVER_CAPTCHA_SELECTOR="#my-captcha"), \
                mock.patch.object(solver_bridge, "solve_challenge", return_value=outcome) as fake:
            summary = solver_bridge.try_solve_blocked_page(
                page, engine="google", route="cloak",
                count_results=lambda: 3, health_probe=lambda cfg, timeout_s=None: (True, "ok"))
        self.assertTrue(summary["cleared"])
        self.assertEqual(fake.call_args.kwargs["captcha_selector"], "#my-captcha")
        state = fake.call_args.kwargs["probe"](200)
        self.assertIsNone(state.blocked_reason)
        self.assertEqual(state.rows, 3)
        self.assertEqual(state.http_status, 200)


class SolverBridgeLedgerTest(unittest.TestCase):
    def test_ledger_records_lab_convention(self):
        transport = _Transport(['{"type": "normal", "confidence": 0.9}'])
        page = _blocked_page()
        with TemporaryDirectory() as tmp, _solver_env(**_ENABLED, SOLVERKIT_LEDGER_DIR=tmp):
            ledger = solver_bridge.build_ledger()
            summary = solver_bridge.try_solve_blocked_page(
                page, engine="google", route="cloak", query="q", purpose="official_title",
                count_results=lambda: _rows_after_reload(page),
                model_provider=_stub_provider(transport, ledger=ledger),
                health_probe=lambda cfg, timeout_s=None: (True, "stub-ok"))
            self.assertTrue(summary["cleared"])
            attempts = [json.loads(line) for line in
                        (Path(tmp) / "attempts.jsonl").read_text(encoding="utf-8").splitlines() if line]
            vlm_calls = [json.loads(line) for line in
                         (Path(tmp) / "vlm_calls.jsonl").read_text(encoding="utf-8").splitlines() if line]
        self.assertEqual(len(attempts), 1)
        attempt = attempts[0]
        for field in ("ts_utc", "aid", "mode", "outcome", "rounds", "timeline", "duration_s"):
            self.assertIn(field, attempt)
        self.assertEqual(attempt["mode"], "solver")
        self.assertEqual(attempt["outcome"], "pass")
        self.assertTrue(attempt["aid"].startswith("browser-search-official_title-google-"))
        self.assertEqual(len(vlm_calls), 1)
        call = vlm_calls[0]
        self.assertTrue(call["purpose"].startswith("solve:browser-search-official_title-google-"))
        for field in ("ts_utc", "purpose", "model", "prompt_tokens", "completion_tokens",
                      "latency_s", "finish_reason", "content_chars", "content_source"):
            self.assertIn(field, call)

    def test_no_ledger_dir_means_no_files(self):
        transport = _Transport(['{"type": "normal"}'])
        page = _blocked_page()
        with _solver_env(**_ENABLED):
            self.assertIsNone(solver_bridge.build_ledger())
            summary = solver_bridge.try_solve_blocked_page(
                page, engine="google", count_results=lambda: 0,
                model_provider=_stub_provider(transport),
                health_probe=lambda cfg, timeout_s=None: (True, "stub-ok"))
        self.assertTrue(summary["attempted"])


class ServerWiringTest(unittest.TestCase):
    """실제 /search 진입점에 모의 페이지를 연결해 제공자별 응답을 확인한다."""

    @classmethod
    def setUpClass(cls):
        cls.source = _SERVER_PY.read_text(encoding="utf-8")

    def _function_source(self, name):
        chunks = re.split(r"(?m)^def ", self.source)
        for chunk in chunks:
            if chunk.startswith(name + "("):
                return chunk
        self.fail("함수를 찾지 못함: %s" % name)

    def test_bridge_imported(self):
        self.assertIn("from llm_batch.browser_search import solver_bridge", self.source)

    def test_playwright_backed_branches_call_bridge(self):
        for route in ("cloak", "playwright", "naver"):
            with self.subTest(route=route):
                payload, solve = self._request(route, cleared=True)
                self.assertFalse(payload["blocked"])
                self.assertTrue(payload["solver"]["cleared"])
                self.assertTrue(payload["diagnostics"][0]["solver_cleared"])
                self.assertEqual(payload["diagnostics"][0]["outcome"], "blocked")
                self.assertEqual(payload["results"][0]["engine"],
                                 "headless_naver" if route == "naver" else "headless_google_" + route)
                solve.assert_called_once()
                self.assertEqual(solve.call_args.kwargs["route"], route)
                self.assertEqual(solve.call_args.kwargs["engine"], "naver" if route == "naver" else "google")

    def _request(self, route, *, cleared=False, budget_sec=10, status=200, url=None, html=None):
        browser = mock.MagicMock()
        page = browser.new_context.return_value.new_page.return_value
        page.goto.return_value.status = status
        page.url = url or ("https://search.naver.com/search.naver" if route == "naver" else "https://www.google.com/sorry/")
        page.content.return_value = html if html is not None else "<p>자동입력 방지</p>"
        cloak = SimpleNamespace(launch=mock.Mock(return_value=browser))
        playwright = mock.MagicMock()
        playwright.sync_playwright.return_value.__enter__.return_value.chromium.launch.return_value = browser
        row = {"title": "작품", "url": "https://novelpia.com/novel/233173", "engine": "headless_naver"}

        def solve_page(current, **kwargs):
            self.assertIs(current, page)
            if cleared:
                self.assertEqual(kwargs["count_results"](), 1)
            return {"attempted": True, "cleared": cleared}

        with (
            _solver_env(**_ENABLED, BROWSER_SEARCH_EVIDENCE_DIR="off"),
            mock.patch.dict(sys.modules, {"cloakbrowser": cloak, "playwright.sync_api": playwright}),
            mock.patch.object(server, "PROVIDER_ORDER", (route,)),
            mock.patch.object(server, "_PROVIDER_BLOCKED_UNTIL", {}),
            mock.patch.object(server, "_CACHE", {}),
            mock.patch.object(server, "_wait_for_google_direct_slot"),
            mock.patch.object(server, "_parse_playwright_results", return_value=[row]),
            mock.patch.object(server, "_parse_naver_results", return_value=[row]),
            mock.patch.object(solver_bridge, "try_solve_blocked_page", side_effect=solve_page) as solve,
            TestClient(server.app) as client,
        ):
            response = client.post("/search", json={
                "query": "작품", "purpose": "official_title_verify", "budget_sec": budget_sec,
            })
            self.assertEqual(response.status_code, 200)
            payload = response.json()
            self.assertEqual(server._provider_blocked(route), payload["blocked"])
            browser.close.assert_called_once()
        return payload, solve

    def test_failed_attempt_keeps_provider_and_original_diagnostic(self):
        payload, solve = self._request("naver")
        solve.assert_called_once()
        self.assertTrue(payload["blocked"])
        self.assertEqual(payload["blocked_providers"], ["naver"])
        self.assertFalse(payload["solver"]["cleared"])
        self.assertIn("block_text", payload["diagnostics"][0]["signals"])
        self.assertTrue(payload["diagnostics"][0]["evidence_id"])

    def test_rate_limit_login_and_consent_do_not_start_solver(self):
        for route, options, blocked in (
            ("playwright", {"status": 429}, True),
            ("naver", {"url": "https://nid.naver.com/login"}, True),
            ("cloak", {"url": "https://consent.google.com/", "html": "Before you continue"}, False),
        ):
            with self.subTest(route=route):
                payload, solve = self._request(route, **options)
                solve.assert_not_called()
                self.assertEqual(payload["blocked"], blocked)
                self.assertNotIn("solver", payload)

    def test_exhausted_budget_does_not_touch_page_or_model(self):
        with _solver_env(**_ENABLED), mock.patch.object(solver_bridge, "missing_surface") as surface:
            summary = solver_bridge.try_solve_blocked_page(object(), engine="naver", deadline=0.0)
        self.assertFalse(summary["attempted"])
        surface.assert_not_called()

    def test_ucd_selenium_branch_stays_unwired(self):
        # 결정 기록: ucd(셀레니움) 경로는 PageHost 표가 달라 이번 접목에서 제외한다(문서 참조).
        self.assertNotIn("solver_bridge", self._function_source("_perform_search_ucd"))

    def test_response_summary_only_when_attempted(self):
        helper = self._function_source("_response_with_solver")
        self.assertIn('if solver.get("attempted"):', helper)

    def test_purpose_threaded_to_perform_search(self):
        with mock.patch.object(server, "time", mock.Mock(wraps=server.time, monotonic=lambda: 25.0)):
            _, solve = self._request("naver", budget_sec=8.5)
        self.assertEqual(solve.call_args.kwargs["purpose"], "official_title_verify")
        self.assertEqual(solve.call_args.kwargs["deadline"], 33.5)

    def test_healthz_exposes_solver_snapshot(self):
        with (
            _solver_env(**_ENABLED),
            mock.patch.object(server, "_cleanup_driver") as cleanup,
            TestClient(server.app) as client,
        ):
            health = client.get("/healthz").json()
            self.assertTrue(health["solver"]["enabled"])
            self.assertTrue(health["solver"]["provider_configured"])
            cleanup.assert_not_called()
        cleanup.assert_called_once_with()

    def test_cache_hit_does_not_replay_a_previous_solver_attempt(self):
        result = {"results": [{"title": "작품"}], "blocked": False, "provider": "naver",
                  "solver": {"attempted": True, "cleared": True}, "cached": False}
        with (
            mock.patch.object(server, "_CACHE", {}),
            mock.patch.object(server, "_perform_search", return_value=result) as perform,
            TestClient(server.app) as client,
        ):
            first = client.post("/search", json={"query": "작품"}).json()
            second = client.post("/search", json={"query": "작품"}).json()
            perform.assert_called_once()
            self.assertTrue(first["solver"]["cleared"])
            self.assertTrue(second["cached"])
            self.assertNotIn("solver", second)
            self.assertEqual(first["results"], second["results"])


if __name__ == "__main__":
    unittest.main()
