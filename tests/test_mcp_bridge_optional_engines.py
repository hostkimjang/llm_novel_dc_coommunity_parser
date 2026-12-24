import io
import json
import os
import unittest
from unittest.mock import patch

import httpx

from llm_batch.mcp_bridge import server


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
    "MCP_SEARCH_ENGINES": "naver,google cse",
    "MCP_SEARCH_FALLBACK_ENGINES": "naver,google cse",
    "MCP_SEARCH_MAX_RETRIES": "0",
    "MCP_SEARCH_MAX_PAGES": "1",
    "MCP_SEARCH_RETRY_ON_EMPTY": "0",
    "MCP_SEARCH_SOFT_FAIL": "0",
    "MCP_SEARCH_TIMEOUT_SEC": "20",
    "MCP_SEARCH_OPTIONAL_BUCKET": "8",
    "MCP_SEARCH_CSE_PRIORITY_RESERVE": "0",
    "MCP_SEARCH_CSE_PRIORITY_ONLY": "0",
    "MCP_OPENSERP_GOOGLE_URL": "",
    "MCP_OPENSERP_GOOGLE_TIMEOUT_SEC": "5",
    "HEADLESS_SEARCH_ENABLED": "0",
    "MCP_DIRECT_SEARCH_FALLBACK": "0",
    "MCP_DIRECT_SEARCH_EXACT_TITLE_ONLY": "0",
    "MCP_DISCOVER_PUBLIC_INSTANCES": "0",
}

_RESULTS = [
    {
        "title": "죽었다 깨어도 수선 - 노벨피아",
        "url": "https://novelpia.com/novel/233173",
        "content": "죽깨수 웹소설",
        "engine": "naver",
        "engines": ["naver"],
    }
]

_SUSPENDED = ["google cse", "Suspended: too many requests"]
_GOOGLE_URL = "http://openserp.test:7000"
_GOOGLE_ENGINE = "openserp google"


class McpBridgeOptionalEngineTest(unittest.TestCase):
    """보조 엔진(MCP_SEARCH_OPTIONAL_ENGINES)의 정지가 검색 실패로 번지지 않고, 예산과 쿨다운이 지켜지는지 본다."""

    def setUp(self):
        for name, value in (
            ("_OPTIONAL_ENGINE_STATE", {}),
            ("_ENDPOINT_BACKOFF_UNTIL", {}),
            ("HEADLESS_SEARCH_ENABLED", False),
            ("_HEADLESS_BACKOFF_UNTIL", 0.0),
        ):
            mocked = patch.object(server, name, value)
            mocked.start()
            self.addCleanup(mocked.stop)

    def _search(
        self, unresponsive, optional=None, extra_env=None, *,
        query="죽깨수", purpose="title_anchor_exact_probe", cse_only=False,
    ):
        env = dict(_BASE_ENV)
        if optional is not None:
            env["MCP_SEARCH_OPTIONAL_ENGINES"] = optional
        env.update(extra_env or {})
        payload = {"results": list(_RESULTS), "unresponsive_engines": unresponsive}
        with patch.dict(os.environ, env, clear=False):
            if optional is None:
                os.environ.pop("MCP_SEARCH_OPTIONAL_ENGINES", None)
            with patch.object(server.httpx, "get", return_value=_FakeResponse(payload)) as mocked:
                out = server.mcp_search(
                    server.SearchRequest(query=query, num_results=10, purpose=purpose, cse_only=cse_only)
                )
        return out, mocked.call_args.kwargs["params"]["engines"]

    def _dispatch(self, responses, *, extra_env=None, num_results=10, purpose="title_anchor_exact_probe"):
        env = {
            **_BASE_ENV,
            "MCP_SEARCH_OPTIONAL_ENGINES": "google cse",
            **(extra_env or {}),
        }
        with (
            patch.dict(os.environ, env, clear=False),
            patch.object(server.httpx, "get", side_effect=responses) as get,
            patch.object(server.time, "sleep"),
        ):
            result = server.mcp_search(
                server.SearchRequest(query="죽깨수", num_results=num_results, purpose=purpose)
            )
        return result, [call.kwargs["params"] for call in get.call_args_list]

    def test_optional_engine_suspension_is_not_degraded(self):
        out, _ = self._search([_SUSPENDED], optional="google cse")

        self.assertFalse(out["degraded"])
        self.assertEqual(out["unresponsive_engines"], [])
        self.assertEqual(out["optional_unresponsive_engines"], [_SUSPENDED])

    def test_without_optional_setting_behavior_is_unchanged(self):
        out, engines = self._search([_SUSPENDED])

        self.assertTrue(out["degraded"])
        self.assertEqual(out["unresponsive_engines"], [_SUSPENDED])
        self.assertEqual(out["optional_unresponsive_engines"], [])
        self.assertEqual(engines, "naver,google cse")

    def test_core_engine_failure_still_degrades(self):
        out, _ = self._search([["naver", "timeout"], _SUSPENDED], optional="google cse")

        self.assertTrue(out["degraded"])
        self.assertEqual(out["unresponsive_engines"], [["naver", "timeout"]])
        self.assertEqual(out["optional_unresponsive_engines"], [_SUSPENDED])

    def test_budget_drops_optional_engine_when_tokens_run_out(self):
        env = {"MCP_SEARCH_OPTIONAL_BUCKET": "2", "MCP_SEARCH_OPTIONAL_REFILL_SEC": "3600"}
        sent = [self._search([], optional="google cse", extra_env=env)[1] for _ in range(3)]
        out, _ = self._search([], optional="google cse", extra_env=env)

        self.assertEqual(sent, ["naver,google cse", "naver,google cse", "naver"])
        self.assertEqual(out["optional_engines_skipped"][0]["engine"], "google cse")
        self.assertEqual(out["optional_engines_skipped"][0]["reason"], "budget")
        self.assertFalse(out["degraded"])

    def test_normal_calls_preserve_cse_tokens_for_work_identification(self):
        env = {"MCP_SEARCH_CSE_PRIORITY_RESERVE": "4"}

        def search(purpose, query="죽깨수"):
            return self._search([], optional="google cse", extra_env=env, purpose=purpose, query=query)

        with patch.object(server, "_optional_now", return_value=1000.0):
            first_calls = [search("health_check")[1] for _ in range(4)]
            reserved, engines_when_reserved = search("contextual_search")
            priority_calls = [
                search("official_title_verify", "죽었다 깨어도 수선 site:novelpia.com")[1],
                search("character_age_probe", '"세진" "27세" 웹소설')[1],
                search("abbreviation_verification", "죽깨수 웹소설 작품 제목")[1],
                search("official_title_verify", "죽었다 깨어도 수선 site:novelpia.com")[1],
            ]
            depleted, engines_when_depleted = search("official_title_verify", "죽었다 깨어도 수선 site:novelpia.com")
            depleted_generic, _ = search("health_check")

        self.assertEqual(first_calls, ["naver,google cse"] * 4)
        self.assertEqual(engines_when_reserved, "naver")
        self.assertEqual(reserved["optional_engines_skipped"][0]["reason"], "priority_reserve")
        self.assertEqual(priority_calls, ["naver,google cse"] * 4)
        self.assertEqual(engines_when_depleted, "naver")
        self.assertEqual(depleted["optional_engines_skipped"][0]["reason"], "budget")
        self.assertEqual(depleted_generic["optional_engines_skipped"][0]["reason"], "budget")
        self.assertFalse(reserved["degraded"])

    def test_cse_only_diagnostic_can_use_reserved_tokens_and_obeys_cooldown(self):
        env = {
            "MCP_SEARCH_OPTIONAL_BUCKET": "4",
            "MCP_SEARCH_CSE_PRIORITY_RESERVE": "4",
            "MCP_SEARCH_CSE_PRIORITY_ONLY": "1",
            "MCP_SEARCH_CSE_MIN_INTERVAL_SEC": "245",
        }
        request = server.SearchRequest(query="죽깨수", purpose="health_check", cse_only=True)
        response = _FakeResponse({"results": [], "unresponsive_engines": [_SUSPENDED]})
        with (
            patch.dict(os.environ, {**_BASE_ENV, **env, "MCP_SEARCH_OPTIONAL_ENGINES": "google cse"}),
            patch.object(server, "_optional_now", return_value=1000.0),
            patch.object(server.httpx, "get", return_value=response) as get,
        ):
            first = server.mcp_search(request)
            second = server.mcp_search(request)

        get.assert_called_once()
        self.assertEqual(get.call_args.kwargs["params"]["engines"], "google cse")
        self.assertEqual(first["optional_unresponsive_engines"], [_SUSPENDED])
        self.assertEqual(second["optional_engines_skipped"][0]["reason"], "cooldown")

    def test_cse_priority_only_reserves_the_first_slot_and_the_next_paced_slot(self):
        env = {"MCP_SEARCH_CSE_PRIORITY_ONLY": "1", "MCP_SEARCH_CSE_MIN_INTERVAL_SEC": "245"}
        clock = [1000.0]

        def search(purpose):
            return self._search([], extra_env=env, purpose=purpose)

        with patch.object(server, "_optional_now", side_effect=lambda: clock[0]):
            first_routine, first_routine_engines = search("platform_title_search")
            first_priority, first_priority_engines = search("title_anchor_exact_probe")
            clock[0] += 244
            too_early, too_early_engines = search("official_title_verify")
            clock[0] += 1
            next_routine, next_routine_engines = search("alias_bridge_search")
            next_priority, next_priority_engines = search("candidate_alias_relation_source_probe")

        for result, engines in ((first_routine, first_routine_engines), (next_routine, next_routine_engines)):
            self.assertEqual(engines, "naver")
            self.assertEqual(result["optional_engines_skipped"][0]["reason"], "priority_only")
            self.assertEqual([row["engine"] for row in result["results"]], ["naver"])
            self.assertFalse(result["degraded"])
        for result, engines in ((first_priority, first_priority_engines), (next_priority, next_priority_engines)):
            self.assertEqual(engines, "naver,google cse")
            self.assertEqual(result["optional_engines_used"], ["google cse"])
        self.assertEqual(too_early_engines, "naver")
        self.assertEqual(too_early["optional_engines_skipped"][0]["reason"], "min_interval")
        self.assertEqual(too_early["optional_engines_skipped"][0]["retry_after_sec"], 1.0)

    def test_cse_priority_only_keeps_health_check_and_other_optional_engines(self):
        env = {"MCP_SEARCH_CSE_PRIORITY_ONLY": "1", "MCP_SEARCH_CSE_MIN_INTERVAL_SEC": "245"}
        with patch.object(server, "_optional_now", return_value=1000.0):
            health, health_engines = self._search([], optional="naver", extra_env=env, purpose="health_check")
            routine, routine_engines = self._search([], optional="naver", extra_env=env, purpose="platform_title_search")

        for result, engines, reason in ((health, health_engines, "health_check"), (routine, routine_engines, "priority_only")):
            self.assertEqual(engines, "naver")
            self.assertEqual(result["optional_engines_used"], ["naver"])
            self.assertEqual(result["optional_engines_skipped"][0]["reason"], reason)

    def test_cse_priority_only_reserves_slot_when_official_probe_is_site_and_single_term(self):
        env = {"MCP_SEARCH_CSE_PRIORITY_ONLY": "1", "MCP_SEARCH_CSE_MIN_INTERVAL_SEC": "245"}
        with patch.object(server, "_optional_now", return_value=1000.0):
            for query in ('site:novelpia.com/novel "후회프듀"', '"즉사무림" site:novelpia.com/novel/'):
                with self.subTest(query=query):
                    narrow, narrow_engines = self._search(
                        [], extra_env=env, query=query, purpose="title_anchor_official_probe",
                    )
                    self.assertEqual(narrow_engines, "naver")
                    self.assertFalse(narrow["search_dispatches"][0]["cse_priority"])
                    self.assertEqual(narrow["optional_engines_skipped"][0]["reason"], "priority_only")
                    self.assertEqual(narrow["search_dispatches"][0]["engine_result_counts"], {"naver": 1})
                    self.assertFalse(narrow["degraded"])

            contextual, contextual_engines = self._search(
                [], extra_env=env, query='site:novelpia.com/novel "후회프듀" 리카 엔딩',
                purpose="title_anchor_official_probe",
            )

        self.assertEqual(contextual_engines, "naver,google cse")
        self.assertTrue(contextual["search_dispatches"][0]["cse_priority"])
        self.assertEqual(contextual["optional_engines_used"], ["google cse"])

    def test_single_term_site_probe_demotion_only_applies_to_strict_anchor_search(self):
        narrow = 'site:novelpia.com/novel "후회프듀"'
        for query, purpose, strict, cse_only, expected_engines in (
            (narrow, "title_anchor_official_probe", "0", False, "naver,google cse"),
            (narrow, "official_title_verify", "1", False, "naver,google cse"),
            (narrow, "title_anchor_official_probe", "1", True, "google cse"),
            ('site:novelpia.com/novel "후회 안 하는 프로듀서"', "title_anchor_official_probe", "1", False, "naver,google cse"),
        ):
            with (
                self.subTest(query=query, purpose=purpose, strict=strict, cse_only=cse_only),
                patch.object(server, "_OPTIONAL_ENGINE_STATE", {}),
                patch.object(server, "_optional_now", return_value=1000.0),
            ):
                result, engines = self._search(
                    [], optional="google cse", extra_env={"MCP_SEARCH_CSE_PRIORITY_ONLY": strict},
                    query=query, purpose=purpose, cse_only=cse_only,
                )
                self.assertEqual(engines, expected_engines)
                self.assertTrue(result["search_dispatches"][0]["cse_priority"])
                self.assertEqual(result["optional_engines_used"], ["google cse"])

    def test_cse_priority_only_does_not_admit_a_second_page_or_retry(self):
        first_result = _FakeResponse({"results": list(_RESULTS)})
        empty = _FakeResponse({"results": []})
        unavailable = httpx.Response(503, request=httpx.Request("GET", "http://searxng.test:8080/search"))
        for initial, next_response, extra_env, dispatch_key in (
            (first_result, empty, {"MCP_SEARCH_MAX_PAGES": "2"}, "page"),
            (unavailable, first_result, {"MCP_SEARCH_MAX_RETRIES": "1"}, "attempt"),
        ):
            with (
                self.subTest(dispatch_key=dispatch_key),
                patch.object(server, "_OPTIONAL_ENGINE_STATE", {}),
            ):
                result, requests = self._dispatch(
                    [initial, next_response],
                    extra_env={"MCP_SEARCH_CSE_PRIORITY_ONLY": "1", **extra_env},
                    purpose="official_title_verify",
                )
                self.assertEqual([params["engines"] for params in requests], ["naver,google cse", "naver"])
                self.assertEqual(result["optional_engines_skipped"][0]["reason"], "priority_only")
                self.assertEqual(result["optional_engines_skipped"][0][dispatch_key], 2)

    def test_source_anchored_purposes_can_use_the_cse_reserve(self):
        env = {"MCP_SEARCH_OPTIONAL_BUCKET": "4", "MCP_SEARCH_CSE_PRIORITY_RESERVE": "4"}
        for purpose in (
            "title_anchor_official_probe",
            "title_anchor_exact_probe",
            "candidate_alias_relation_source_probe",
        ):
            with (
                self.subTest(purpose=purpose),
                patch.object(server, "_OPTIONAL_ENGINE_STATE", {}),
                patch.object(server, "_optional_now", return_value=1000.0),
            ):
                result, engines = self._search([], optional="google cse", extra_env=env, purpose=purpose)
                self.assertEqual(engines, "naver,google cse")
                self.assertEqual(result["optional_engines_skipped"], [])

    def test_generic_call_requires_a_whole_token_above_the_cse_reserve(self):
        env = {
            "MCP_SEARCH_OPTIONAL_BUCKET": "5",
            "MCP_SEARCH_CSE_PRIORITY_RESERVE": "4",
            "MCP_SEARCH_OPTIONAL_REFILL_SEC": "240",
        }
        clock = [1000.0]
        with patch.object(server, "_optional_now", side_effect=lambda: clock[0]):
            _, first = self._search([], optional="google cse", extra_env=env, purpose="health_check")
            clock[0] = 1239.0
            not_yet, second = self._search([], optional="google cse", extra_env=env, purpose="health_check")
            clock[0] = 1241.0
            _, third = self._search([], optional="google cse", extra_env=env, purpose="health_check")

        self.assertEqual((first, second, third), ("naver,google cse", "naver", "naver,google cse"))
        self.assertEqual(not_yet["optional_engines_skipped"][0]["reason"], "priority_reserve")

    def test_cse_reserve_does_not_apply_to_another_optional_engine(self):
        env = {
            "MCP_SEARCH_OPTIONAL_BUCKET": "4",
            "MCP_SEARCH_CSE_PRIORITY_RESERVE": "4",
            "MCP_SEARCH_ENGINES": "naver,bing",
        }
        result, engines = self._search([], optional="naver", extra_env=env, purpose="health_check")

        self.assertEqual(engines, "naver,bing")
        self.assertEqual(result["optional_engines_used"], ["naver"])
        self.assertEqual(result["optional_engines_skipped"], [])

    def test_work_identification_cannot_spend_reserve_on_next_page(self):
        with patch.object(server, "_optional_now", return_value=1000.0):
            result, requests = self._dispatch(
                [_FakeResponse({"results": list(_RESULTS)}), _FakeResponse({"results": []})],
                extra_env={
                    "MCP_SEARCH_MAX_PAGES": "2",
                    "MCP_SEARCH_OPTIONAL_BUCKET": "4",
                    "MCP_SEARCH_CSE_PRIORITY_RESERVE": "4",
                },
                purpose="official_title_verify",
            )

        self.assertEqual(
            [(params["pageno"], params["engines"]) for params in requests],
            [("1", "naver,google cse"), ("2", "naver")],
        )
        self.assertEqual(result["optional_engines_skipped"][0]["page"], 2)
        self.assertEqual(result["optional_engines_skipped"][0]["reason"], "priority_reserve")

    def test_work_identification_cannot_spend_reserve_on_retry(self):
        unavailable = httpx.Response(503, request=httpx.Request("GET", "http://searxng.test:8080/search"))
        with patch.object(server, "_optional_now", return_value=1000.0):
            result, requests = self._dispatch(
                [unavailable, _FakeResponse({"results": list(_RESULTS)})],
                extra_env={
                    "MCP_SEARCH_MAX_RETRIES": "1",
                    "MCP_SEARCH_OPTIONAL_BUCKET": "4",
                    "MCP_SEARCH_CSE_PRIORITY_RESERVE": "4",
                },
                purpose="abbreviation_verification",
            )

        self.assertEqual([params["engines"] for params in requests], ["naver,google cse", "naver"])
        self.assertEqual(result["retry_count"], 1)
        self.assertEqual(result["optional_engines_skipped"][0]["attempt"], 2)
        self.assertEqual(result["optional_engines_skipped"][0]["reason"], "priority_reserve")

    def test_failure_starts_cooldown_until_it_expires(self):
        env = {"MCP_SEARCH_OPTIONAL_BUCKET": "0", "MCP_SEARCH_OPTIONAL_COOLDOWN_SEC": "600"}
        clock = [1000.0]
        with patch.object(server, "_optional_now", side_effect=lambda: clock[0]):
            _, first = self._search([_SUSPENDED], optional="google cse", extra_env=env)
            out, second = self._search([], optional="google cse", extra_env=env)
            clock[0] += 601
            _, third = self._search([], optional="google cse", extra_env=env)

        self.assertEqual(first, "naver,google cse")
        self.assertEqual(second, "naver")
        self.assertEqual(out["optional_engines_skipped"][0]["reason"], "cooldown")
        self.assertEqual(third, "naver,google cse")
        self.assertEqual(server._OPTIONAL_ENGINE_STATE["google cse"]["failures"], 0)

    def test_cooldown_reopens_with_one_request_without_a_refilled_burst(self):
        env = {"MCP_SEARCH_OPTIONAL_BUCKET": "8", "MCP_SEARCH_OPTIONAL_COOLDOWN_SEC": "600"}
        clock = [1000.0]
        with patch.object(server, "_optional_now", side_effect=lambda: clock[0]):
            self._search([_SUSPENDED], optional="google cse", extra_env=env)
            clock[0] += 601
            _, first_after_expiry = self._search([], optional="google cse", extra_env=env)
            later, second_after_expiry = self._search([], optional="google cse", extra_env=env)

        self.assertEqual(first_after_expiry, "naver,google cse")
        self.assertEqual(second_after_expiry, "naver")
        self.assertEqual(later["optional_engines_skipped"][0]["reason"], "budget")

    def test_concurrent_optional_request_is_skipped_while_the_first_is_active(self):
        first, _ = server._reserve_optional_engines({"google cse"})
        second, skipped = server._reserve_optional_engines({"google cse"})
        server._release_optional_engines(first)
        third, _ = server._reserve_optional_engines({"google cse"})
        server._release_optional_engines(third)

        self.assertEqual(first, {"google cse"})
        self.assertEqual(second, set())
        self.assertEqual(skipped, [{"engine": "google cse", "reason": "in_flight"}])
        self.assertEqual(third, {"google cse"})

    def test_cse_interval_starts_at_completion_without_spending_reserved_budget(self):
        env = {
            **_BASE_ENV,
            "MCP_SEARCH_OPTIONAL_ENGINES": "google cse",
            "MCP_SEARCH_OPTIONAL_BUCKET": "5",
            "MCP_SEARCH_OPTIONAL_REFILL_SEC": "240",
            "MCP_SEARCH_CSE_PRIORITY_RESERVE": "4",
            "MCP_SEARCH_CSE_MIN_INTERVAL_SEC": "30",
        }
        clock = [1000.0]
        requests = []

        def search(_url, *, params, **_kwargs):
            requests.append(params["engines"])
            if len(requests) == 1:
                clock[0] += 4.0
            return _FakeResponse({"results": list(_RESULTS)})

        with (
            patch.dict(os.environ, env, clear=False),
            patch.object(server, "_optional_now", side_effect=lambda: clock[0]),
            patch.object(server.httpx, "get", side_effect=search),
            patch.object(server.time, "sleep") as sleep,
        ):
            server.mcp_search(server.SearchRequest(query="죽깨수", purpose="contextual_search"))
            clock[0] = 1008.0
            early = server.mcp_search(server.SearchRequest(query="죽깨수", purpose="official_title_verify"))
            self.assertAlmostEqual(server._OPTIONAL_ENGINE_STATE["google cse"]["tokens"], 4 + 8 / 240)
            clock[0] = 1034.0
            on_time = server.mcp_search(server.SearchRequest(query="죽깨수", purpose="official_title_verify"))
            sleep.assert_not_called()

        self.assertEqual(requests, ["naver,google cse", "naver", "naver,google cse"])
        self.assertEqual(early["optional_engines_skipped"][0]["reason"], "min_interval")
        self.assertEqual(early["optional_engines_skipped"][0]["retry_after_sec"], 26.0)
        self.assertEqual([row["engine"] for row in early["results"]], ["naver"])
        self.assertFalse(early["degraded"])
        self.assertEqual(on_time["optional_engines_used"], ["google cse"])

    def test_cse_interval_is_applied_after_transport_timeout(self):
        env = {
            "MCP_SEARCH_CSE_MIN_INTERVAL_SEC": "30",
            "MCP_SEARCH_SOFT_FAIL": "1",
        }
        clock = [2000.0]
        with patch.object(server, "_optional_now", side_effect=lambda: clock[0]):
            timeout, initial = self._dispatch([httpx.ReadTimeout("search timed out")], extra_env=env)
            clock[0] += 2.0
            skipped, next_page = self._dispatch([_FakeResponse({"results": list(_RESULTS)})], extra_env=env)
            clock[0] += 28.0
            resumed, after_interval = self._dispatch([_FakeResponse({"results": list(_RESULTS)})], extra_env=env)

        self.assertEqual(initial[0]["engines"], "naver,google cse")
        self.assertEqual(timeout["search_dispatches"][0]["error"], "ReadTimeout")
        self.assertEqual(next_page[0]["engines"], "naver")
        self.assertEqual(skipped["optional_engines_skipped"][0]["reason"], "min_interval")
        self.assertEqual(skipped["optional_engines_skipped"][0]["retry_after_sec"], 28.0)
        self.assertEqual(after_interval[0]["engines"], "naver,google cse")
        self.assertEqual(resumed["optional_engines_used"], ["google cse"])

    def test_cse_interval_preserves_in_flight_and_cooldown_precedence(self):
        env = {"MCP_SEARCH_CSE_MIN_INTERVAL_SEC": "120", "MCP_SEARCH_OPTIONAL_COOLDOWN_SEC": "60"}
        with (
            patch.dict(os.environ, env, clear=False),
            patch.object(server, "_optional_now", return_value=3000.0),
        ):
            active, _ = server._reserve_optional_engines({"google cse"})
            _, while_active = server._reserve_optional_engines({"google cse"})
            server._record_optional_engine_outcome(active, [_SUSPENDED])
            server._release_optional_engines(active)
            _, after_failure = server._reserve_optional_engines({"google cse"})

        self.assertEqual(active, {"google cse"})
        self.assertEqual(while_active, [{"engine": "google cse", "reason": "in_flight"}])
        self.assertEqual(after_failure[0]["reason"], "cooldown")
        self.assertEqual(after_failure[0]["retry_after_sec"], 60.0)

    def test_other_optional_engines_do_not_inherit_cse_interval(self):
        env = {
            "MCP_SEARCH_CSE_MIN_INTERVAL_SEC": "30",
            "MCP_SEARCH_OPTIONAL_BUCKET": "8",
        }
        with (
            patch.dict(os.environ, env, clear=False),
            patch.object(server, "_optional_now", return_value=4000.0),
        ):
            all_engines = {"google cse", "naver"}
            first, _ = server._reserve_optional_engines(all_engines)
            server._release_optional_engines(first)
            second, skipped = server._reserve_optional_engines(all_engines)
            server._release_optional_engines(second)

        self.assertEqual(first, all_engines)
        self.assertEqual(second, {"naver"})
        self.assertEqual(skipped[0]["reason"], "min_interval")
        self.assertEqual(skipped[0]["retry_after_sec"], 30.0)

    def test_health_check_leaves_first_cse_slot_for_work_when_pacing_enabled(self):
        env = {"MCP_SEARCH_CSE_MIN_INTERVAL_SEC": "90"}
        with patch.object(server, "_optional_now", return_value=5000.0):
            health, health_engines = self._search([], optional="google cse", extra_env=env, purpose="health_check")
            priority, priority_engines = self._search(
                [], optional="google cse", extra_env=env, purpose="official_title_verify",
            )

        self.assertEqual(health_engines, "naver")
        self.assertEqual(health["optional_engines_used"], [])
        self.assertEqual(health["optional_engines_skipped"][0]["reason"], "health_check")
        self.assertEqual(priority_engines, "naver,google cse")
        self.assertEqual(priority["optional_engines_used"], ["google cse"])

    def test_bootstrap_preserves_active_cooldown_and_failure_streak(self):
        bootstrap = json.dumps({"google cse": {"cooldown_until_unix": 2600, "failures": 2}})
        env = {"MCP_SEARCH_OPTIONAL_BOOTSTRAP_STATE": bootstrap, "MCP_SEARCH_OPTIONAL_COOLDOWN_SEC": "600"}
        clock = [1000.0]
        with (
            patch.object(server, "_optional_now", side_effect=lambda: clock[0]),
            patch.object(server.time, "time", return_value=2000.0),
            patch.object(server, "_OPTIONAL_BOOTSTRAP_STARTED_AT", 1900.0),
        ):
            waiting, first = self._search([], optional="google cse", extra_env=env)
            clock[0] += 601
            _, after_expiry = self._search([_SUSPENDED], optional="google cse", extra_env=env)

        self.assertEqual(first, "naver")
        self.assertEqual(waiting["optional_engines_skipped"][0]["retry_after_sec"], 600)
        self.assertEqual(after_expiry, "naver,google cse")
        self.assertEqual(server._OPTIONAL_ENGINE_STATE["google cse"]["failures"], 3)

    def test_first_search_after_bootstrap_expiry_retains_only_a_live_startup_streak(self):
        bootstrap = json.dumps({"google cse": {"cooldown_until_unix": 2600, "failures": 2}})
        env = {"MCP_SEARCH_OPTIONAL_BOOTSTRAP_STATE": bootstrap, "MCP_SEARCH_OPTIONAL_COOLDOWN_SEC": "600"}

        for started_at, expected_failures in ((2500.0, 3), (2610.0, 1)):
            with (
                self.subTest(started_at=started_at),
                patch.dict(server._OPTIONAL_ENGINE_STATE, clear=True),
                patch.object(server, "_optional_now", return_value=1000.0),
                patch.object(server.time, "time", return_value=2700.0),
                patch.object(server, "_OPTIONAL_BOOTSTRAP_STARTED_AT", started_at),
            ):
                _, search_engines = self._search([_SUSPENDED], optional="google cse", extra_env=env)
                waiting, _ = self._search([], optional="google cse", extra_env=env)

                self.assertEqual(search_engines, "naver,google cse")
                self.assertEqual(server._OPTIONAL_ENGINE_STATE["google cse"]["failures"], expected_failures)
                self.assertEqual(waiting["optional_engines_skipped"][0]["retry_after_sec"],
                                 600 * 2 ** (expected_failures - 1))

    def test_each_search_logs_optional_engine_usage_as_json(self):
        env = {"MCP_SEARCH_OPTIONAL_BUCKET": "1", "MCP_SEARCH_OPTIONAL_REFILL_SEC": "3600"}
        with patch.object(server.sys, "stderr", new_callable=io.StringIO) as err:
            self._search([_SUSPENDED], optional="google cse", extra_env=env)
            self._search([], optional="google cse", extra_env=env)
        prefix = "[mcp-bridge] optional engines: "
        records = [json.loads(line[len(prefix):]) for line in err.getvalue().splitlines() if line.startswith(prefix)]

        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["used"], ["google cse"])
        self.assertEqual(records[0]["failed"][0][0], "google cse")
        self.assertEqual(records[1]["used"], [])
        self.assertEqual(records[1]["skipped"][0]["engine"], "google cse")
        self.assertIn(records[1]["skipped"][0]["reason"], {"budget", "cooldown"})

    def test_second_page_reserves_its_own_optional_engine_budget(self):
        result, requests = self._dispatch(
            [_FakeResponse({"results": list(_RESULTS)}), _FakeResponse({"results": []})],
            extra_env={
                "MCP_SEARCH_MAX_PAGES": "2",
                "MCP_SEARCH_OPTIONAL_BUCKET": "1",
                "MCP_SEARCH_OPTIONAL_REFILL_SEC": "3600",
            },
        )
        self.assertEqual(
            [(params["pageno"], params["engines"]) for params in requests],
            [("1", "naver,google cse"), ("2", "naver")],
        )
        self.assertFalse(result["degraded"])
        self.assertEqual(result["optional_engines_skipped"][0]["page"], 2)
        self.assertEqual(result["optional_engines_skipped"][0]["reason"], "budget")

    def test_second_page_errors_keep_first_page_and_start_optional_cooldown(self):
        naver_timeout = ["naver", "timeout"]
        with patch.object(server, "_optional_now", return_value=1000.0):
            result, requests = self._dispatch(
                [
                    _FakeResponse({"results": list(_RESULTS)}),
                    _FakeResponse({"results": [], "unresponsive_engines": [naver_timeout, _SUSPENDED]}),
                ],
                extra_env={
                    "MCP_SEARCH_MAX_PAGES": "2",
                    "MCP_SEARCH_OPTIONAL_BUCKET": "2",
                    "MCP_SEARCH_OPTIONAL_COOLDOWN_SEC": "200",
                },
            )
        self.assertEqual([params["engines"] for params in requests], ["naver,google cse"] * 2)
        self.assertEqual([row["url"] for row in result["results"]], [_RESULTS[0]["url"]])
        self.assertTrue(result["partial"])
        self.assertTrue(result["degraded"])
        self.assertEqual(result["unresponsive_engines"], [naver_timeout])
        self.assertEqual(result["optional_unresponsive_engines"], [_SUSPENDED])
        self.assertEqual(result["search_dispatches"][1]["unresponsive_engines"], [naver_timeout])
        self.assertEqual(server._OPTIONAL_ENGINE_STATE["google cse"]["cooldown_until"], 1200.0)

    def test_all_engines_in_cooldown_skip_search_and_fallbacks(self):
        env = {
            "MCP_SEARCH_ENGINES": "google cse",
            "MCP_SEARCH_FALLBACK_ENGINES": "google cse",
            "MCP_DIRECT_SEARCH_FALLBACK": "1",
        }
        with patch.object(server, "_optional_now", return_value=1000.0):
            self._dispatch(
                [_FakeResponse({"results": [], "unresponsive_engines": [_SUSPENDED]})],
                extra_env={**env, "MCP_DIRECT_SEARCH_FALLBACK": "0"},
            )
            with (
                patch.object(server, "HEADLESS_SEARCH_ENABLED", True),
                patch.object(server, "_call_headless_search") as headless,
                patch.object(server, "_call_direct_search_fallback") as direct,
            ):
                result, requests = self._dispatch([], extra_env=env)
                headless.assert_not_called()
                direct.assert_not_called()
        self.assertEqual(requests, [])
        self.assertTrue(result["degraded"])
        self.assertEqual(result["engine_errors"], ["no_eligible_searxng_engines"])
        self.assertEqual(result["search_dispatches"][0]["status"], "skipped")
        self.assertEqual(result["optional_engines_skipped"][0]["reason"], "cooldown")

    def test_retry_after_http_503_reserves_optional_engine_budget_again(self):
        unavailable = httpx.Response(503, request=httpx.Request("GET", "http://searxng.test:8080/search"))
        result, requests = self._dispatch(
            [unavailable, _FakeResponse({"results": list(_RESULTS)})],
            extra_env={
                "MCP_SEARCH_MAX_RETRIES": "1",
                "MCP_SEARCH_OPTIONAL_BUCKET": "1",
                "MCP_SEARCH_OPTIONAL_REFILL_SEC": "3600",
            },
        )
        self.assertEqual([params["engines"] for params in requests], ["naver,google cse", "naver"])
        self.assertEqual(result["retry_count"], 1)
        self.assertEqual(result["search_dispatches"][0]["http_status"], 503)
        self.assertEqual(result["optional_engines_skipped"][0]["attempt"], 2)

    def test_openserp_replaces_searxng_google_engines_when_opted_in(self):
        google_result = {
            **_RESULTS[0],
            "url": "https://gall.dcinside.com/mgallery/board/view/?id=genrenovel&no=12345",
            "engine": _GOOGLE_ENGINE,
            "engines": [_GOOGLE_ENGINE],
        }
        with patch.object(server, "search_openserp_google", return_value=[google_result]) as google:
            result, requests = self._dispatch(
                [_FakeResponse({"results": list(_RESULTS)})],
                extra_env={
                    "MCP_OPENSERP_GOOGLE_URL": _GOOGLE_URL,
                    "MCP_SEARCH_ENGINES": "google,naver,google cse",
                },
                num_results=2,
            )
        google.assert_called_once_with(_GOOGLE_URL, "죽깨수", 2, timeout_sec=5.0)
        self.assertEqual([params["engines"] for params in requests], ["naver"])
        self.assertEqual([row["engine"] for row in result["results"]], ["naver", _GOOGLE_ENGINE])
        self.assertEqual([row["provider"] for row in result["search_dispatches"]], ["searxng", "openserp"])

    def test_openserp_throttle_honors_retry_after_and_leaves_naver_clean(self):
        error = server.OpenSerpError("rate_limited", retry_after_sec=120)
        env = {
            "MCP_OPENSERP_GOOGLE_URL": _GOOGLE_URL,
            "MCP_SEARCH_OPTIONAL_COOLDOWN_SEC": "30",
            "MCP_SEARCH_OPTIONAL_COOLDOWN_MAX_SEC": "60",
        }
        clock = [1000.0]
        with (
            patch.object(server, "search_openserp_google", side_effect=error) as google,
            patch.object(server, "_optional_now", side_effect=lambda: clock[0]),
        ):
            first, _ = self._dispatch([_FakeResponse({"results": list(_RESULTS)})], extra_env=env)
            clock[0] += 61.0
            second, _ = self._dispatch([_FakeResponse({"results": list(_RESULTS)})], extra_env=env)
            google.assert_called_once()
        for result in (first, second):
            self.assertFalse(result["degraded"])
            self.assertEqual([row["engine"] for row in result["results"]], ["naver"])
        self.assertEqual(first["optional_unresponsive_engines"], [[_GOOGLE_ENGINE, "rate_limited"]])
        self.assertEqual(second["optional_engines_skipped"][0]["reason"], "cooldown")
        self.assertEqual(second["optional_engines_skipped"][0]["retry_after_sec"], 59.0)

    def test_openserp_disabled_keeps_the_configured_searxng_engines(self):
        with patch.object(server, "search_openserp_google") as google:
            result, requests = self._dispatch(
                [_FakeResponse({"results": list(_RESULTS)})],
                extra_env={"MCP_SEARCH_ENGINES": "google,naver,google cse"},
            )
            google.assert_not_called()
        self.assertEqual([params["engines"] for params in requests], ["google,naver,google cse"])
        self.assertEqual([row["provider"] for row in result["search_dispatches"]], ["searxng"])

    def test_openserp_busy_worker_skips_without_spending_budget(self):
        records = []
        with (
            patch.object(server, "_OPENSERP_GOOGLE_LOCK") as lock,
            patch.object(server, "search_openserp_google") as google,
        ):
            lock.acquire.return_value = False
            result = server._dispatch_openserp_google(_GOOGLE_URL, "죽깨수", 2, 5.0, records)
            lock.acquire.assert_called_once_with(blocking=False)
            lock.release.assert_not_called()
            google.assert_not_called()
        self.assertEqual(result, [])
        self.assertEqual(records[0]["status"], "skipped")
        self.assertEqual(records[0]["optional_skipped"], [{"engine": _GOOGLE_ENGINE, "reason": "busy"}])
        self.assertEqual(server._OPTIONAL_ENGINE_STATE, {})

    def test_openserp_under_100ms_remaining_skips_without_spending_budget(self):
        records = []
        with patch.object(server, "search_openserp_google") as google:
            result = server._dispatch_openserp_google(_GOOGLE_URL, "죽깨수", 2, 0.09, records)
            google.assert_not_called()
        self.assertEqual(result, [])
        self.assertEqual(records[0]["status"], "skipped")
        self.assertEqual(records[0]["optional_skipped"], [{"engine": _GOOGLE_ENGINE, "reason": "deadline"}])
        self.assertEqual(server._OPTIONAL_ENGINE_STATE, {})


if __name__ == "__main__":
    unittest.main()

