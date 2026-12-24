import unittest
from unittest.mock import patch

import httpx

from llm_batch.search.client import MCPClient
from tools import warp_shards


class SearchBudgetContractTest(unittest.TestCase):
    def test_mcp_client_does_not_retry_same_endpoint_by_default(self):
        with patch.dict("os.environ", {}, clear=True):
            client = MCPClient()

        self.assertEqual(client.search_max_retries, 0)
        self.assertTrue(client.search_retry_on_degraded_empty)

    def test_warp_shard_compose_defaults_keep_search_budget_bounded(self):
        block = warp_shards._render_service_block(1, 3333, 28081)

        self.assertIn("MCP_SEARCH_MAX_RETRIES=${MCP_SEARCH_MAX_RETRIES:-1}", block)
        self.assertIn("MCP_SEARCH_MAX_PAGES=${MCP_SEARCH_MAX_PAGES:-2}", block)
        self.assertIn("MCP_SEARCH_CSE_PRIORITY_RESERVE=${MCP_SEARCH_CSE_PRIORITY_RESERVE:-0}", block)
        self.assertIn("MCP_SEARCH_CSE_MIN_INTERVAL_SEC=${MCP_SEARCH_CSE_MIN_INTERVAL_SEC:-0}", block)
        self.assertIn("MCP_SEARCH_ENGINES=${MCP_SEARCH_ENGINES:-google,bing,webcrawler,naver}", block)
        self.assertIn(
            "MCP_SEARCH_FALLBACK_ENGINES=${MCP_SEARCH_FALLBACK_ENGINES:-webcrawler,google,bing,naver}",
            block,
        )

    def _character_age_search(self, primary, alternate, *, purpose="character_age_probe", failover="1"):
        endpoints = [f"http://127.0.0.1:{port}" for port in (3333, 3334, 3335)]
        query = '"세진" "27세" 웹소설'

        def response(url, *, json, timeout):
            self.assertEqual(json, {"query": query, "num_results": 10, "purpose": purpose})
            payload = primary if url == endpoints[0] + "/mcp/search" else alternate
            request = httpx.Request("POST", url)
            if payload is None:
                raise httpx.ConnectError("alternate failed", request=request)
            return httpx.Response(200, json=payload, request=request)

        env = {
            "MCP_ENDPOINTS": ",".join(endpoints),
            "MCP_CLIENT_ENDPOINT_FAILOVER": failover,
            "MCP_CLIENT_SEARCH_MAX_RETRIES": "2",
        }
        with patch.dict("os.environ", env, clear=True), patch("llm_batch.search.client.httpx.post", side_effect=response) as post:
            client = MCPClient(endpoint=endpoints[0])
            result = client.search(query, purpose=purpose)
            self.assertEqual(client.endpoint, endpoints[0])
        self.assertEqual(post.call_args_list[0].args[0], endpoints[0] + "/mcp/search")
        if post.call_count == 2:
            self.assertEqual(post.call_args_list[1].args[0], endpoints[1] + "/mcp/search")
        return result, post.call_count

    def test_character_age_cross_shard_retry_on_optional_engine_gap(self):
        for optional_gap in (
            {"optional_unresponsive_engines": [["google cse", "너무 많은 요청"]]},
            {"search_dispatches": [{"optional_skipped": [{"engine": "google cse", "reason": "cooldown"}]}]},
        ):
            with self.subTest(optional_gap=optional_gap):
                primary = {"search_request_id": "primary", "results": [{"title": "이세진(TeSTAR)"}], **optional_gap}
                alternate = {"search_request_id": "alternate", "results": [{"title": "마법소녀ㄴ은 은퇴하고 싶다"}]}
                result, requests = self._character_age_search(primary, alternate)
                self.assertEqual(requests, 2)
                self.assertEqual(result["results"], alternate["results"])
                self.assertEqual(result["search_request_id"], "alternate")
                self.assertTrue(result["fallback_recovered"])
                self.assertEqual(result["retry_count"], 1)
                receipt = result["character_age_shard_retry"]
                self.assertEqual((receipt["primary_request_id"], receipt["alternate_request_id"]), ("primary", "alternate"))

    def test_character_age_keeps_primary_results_after_single_failed_alternate(self):
        partial = {"optional_unresponsive_engines": [["google cse", "너무 많은 요청"]], "results": [{"title": "old"}]}
        for alternate in (None, {"results": []}, partial):
            with self.subTest(alternate=alternate):
                result, requests = self._character_age_search(partial, alternate)
                self.assertEqual(requests, 2)
                self.assertEqual(result["results"], partial["results"])
                self.assertFalse(result["character_age_shard_retry"]["recovered"])
                self.assertNotIn("fallback_recovered", result)

    def test_character_age_retry_is_scoped_to_optional_failure_and_enabled_shard_pool(self):
        clean = {"search_request_id": "primary", "results": [{"title": "original"}]}
        partial = {**clean, "optional_unresponsive_engines": [["google cse", "너무 많은 요청"]]}
        for primary, purpose, failover in (
            (clean, "character_age_probe", "1"),
            ({**clean, "search_dispatches": [{"optional_skipped": [
                {"engine": "google cse", "reason": "priority_reserve"},
            ]}]}, "character_age_probe", "1"),
            ({**clean, "search_dispatches": [{"optional_skipped": [
                {"engine": "google cse", "reason": "min_interval"},
            ]}]}, "character_age_probe", "1"),
            ({**partial, "same_shard_character_age_recovered": True}, "character_age_probe", "1"),
            (partial, "official_title_verify", "1"),
            (partial, "character_age_probe", "0"),
        ):
            with self.subTest(purpose=purpose, failover=failover, primary=primary):
                result, requests = self._character_age_search(primary, None, purpose=purpose, failover=failover)
                self.assertEqual(requests, 1)
                self.assertEqual(result, primary)


if __name__ == "__main__":
    unittest.main()
