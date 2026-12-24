import os
import unittest
from unittest.mock import patch

import httpx

from llm_batch.mcp_bridge import server


class McpBridgeDirectSearchTest(unittest.TestCase):
    def test_novel_status_ignores_hiatus_and_tag_editor_js_but_recognizes_a_deletion_notice(self):
        url = "https://novelpia.com/novel/511200"
        header = "<title>달빛 기차의 등불</title><h1>달빛 기차의 등불</h1>"
        text = "<p>작가 새벽별</p><p>연재중단</p><p>회차 23회차</p><p>" + "깊은 밤에 기차가 떠난다. " * 10 + "</p>"
        modal = "<script>function clearTag() { alert('나만의태그 정보가 삭제 되었습니다'); }</script>"
        detail = server._extract_novel_platform_info(header + text + modal, url)
        self.assertEqual((detail["content_status"], detail["serialization_status"]), ("active", "hiatus"))
        self.assertEqual(server._extract_novel_platform_info(header + "<p>해당 작품은 삭제되었습니다.</p>", url)["content_status"], "deleted")

    def test_direct_search_parser_keeps_platform_result(self):
        html = """
        <html><body>
          <a href="https://search.naver.com/search.naver?query=x">ignore search</a>
          <a href="https://novel.munpia.com/530500">판초우의의 마법사 - 문피아</a>
          <a href="https://series.naver.com/novel/detail.series?productNo=14207846">판초우의의 마법사</a>
        </body></html>
        """

        items = server._normalize_direct_search_items(
            html=html,
            provider="naver",
            base_url="https://search.naver.com/search.naver?query=x",
            query="판초우의의 마법사",
            purpose="official_title_verify",
            limit=5,
        )

        self.assertEqual([item["url"] for item in items], [
            "https://novel.munpia.com/530500",
            "https://series.naver.com/novel/detail.series?productNo=14207846",
        ])
        self.assertTrue(all(item["engine"] == "direct_naver" for item in items))

    def test_bing_redirect_url_is_decoded(self):
        encoded = "a1aHR0cHM6Ly9ub3ZlbC5tdW5waWEuY29tLzUzMDUwMA"
        url = f"https://www.bing.com/ck/a?!&&u={encoded}&ntb=1"

        self.assertEqual(
            server._clean_direct_search_url(url),
            "https://novel.munpia.com/530500",
        )

    def test_breadcrumb_title_is_recovered_from_namu_url(self):
        html = """
        <html><body>
          <a href="https://namu.wiki/w/%ED%83%90%EC%8B%9D%EC%9D%98%20%EC%9E%AC%EB%A6%BC">나무위키 namu.wiki ›</a>
          <a href="https://www.naver.com">NAVER</a>
          <a href="https://ader.naver.com/v1/ad-click">탐식의재림 광고</a>
        </body></html>
        """

        items = server._normalize_direct_search_items(
            html=html,
            provider="naver",
            base_url="https://search.naver.com/search.naver?query=x",
            query="탐식의 재림",
            purpose="official_title_verify",
            limit=5,
        )

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "탐식의 재림")
        self.assertEqual(items[0]["url"], "https://namu.wiki/w/탐식의 재림")

    def test_direct_fallback_reason_only_for_empty_or_degraded_low(self):
        self.assertEqual(
            server._direct_search_fallback_reason(
                filtered_items=[],
                degraded=False,
                possible_throttle=False,
                num_results=8,
            ),
            "empty_results",
        )
        self.assertEqual(
            server._direct_search_fallback_reason(
                filtered_items=[{"title": "x", "url": "https://example.com"}],
                degraded=True,
                possible_throttle=False,
                num_results=8,
            ),
            "degraded_low_accepted",
        )
        self.assertEqual(
            server._direct_search_fallback_reason(
                filtered_items=[
                    {"title": "a", "url": "https://example.com/a"},
                    {"title": "b", "url": "https://example.com/b"},
                    {"title": "c", "url": "https://example.com/c"},
                ],
                degraded=True,
                possible_throttle=False,
                num_results=8,
            ),
            "",
        )

    def test_direct_fallback_reason_detects_bridge_filter_collapse(self):
        raw_items = [
            {"title": f"Noise {idx}", "url": f"https://example.com/{idx}", "content": "Online timer"}
            for idx in range(10)
        ]
        filtered_out = [
            {**item, "filter_reason": "no_hangul:other"}
            for item in raw_items
        ]

        self.assertEqual(
            server._direct_search_fallback_reason(
                filtered_items=[],
                raw_items=raw_items,
                filtered_out_items=filtered_out,
                filter_reason_counts={"no_hangul": 10},
                degraded=False,
                possible_throttle=False,
                num_results=10,
            ),
            "low_bridge_after_filter",
        )

    def test_direct_fallback_readyz_requires_explicit_canary_gate(self):
        with patch.dict("os.environ", {}, clear=False):
            self.assertFalse(server._direct_search_fallback_readyz_ok())

        with patch.dict(
            "os.environ",
            {
                "MCP_DIRECT_SEARCH_FALLBACK_READYZ_OK": "1",
                "MCP_DIRECT_SEARCH_FALLBACK": "1",
                "MCP_DIRECT_SEARCH_PROVIDERS": "naver,bing",
            },
            clear=False,
        ):
            self.assertTrue(server._direct_search_fallback_readyz_ok())

        with patch.dict(
            "os.environ",
            {
                "MCP_DIRECT_SEARCH_FALLBACK_READYZ_OK": "1",
                "MCP_DIRECT_SEARCH_FALLBACK": "0",
                "MCP_DIRECT_SEARCH_PROVIDERS": "naver,bing",
            },
            clear=False,
        ):
            self.assertFalse(server._direct_search_fallback_readyz_ok())

    def test_direct_search_ranking_prefers_official_detail_over_reference_or_community(self):
        items = [
            {
                "title": "즉사기 들고 무림에 떨어지다",
                "url": "https://namu.wiki/w/%EC%A6%89%EC%82%AC%EA%B8%B0",
                "content": "즉사기 들고 무림에 떨어지다",
            },
            {
                "title": "즉사기 들고 무림에 떨어지다",
                "url": "https://gall.dcinside.com/mgallery/board/view/?id=genrenovel&no=1",
                "content": "즉사기 들고 무림에 떨어지다",
            },
            {
                "title": "즉사기 들고 무림에 떨어지다",
                "url": "https://novelpia.com/novel/102155",
                "content": "즉사기 들고 무림에 떨어지다",
            },
        ]

        ranked = server._rank_direct_search_items(items, "즉사기 들고 무림에 떨어지다")

        self.assertEqual(ranked[0]["url"], "https://novelpia.com/novel/102155")

    def test_series_product_number_detail_query_is_preserved(self):
        html = """
        <html><body>
          <a href="https://series.naver.com/novel/detail.series?productNo=14041321">작품 상세</a>
          <a href="https://series.naver.com/search/search.series?t=novel&fs=novel&q=x">검색</a>
        </body></html>
        """

        items = server._normalize_direct_search_items(
            html=html,
            provider="bing",
            base_url="https://www.bing.com/search?q=x",
            query="작품 상세",
            purpose="official_title_verify",
            limit=5,
        )
        ranked = server._rank_direct_search_items(items, "작품 상세")

        self.assertEqual(ranked[0]["url"], "https://series.naver.com/novel/detail.series?productNo=14041321")


_SEARXNG = "http://warp-primary.test:8080"
_OTHER_SEARXNG = "http://warp-secondary.test:8080"
_QUERY = '"세진" "27세" 웹소설'
_RECALL_QUERY = "세진 27세 본작 웹소설"
_ENV = {
    "SEARCHXNG_URL": _SEARXNG,
    "SEARCHXNG_URLS": f"{_SEARXNG},{_OTHER_SEARXNG}",
    "MCP_SEARCH_ENGINES": "google,bing,naver,google cse",
    "MCP_SEARCH_FALLBACK_ENGINES": "google,bing,naver,google cse",
    "MCP_SEARCH_OPTIONAL_ENGINES": "google cse",
    "MCP_SEARCH_OPTIONAL_BUCKET": "8",
    "MCP_SEARCH_OPTIONAL_REFILL_SEC": "240",
    "MCP_SEARCH_OPTIONAL_COOLDOWN_SEC": "900",
    "MCP_SEARCH_OPTIONAL_COOLDOWN_MAX_SEC": "7200",
    "MCP_SEARCH_MAX_RETRIES": "0",
    "MCP_SEARCH_MAX_PAGES": "1",
    "MCP_SEARCH_RETRY_ON_EMPTY": "0",
    "MCP_SEARCH_SOFT_FAIL": "0",
    "MCP_SEARCH_TIMEOUT_SEC": "20",
    "MCP_OPENSERP_GOOGLE_URL": "",
    "HEADLESS_SEARCH_ENABLED": "0",
    "MCP_DIRECT_SEARCH_FALLBACK": "0",
    "MCP_DIRECT_SEARCH_EXACT_TITLE_ONLY": "0",
    "MCP_DISCOVER_PUBLIC_INSTANCES": "0",
}
_CSE_FAILURE = ["google cse", "너무 많은 요청"]
_PRIMARY_ROW = {
    "title": "이세진(TeSTAR)",
    "url": "https://namu.wiki/w/이세진(TeSTAR)",
    "content": "웹소설 데뷔 못 하면 죽는 병 걸림의 등장인물 이세진의 인터뷰, 27세 이후의 근황",
    "engine": "naver",
    "engines": ["naver"],
}
_RECALL_ROW = {
    "title": "마법소녀ㄴ은 은퇴하고 싶다",
    "url": "https://namu.wiki/w/마법소녀ㄴ은%20은퇴하고%20싶다",
    "content": (
        "마법소녀 한세진 - 앨리스 본작의 주인공. 마법소녀명은 [앨리스]. "
        "S랭크 4위. 본작 시작 시점에서 27세, 이후 해를 넘기며 28세가 되었으나 "
        "나이와 완전히 따로 노는 동안의 소유자."
    ),
    "engine": "naver",
    "engines": ["naver"],
}


class McpSameShardCharacterAgeTest(unittest.TestCase):
    def _search(
        self, primary, recall=None, *, cooldown=False, query=_QUERY,
        purpose="character_age_probe", limit=10, extra_env=None,
    ):
        optional_state = (
            {"google cse": {"tokens": 8, "updated": 1000, "cooldown_until": 1100, "failures": 1}}
            if cooldown else {}
        )
        responses = [primary] if recall is None else [primary, recall]

        def respond(url, *, params, headers, timeout):
            self.assertEqual(url, f"{_SEARXNG}/search")
            self.assertTrue(responses, f"unexpected dispatch: {params}")
            response = responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return httpx.Response(200, json=response, request=httpx.Request("GET", url))

        with (
            patch.dict(os.environ, {**_ENV, **(extra_env or {})}, clear=True),
            patch.object(server, "_OPTIONAL_ENGINE_STATE", optional_state),
            patch.object(server, "_ENDPOINT_BACKOFF_UNTIL", {}),
            patch.object(server, "_optional_now", return_value=1000),
            patch.object(server, "HEADLESS_SEARCH_ENABLED", False),
            patch.object(server.httpx, "get", side_effect=respond) as get,
        ):
            payload = server.mcp_search(server.SearchRequest(query=query, num_results=limit, purpose=purpose))
        sent = [(c.kwargs["params"]["q"], c.kwargs["params"]["engines"]) for c in get.call_args_list]
        return payload, sent

    def test_recovers_on_cse_cooldown_with_one_naver_dispatch_and_original_result_cap(self):
        payload, requests = self._search(
            {"results": [_PRIMARY_ROW]}, {"results": [_RECALL_ROW]}, cooldown=True, limit=2,
        )

        self.assertEqual(requests, [(_QUERY, "google,bing,naver"), (_RECALL_QUERY, "naver")])
        self.assertEqual(payload["query"], _QUERY)
        self.assertTrue(payload["same_shard_character_age_recovered"])
        self.assertEqual([row["title"] for row in payload["results"]], [_RECALL_ROW["title"], _PRIMARY_ROW["title"]])
        self.assertFalse(payload["degraded"])
        self.assertTrue(payload["search_request_id"])
        self.assertEqual(payload["optional_engines_skipped"][0]["reason"], "cooldown")
        self.assertEqual(payload["search_dispatches"][-1]["sent_engines"], ["naver"])

    def test_recovers_on_explicit_cse_failure_and_keeps_failure_diagnostics(self):
        payload, requests = self._search(
            {"results": [_PRIMARY_ROW], "unresponsive_engines": [_CSE_FAILURE]},
            {"results": [_RECALL_ROW]}, limit=1,
        )

        self.assertEqual(requests, [(_QUERY, "google,bing,naver,google cse"), (_RECALL_QUERY, "naver")])
        self.assertTrue(payload["same_shard_character_age_recovered"])
        self.assertEqual([row["title"] for row in payload["results"]], [_RECALL_ROW["title"]])
        self.assertEqual(payload["optional_unresponsive_engines"], [_CSE_FAILURE])
        self.assertFalse(payload["degraded"])

    def test_unqualified_recall_preserves_original_results(self):
        for content in (
            "한세진 - 앨리스 본작의 주인공. 본작 시작 시점에서 26세.",
            "한세진 - 앨리스 본작의 주인공. 친구 한유이는 본작 시작 시점에서 27세.",
            "한세진 - 앨리스 본작의 등장인물. 본작 시작 시점에서 27세.",
        ):
            with self.subTest(content=content):
                payload, requests = self._search(
                    {"results": [_PRIMARY_ROW]}, {"results": [{**_RECALL_ROW, "content": content}]}, cooldown=True,
                )
                self.assertEqual(requests, [(_QUERY, "google,bing,naver"), (_RECALL_QUERY, "naver")])
                self.assertFalse(payload["same_shard_character_age_recovered"])
                self.assertEqual([row["title"] for row in payload["results"]], [_PRIMARY_ROW["title"]])

    def test_recall_timeout_keeps_original_results_on_same_shard(self):
        payload, requests = self._search(
            {"results": [_PRIMARY_ROW]}, httpx.ReadTimeout("read timed out"), cooldown=True,
        )

        self.assertEqual(requests, [(_QUERY, "google,bing,naver"), (_RECALL_QUERY, "naver")])
        self.assertFalse(payload["same_shard_character_age_recovered"])
        self.assertEqual([row["title"] for row in payload["results"]], [_PRIMARY_ROW["title"]])

    def test_recall_is_scoped_to_exact_probe_optional_gap_and_missing_proof(self):
        for query, purpose, rows, cooldown, overrides in (
            (_QUERY, "character_age_probe", [_PRIMARY_ROW], False, {}),
            (_QUERY, "character_age_probe", [_PRIMARY_ROW], True, {"MCP_SEARCH_ENGINES": "bing,google cse"}),
            (_QUERY, "character_age_probe", [_RECALL_ROW], True, {}),
            (_QUERY, "title_discovery", [_PRIMARY_ROW], True, {}),
            (_QUERY + " site:example.test", "character_age_probe", [_PRIMARY_ROW], True, {}),
        ):
            with self.subTest(query=query, purpose=purpose, cooldown=cooldown, overrides=overrides):
                payload, requests = self._search(
                    {"results": rows}, cooldown=cooldown, query=query, purpose=purpose, extra_env=overrides,
                )
                self.assertEqual(len(requests), 1)
                self.assertFalse(payload["same_shard_character_age_recovered"])


class McpCseOnlyDiagnosticTest(unittest.TestCase):
    def _search(self, upstream, *, state=None, extra_env=None):
        env = {
            **_ENV,
            "MCP_SEARCH_MAX_RETRIES": "3",
            "MCP_SEARCH_MAX_PAGES": "3",
            "MCP_SEARCH_RETRY_ON_EMPTY": "1",
            "MCP_SEARCH_SOFT_FAIL": "1",
            "MCP_DIRECT_SEARCH_FALLBACK": "1",
            "MCP_DIRECT_SEARCH_EXACT_TITLE_ONLY": "1",
            **(extra_env or {}),
        }
        optional_state = {"google cse": state.copy()} if state is not None else {}

        def respond(url, *, params, headers, timeout):
            self.assertEqual(url, f"{_SEARXNG}/search")
            self.assertEqual(params["q"], _QUERY)
            self.assertEqual(params["engines"], "google cse")
            self.assertEqual(params["pageno"], "1")
            if isinstance(upstream, Exception):
                raise upstream
            self.assertIsNotNone(upstream, "CSE was dispatched despite its admission gate")
            return httpx.Response(200, json=upstream, request=httpx.Request("GET", url))

        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(server, "_OPTIONAL_ENGINE_STATE", optional_state),
            patch.object(server, "_ENDPOINT_BACKOFF_UNTIL", {}),
            patch.object(server, "_optional_now", return_value=1000),
            patch.object(server, "HEADLESS_SEARCH_ENABLED", True),
            patch.object(server.httpx, "get", side_effect=respond) as get,
            patch.object(server, "_dispatch_openserp_google", side_effect=AssertionError("OpenSERP was used")),
            patch.object(server, "_call_headless_search", side_effect=AssertionError("headless was used")),
            patch.object(server, "_call_direct_search_fallback", side_effect=AssertionError("direct search was used")),
        ):
            result = server.mcp_search(server.SearchRequest(
                query=_QUERY, num_results=10, purpose="character_age_probe", cse_only=True,
            ))
        self.assertIs(result["cse_only"], True)
        self.assertEqual(result["query"], _QUERY)
        self.assertTrue(result["search_request_id"])
        return result, get.call_count

    def test_exact_cse_only_search_uses_the_configured_local_provider_once(self):
        cse_row = {**_RECALL_ROW, "engine": "google cse", "engines": ["google cse"]}
        result, count = self._search({"results": [cse_row]})

        self.assertEqual(count, 1)
        self.assertEqual([row["title"] for row in result["results"]], [cse_row["title"]])
        self.assertEqual(len(result["search_dispatches"]), 1)
        self.assertEqual(result["search_dispatches"][0]["sent_engines"], ["google cse"])
        self.assertEqual(result["optional_engines_used"], ["google cse"])

    def test_cse_only_request_obeys_cooldown_and_budget_without_get(self):
        for reason, state in (
            ("cooldown", {"tokens": 8, "updated": 1000, "cooldown_until": 1100, "failures": 1}),
            ("budget", {"tokens": 0, "updated": 1000, "cooldown_until": 0, "failures": 0}),
        ):
            with self.subTest(reason=reason):
                result, count = self._search(None, state=state)
                self.assertEqual(count, 0)
                self.assertEqual(result["results"], [])
                self.assertEqual(result["optional_engines_skipped"][0]["reason"], reason)

    def test_cse_only_request_keeps_upstream_rate_limit_evidence_without_fallback(self):
        result, count = self._search({"results": [], "unresponsive_engines": [_CSE_FAILURE]})

        self.assertEqual(count, 1)
        self.assertEqual(result["results"], [])
        self.assertEqual(result["optional_unresponsive_engines"], [_CSE_FAILURE])
        self.assertEqual(len(result["search_dispatches"]), 1)

    def test_cse_only_transport_error_does_not_retry(self):
        result, count = self._search(httpx.ReadTimeout("CSE test timeout"))

        self.assertEqual(count, 1)
        self.assertEqual(result["results"], [])
        self.assertEqual(len(result["search_dispatches"]), 1)

    def test_cse_only_rejects_absent_local_cse_without_contacting_openserp(self):
        for settings in (
            {"MCP_SEARCH_ENGINES": "naver,bing"},
            {"MCP_OPENSERP_GOOGLE_URL": "http://openserp.test:7000"},
        ):
            with self.subTest(settings=settings):
                with self.assertRaises(server.HTTPException) as failure:
                    self._search(None, extra_env=settings)
                self.assertEqual(failure.exception.status_code, 503)


if __name__ == "__main__":
    unittest.main()
