import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from llm_batch.mcp_bridge import server


class McpBridgeReadinessTest(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(server.app)
        self.addCleanup(self.client.close)

    def _readiness(
        self, browser_response, *, path="/readyz", searxng_status=503, direct_ready=False
    ):
        with (
            patch.object(server, "_get_searchxng_urls", return_value=["http://searxng.test"]),
            patch.object(server, "HEADLESS_SEARCH_ENABLED", browser_response is not None),
            patch.object(server, "HEADLESS_SEARCH_URL", "http://browser.test/search"),
            patch.object(server, "_direct_search_fallback_readyz_ok", return_value=direct_ready),
            patch.object(
                server.httpx,
                "get",
                side_effect=[httpx.Response(searxng_status), browser_response],
            ) as get,
        ):
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        urls = [call.args[0] for call in get.call_args_list]
        expected = ["http://searxng.test/healthz"]
        if browser_response is not None:
            expected.append("http://browser.test/healthz")
        self.assertEqual(urls, expected)
        return response.json()

    def test_blocked_browser_does_not_make_either_route_ready(self):
        blocked = httpx.Response(200, json={"status": "blocked", "blocked_until": 1})
        for route in ("/readyz", "/healthz/deep"):
            with self.subTest(route=route):
                payload = self._readiness(blocked, path=route)
                self.assertEqual(payload["status"], "degraded")
                self.assertFalse(payload["headless_search"])

    def test_healthy_browser_works_without_searxng(self):
        payload = self._readiness(httpx.Response(200, json={"status": "ok"}))
        self.assertEqual(payload["status"], "ok")
        self.assertFalse(payload["searxng"])
        self.assertTrue(payload["headless_search"])

    def test_healthy_searxng_works_with_blocked_browser(self):
        payload = self._readiness(httpx.Response(200, json={"status": "blocked"}), searxng_status=200)
        self.assertEqual(payload["status"], "ok")
        self.assertTrue(payload["searxng"])
        self.assertFalse(payload["headless_search"])

    def test_direct_search_works_with_blocked_browser(self):
        payload = self._readiness(httpx.Response(200, json={"status": "blocked"}), direct_ready=True)
        self.assertEqual(payload["status"], "ok")
        self.assertFalse(payload["headless_search"])
        self.assertTrue(payload["direct_search_fallback"])
        self.assertTrue(payload["direct_search_degraded_provider"])

    def test_unusable_browser_health_does_not_mark_ready(self):
        responses = {
            "non_200": httpx.Response(503, json={"status": "ok"}),
            "invalid_json": httpx.Response(200, text="up"),
            "not_object": httpx.Response(200, json=[{"status": "ok"}]),
            "missing_status": httpx.Response(200, json={}),
            "unknown_status": httpx.Response(200, json={"status": "starting"}),
            "connection_failure": httpx.ConnectError("offline"),
            "disabled": None,
        }
        for case, response in responses.items():
            with self.subTest(case=case):
                payload = self._readiness(response)
                self.assertEqual(payload["status"], "degraded")
                self.assertFalse(payload["headless_search"])
