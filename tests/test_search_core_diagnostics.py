"""검색 코어가 실패·차단·0건으로 판정할 때 근거를 남기는지 확인한다.

2026-11-26 WARP shard 15에서 받은 정상 Google 결과 화면이 모두 차단으로 판정됐다. 원인은 HTML 전체에서
"/sorry/", "captcha" 같은 글자를 찾는 판정이었고, 판정 근거를 남기지 않아 그동안 확인할 수 없었다.

파이프라인 쪽에서 같은 원인을 잃지 않는지도 확인한다. 500건 실행의 저하 경고 90줄과 글별 저하 기록
115건에는 어느 엔진이 왜 실패했는지가 남아 있지 않았다.
"""
from __future__ import annotations

import gzip
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from llm_batch.agentic_pipeline import AgenticPipeline  # noqa: E402
from llm_batch.browser_search import server as browser  # noqa: E402
from llm_batch.experts.orchestrator import ConversationContext  # noqa: E402
from llm_batch.mcp_bridge import server as bridge  # noqa: E402
from llm_batch.search import client as search_client  # noqa: E402
from llm_batch.search import failure_cause  # noqa: E402

# 실제 정상 결과 화면의 특징을 줄인 예시다. 인라인 스크립트에 "/sorry/index"와 "hasCaptchaSupport"가 있고,
# noscript에 JavaScript 요구 안내가 있으며, 결과 링크는 실제 주소 대신 /goto?url= 형식이다.
NORMAL_GOOGLE_PAGE = (
    "<html><head><title>죽었다 깨어도 수선 - Google 검색</title>"
    "<script>(function(){if(a.searchParams.has(\"google_abuse\")||w(a.pathname))return!0;"
    "if(a.pathname.indexOf(\"/sorry/index\")>-1){}})();var isRpeEnabled=true;var hasCaptchaSupport=true;</script>"
    "</head><body>"
    "<noscript><meta content=\"0;url=/httpservice/retry/enablejs?sei=x\" http-equiv=\"refresh\">"
    "<div>몇 초 안에 이동하지 않는 경우 <a href=\"/httpservice/retry/enablejs?sei=x\">여기</a>를 클릭하세요.</div>"
    "</noscript><div id=\"rso\">"
    "<div><a jsname=\"UWckNb\" href=\"/goto?url=CAESnQEB&amp;gsessionid=abc\"><h3>죽었다 깨어도 수선</h3></a>"
    "<cite>https://namu.wiki › 죽었다 깨어도 수선</cite></div>"
    "<div><a jsname=\"UWckNb\" href=\"/goto?url=CAESXAHE&amp;gsessionid=abc\">"
    "<h3>웹소설로 꿈꾸는 세상! - 죽었다 깨어도 수선</h3></a><cite>https://novelpia.com › novel</cite></div>"
    "</div></body></html>"
)

SORRY_PAGE = (
    "<html><head><title>https://www.google.com/search?q=x</title></head><body>"
    "<div>Our systems have detected unusual traffic from your computer network.</div>"
    "<form id=\"captcha-form\" action=\"index\" method=\"post\">"
    "<div id=\"recaptcha\" class=\"g-recaptcha\" data-sitekey=\"k\"></div></form>"
    "</body></html>"
)

JS_REQUIRED_PAGE = (
    "<html><head><title>Google 검색</title></head><body>"
    "<noscript><meta content=\"0;url=/httpservice/retry/enablejs?sei=x\" http-equiv=\"refresh\"></noscript>"
    "<div>몇 초 안에 이동하지 않는 경우 여기를 클릭하세요.</div></body></html>"
)

BRIDGE_ENV = {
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
    "MCP_OPENSERP_GOOGLE_URL": "",
    "MCP_DIRECT_SEARCH_FALLBACK": "0",
    "MCP_DIRECT_SEARCH_EXACT_TITLE_ONLY": "0",
    "MCP_DISCOVER_PUBLIC_INSTANCES": "0",
}


def _httpx_response(url, *, status=200, payload=None, text="", method="GET"):
    request = httpx.Request(method, url)
    if payload is not None:
        return httpx.Response(status, json=payload, request=request)
    return httpx.Response(status, text=text, request=request)


def _log_records(stderr, prefix):
    records = []
    for line in stderr.getvalue().splitlines():
        if line.startswith(prefix):
            records.append(json.loads(line[len(prefix):]))
    return records


class GooglePageDiagnosisTest(unittest.TestCase):
    def test_normal_results_with_sorry_strings_in_script_are_not_blocked(self):
        url = "https://www.google.com/search?q=x&hl=ko&udm=14"
        diagnosis = browser._diagnose_google_page(url, NORMAL_GOOGLE_PAGE, 200)
        self.assertEqual(diagnosis["verdict"], "ok")
        self.assertEqual(diagnosis["signals"], [])
        self.assertEqual(diagnosis["result_links"], 2)
        self.assertEqual(diagnosis["redirect_links"], 2)
        self.assertEqual(diagnosis["title"], "죽었다 깨어도 수선 - Google 검색")
        self.assertFalse(browser._is_blocked_html(url, NORMAL_GOOGLE_PAGE))

    def test_sorry_page_is_blocked_with_each_signal(self):
        url = "https://www.google.com/sorry/index?continue=https://www.google.com/search%3Fq%3Dx"
        diagnosis = browser._diagnose_google_page(url, SORRY_PAGE, 429)
        self.assertEqual(diagnosis["verdict"], "blocked")
        self.assertEqual(
            set(diagnosis["signals"]),
            {"sorry_url", "http_429", "captcha_form", "recaptcha_widget", "unusual_traffic_text"},
        )

    def test_block_text_counts_only_without_result_links(self):
        snippet = "<p>unusual traffic from your computer network 관련 기사</p>"
        with_results = NORMAL_GOOGLE_PAGE.replace("</div></body>", snippet + "</div></body>")
        self.assertEqual(browser._diagnose_google_page("https://www.google.com/search?q=x", with_results)["verdict"], "ok")
        text_only = "<html><body><p>Our systems have detected unusual traffic from your computer network.</p></body></html>"
        diagnosis = browser._diagnose_google_page("https://www.google.com/search?q=x", text_only)
        self.assertEqual(diagnosis["verdict"], "blocked")
        self.assertEqual(diagnosis["signals"], ["unusual_traffic_text"])

    def test_consent_and_js_required_pages_have_their_own_verdicts(self):
        consent = browser._diagnose_google_page("https://consent.google.com/ml?continue=x", "<p>Before you continue</p>")
        self.assertEqual(consent["verdict"], "consent")
        self.assertTrue(browser._is_blocked_html("https://consent.google.com/", "Before you continue"))
        js_page = browser._diagnose_google_page("https://www.google.com/search?q=x", JS_REQUIRED_PAGE, 200)
        self.assertEqual(js_page["verdict"], "js_required")
        self.assertFalse(browser._is_blocked_html("https://www.google.com/search?q=x", JS_REQUIRED_PAGE))

    def test_naver_block_text_needs_missing_results(self):
        with_results = (
            "<html><body><script>var msg='자동입력 방지';</script>"
            "<div class=\"fds-web-normal-doc-root\"><a href=\"https://novelpia.com/novel/1\">작품</a></div>"
            "</body></html>"
        )
        url = "https://search.naver.com/search.naver?query=x"
        self.assertEqual(browser._diagnose_naver_page(url, with_results)["verdict"], "ok")
        blocked = "<html><body><p>보안 확인을 위해 자동입력 방지 문자를 입력해 주세요.</p></body></html>"
        diagnosis = browser._diagnose_naver_page(url, blocked)
        self.assertEqual(diagnosis["verdict"], "blocked")
        self.assertIn("block_text", diagnosis["signals"])
        self.assertEqual(browser._diagnose_naver_page("https://nid.naver.com/login/ext/help", "")["signals"], ["login_redirect"])


class DiagnosticEvidenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(
            os.environ,
            {"BROWSER_SEARCH_EVIDENCE_DIR": self.tmp.name, "BROWSER_SEARCH_EVIDENCE_MAX_ITEMS": "10"},
        )
        env.start()
        self.addCleanup(env.stop)

    def test_record_writes_json_html_and_one_log_line(self):
        diagnosis = browser._diagnose_google_page("https://www.google.com/search?q=x", NORMAL_GOOGLE_PAGE, 200)
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            summary = browser._record_diagnostic(
                "cloak", "죽었다 깨어도 수선", "parse_zero", stage="parse", diagnosis=diagnosis,
                html=NORMAL_GOOGLE_PAGE, parsed_results=0,
            )
        stem = os.path.join(self.tmp.name, summary["evidence_id"])
        with open(stem + ".json", encoding="utf-8") as handle:
            record = json.load(handle)
        self.assertEqual(record["outcome"], "parse_zero")
        self.assertEqual(record["result_links"], 2)
        self.assertEqual(record["files"], [summary["evidence_id"] + ".html.gz"])
        with gzip.open(stem + ".html.gz", "rt", encoding="utf-8") as handle:
            self.assertIn("/goto?url=", handle.read())
        lines = _log_records(stderr, "[browser-search] diagnostic ")
        self.assertEqual([line["evidence_id"] for line in lines], [summary["evidence_id"]])

    def test_provider_failure_keeps_stage_and_traceback(self):
        try:
            raise TimeoutError("Page.goto: Timeout 25000ms exceeded")
        except TimeoutError as exc:
            with redirect_stderr(io.StringIO()):
                failure = browser._provider_failure("cloak", "q", "goto", exc)
        self.assertTrue(failure["error"].startswith("goto:TimeoutError"))
        diagnostic = failure["diagnostic"]
        self.assertEqual((diagnostic["outcome"], diagnostic["stage"]), ("error", "goto"))
        with open(os.path.join(self.tmp.name, diagnostic["evidence_id"] + ".json"), encoding="utf-8") as handle:
            detail = json.load(handle)
        self.assertIn("TimeoutError", detail["traceback_tail"])

    def test_evidence_count_is_capped(self):
        with redirect_stderr(io.StringIO()):
            for index in range(13):
                browser._record_diagnostic("naver", f"q{index}", "no_result_links", html="<html></html>")
        names = [name for name in os.listdir(self.tmp.name) if name.endswith(".json")]
        self.assertEqual(len(names), 10)

    def test_evidence_files_can_be_turned_off(self):
        with patch.dict(os.environ, {"BROWSER_SEARCH_EVIDENCE_DIR": "off"}), redirect_stderr(io.StringIO()):
            browser._record_diagnostic("naver", "q", "error", html="<html></html>")
        self.assertEqual(os.listdir(self.tmp.name), [])

    def test_html_evidence_is_cut_at_character_boundary(self):
        # 한글은 UTF-8로 3바이트다. 상한 10바이트에서는 세 글자(9바이트)까지만 남아야 UTF-8로 다시 읽을 수 있다.
        limit = {"BROWSER_SEARCH_EVIDENCE_HTML_MAX_BYTES": "10"}
        with patch.dict(os.environ, limit), redirect_stderr(io.StringIO()):
            summary = browser._record_diagnostic("naver", "q", "no_result_links", html="가나다라마")
        path = os.path.join(self.tmp.name, summary["evidence_id"] + ".html.gz")
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "가나다")


class BrowserSearchAggregationTest(unittest.TestCase):
    def setUp(self):
        browser._CACHE.clear()
        self.addCleanup(browser._CACHE.clear)

    @staticmethod
    def _cloak_parse_zero(query, n, purpose="", *, deadline=None):
        return {
            "results": [], "blocked": False, "raw_total": 0, "provider": "cloak", "error": "parse_zero:10_links",
            "diagnostic": {"provider": "cloak", "outcome": "parse_zero", "evidence_id": "e1"},
        }

    def _patched(self, naver):
        return (
            patch.object(browser, "PROVIDER_ORDER", ("cloak", "naver")),
            patch.object(browser, "_all_providers_blocked", return_value=False),
            patch.object(browser, "_perform_search_cloak", side_effect=self._cloak_parse_zero),
            patch.object(browser, "_perform_search_naver", side_effect=naver),
        )

    def test_failures_are_reported_and_not_cached(self):
        calls = []

        def naver(query, n, purpose="", *, deadline=None):
            calls.append(query)
            return {
                "results": [], "blocked": False, "raw_total": 0, "provider": "naver",
                "diagnostic": {"provider": "naver", "outcome": "no_result_links", "evidence_id": "e2"},
            }

        order, blocked, cloak, naver_patch = self._patched(naver)
        with order, blocked, cloak, naver_patch:
            first = browser.search(browser.BrowserSearchRequest(query="죽었다 깨어도 수선"))
            second = browser.search(browser.BrowserSearchRequest(query="죽었다 깨어도 수선"))
        self.assertEqual(len(calls), 2)
        self.assertFalse(second["cached"])
        self.assertEqual(first["error"], "cloak:parse_zero:10_links; naver:empty")
        self.assertEqual([item["evidence_id"] for item in first["diagnostics"]], ["e1", "e2"])

    def test_success_keeps_earlier_provider_diagnostics(self):
        def naver(query, n, purpose="", *, deadline=None):
            return {
                "results": [{"title": "죽었다 깨어도 수선", "url": "https://novelpia.com/novel/233173", "content": ""}],
                "blocked": False, "raw_total": 1, "provider": "naver",
            }

        order, blocked, cloak, naver_patch = self._patched(naver)
        with order, blocked, cloak, naver_patch:
            result = browser._perform_search("죽었다 깨어도 수선", 5)
        self.assertEqual(len(result["results"]), 1)
        self.assertEqual(result["errors"], ["cloak:parse_zero:10_links"])
        self.assertEqual(result["diagnostics"][0]["evidence_id"], "e1")
        self.assertNotIn("error", result)


class BridgeSearchDiagnosticTest(unittest.TestCase):
    def setUp(self):
        for name, value in (
            ("_OPTIONAL_ENGINE_STATE", {}),
            ("_ENDPOINT_BACKOFF_UNTIL", {}),
            ("HEADLESS_SEARCH_ENABLED", True),
            ("_HEADLESS_BACKOFF_UNTIL", 0.0),
        ):
            mocked = patch.object(bridge, name, value)
            mocked.start()
            self.addCleanup(mocked.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log_path = os.path.join(self.tmp.name, "logs", "search_diagnostic.jsonl")
        env = patch.dict(os.environ, {**BRIDGE_ENV, "MCP_SEARCH_DIAGNOSTIC_LOG": self.log_path})
        env.start()
        self.addCleanup(env.stop)
        sleep = patch.object(bridge.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def _search(self, query, purpose="", *, get, post=None):
        stderr = io.StringIO()
        with patch.object(bridge.httpx, "get", return_value=get), redirect_stderr(stderr):
            if post is None:
                out = bridge.mcp_search(bridge.SearchRequest(query=query, num_results=10, purpose=purpose))
            else:
                with patch.object(bridge, "_post_headless_search", return_value=post) as browser_post:
                    out = bridge.mcp_search(bridge.SearchRequest(query=query, num_results=10, purpose=purpose))
                browser_post.assert_awaited_once()
        return out, _log_records(stderr, "[mcp-bridge] search_diagnostic ")

    def test_browser_failure_details_reach_response_and_log(self):
        searx = _httpx_response(
            "http://searxng.test:8080/search", payload={"results": [], "unresponsive_engines": [["naver", "timeout"]]},
        )
        evidence_id = "20261126T103720Z_cloak_parse_zero_ab12cd34"
        browser_payload = {
            "results": [], "blocked": False, "raw_total": 0,
            "errors": ["cloak:parse_zero:10_links", "naver:empty"],
            "diagnostics": [{"provider": "cloak", "outcome": "parse_zero", "evidence_id": evidence_id}],
        }
        post = _httpx_response("http://browser-search:8765/search", payload=browser_payload, method="POST")
        out, records = self._search("죽었다 깨어도 수선 노벨피아", "platform_title_search", get=searx, post=post)
        self.assertTrue(out["headless_used"])
        self.assertEqual(out["headless_error"], "cloak:parse_zero:10_links; naver:empty")
        self.assertEqual(out["headless_diagnostics"][0]["evidence_id"], evidence_id)
        self.assertRegex(out["search_request_id"], r"^[0-9a-f]{12}$")
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["search_request_id"], out["search_request_id"])
        self.assertEqual(record["reasons"], ["degraded", "empty", "headless_failure"])
        self.assertEqual(record["unresponsive_engines"], [["naver", "timeout"]])
        self.assertEqual(record["headless"]["diagnostics"][0]["evidence_id"], evidence_id)
        with open(self.log_path, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
        self.assertEqual([json.loads(line)["search_request_id"] for line in lines], [out["search_request_id"]])

    def test_searxng_http_error_body_is_kept(self):
        limited = _httpx_response(
            "http://searxng.test:8080/search", status=429, text="<html><body>Too Many Requests from limiter</body></html>",
        )
        with patch.object(bridge, "HEADLESS_SEARCH_ENABLED", False):
            out, records = self._search("dedupe page test", get=limited)
        dispatch = out["search_dispatches"][0]
        self.assertEqual((dispatch["status"], dispatch["http_status"]), ("http_error", 429))
        self.assertIn("Too Many Requests from limiter", dispatch["response_head"])
        self.assertIn("dispatch_error", records[-1]["reasons"])
        self.assertIn("Too Many Requests", records[-1]["dispatches"][0]["response_head"])

    def test_hard_failure_is_logged_before_502(self):
        failing = _httpx_response("http://searxng.test:8080/search", status=503, text="upstream overloaded")
        stderr = io.StringIO()
        with (
            patch.dict(os.environ, {"MCP_SEARCH_SOFT_FAIL": "0"}),
            patch.object(bridge, "HEADLESS_SEARCH_ENABLED", False),
            patch.object(bridge.httpx, "get", return_value=failing),
            redirect_stderr(stderr),
        ):
            with self.assertRaises(bridge.HTTPException) as raised:
                bridge.mcp_search(bridge.SearchRequest(query="dedupe page test", num_results=5))
        self.assertEqual(raised.exception.status_code, 502)
        record = _log_records(stderr, "[mcp-bridge] search_diagnostic ")[-1]
        self.assertEqual(raised.exception.headers["X-Search-Request-Id"], record["search_request_id"])
        self.assertIn("dispatch_error", record["reasons"])
        self.assertIn("upstream overloaded", record["dispatches"][0]["response_head"])

    def test_successful_search_writes_no_diagnostic(self):
        ok = _httpx_response(
            "http://searxng.test:8080/search",
            payload={
                "results": [{
                    "title": "죽었다 깨어도 수선 - 노벨피아", "url": "https://novelpia.com/novel/233173",
                    "content": "죽깨수 웹소설", "engine": "naver", "engines": ["naver"],
                }],
                "unresponsive_engines": [],
            },
        )
        with patch.object(bridge, "HEADLESS_SEARCH_ENABLED", False):
            out, records = self._search("죽깨수", "title_anchor_exact_probe", get=ok)
        self.assertEqual(len(out["results"]), 1)
        self.assertEqual(records, [])
        self.assertFalse(os.path.exists(self.log_path))


BRIDGE_URL = "http://127.0.0.1:3354/mcp/search"
EVIDENCE_ID = "20261126T103720Z_cloak_parse_zero_ab12cd34"
DEGRADED_BRIDGE_RESPONSE = {
    "search_request_id": "3f2a9c1b0d4e",
    "results": [],
    "total": 0,
    "raw_total": 0,
    "lang_filtered": 0,
    "degraded": True,
    "unresponsive_engines": [["naver", "timeout"]],
    "engine_errors": [],
    "headless_used": True,
    "headless_error": "cloak:parse_zero:5_links; naver:launch:TargetClosedError",
    "headless_diagnostics": [
        {"provider": "cloak", "outcome": "parse_zero", "stage": "parse", "evidence_id": EVIDENCE_ID, "result_links": 5},
    ],
}


class _FakeMCP:
    def __init__(self, payload=None, error=None):
        self.payload = payload
        self.error = error

    def search(self, query, purpose=""):
        if self.error is not None:
            raise self.error
        return dict(self.payload)


def _pipeline_with(mcp):
    pipeline = AgenticPipeline.__new__(AgenticPipeline)
    pipeline.mcp = mcp
    pipeline._search_cache = {}
    pipeline._search_cache_lock = threading.Lock()
    pipeline._search_cache_hits = 0
    pipeline._search_cache_misses = 0
    pipeline._search_degraded_zero_suppression = {}
    pipeline._search_degraded_zero_suppression_hits = 0
    pipeline._consecutive_degraded = 0
    pipeline._last_search_meta = {}
    return pipeline


def _bridge_502(request_id="9b8c7d6e5f40"):
    return httpx.Response(
        502, json={"detail": "SearXNG 503: upstream overloaded"},
        headers={"X-Search-Request-Id": request_id}, request=httpx.Request("POST", BRIDGE_URL),
    )


class FailureCauseSummaryTest(unittest.TestCase):
    def test_only_new_failures_are_described(self):
        degraded = {"degraded": True, "search_request_id": "abc", "engine_errors": ["google: timeout"]}
        describe = failure_cause.describe_failed_search
        self.assertEqual(describe("q", "p", degraded), "'q' [p] id=abc engines=google: timeout")
        self.assertEqual(describe("q", "p", {**degraded, "from_cache": True}), "")
        self.assertEqual(describe("q", "p", {**degraded, "suppressed_degraded_zero": True}), "")
        self.assertEqual(describe("q", "p", {"error_status": "NONE"}), "")
        self.assertEqual(describe("q", "", {"degraded": True}), "'q' [-] id=- flags=degraded")

    def test_filter_reasons_explain_an_empty_result(self):
        meta = {"lang_filter_reasons": {"self_ref": 1, "non_korean": 10, "spam": 2, "other": 1}}
        self.assertEqual(failure_cause.summarize_search_failure(meta), "filtered=non_korean:10,spam:2,self_ref:1")


class PipelineSearchFailureCauseTest(unittest.TestCase):
    def _search(self, mcp, query="죽었다 깨어도 수선 노벨피아", purpose="platform_title_search"):
        pipeline = _pipeline_with(mcp)
        stderr = io.StringIO()
        env = {"PIPELINE_SEARCH_DEGRADED_ZERO_SUPPRESS_TTL_SECONDS": "0"}
        with patch.dict(os.environ, env), redirect_stderr(stderr):
            results, meta = pipeline._search_with_meta(query, purpose)
        return pipeline, results, meta, stderr.getvalue().splitlines()

    def test_degraded_search_log_names_request_id_and_cause(self):
        _pipeline, results, meta, lines = self._search(_FakeMCP(DEGRADED_BRIDGE_RESPONSE))
        self.assertEqual(results, [])
        self.assertEqual(meta["search_request_id"], "3f2a9c1b0d4e")
        self.assertEqual(meta["headless_diagnostics"][0]["evidence_id"], EVIDENCE_ID)
        warning = next(line for line in lines if "검색 품질 저하 감지" in line)
        self.assertIn("id=3f2a9c1b0d4e", warning)
        self.assertIn("unresponsive=naver: timeout", warning)
        self.assertIn("evidence=" + EVIDENCE_ID, warning)

    def test_bridge_http_error_keeps_status_body_and_request_id(self):
        error = httpx.HTTPStatusError(
            "Server error '502 Bad Gateway'", request=httpx.Request("POST", BRIDGE_URL), response=_bridge_502(),
        )
        _pipeline, _results, meta, lines = self._search(_FakeMCP(error=error))
        self.assertEqual(meta["error_type"], "HTTPStatusError")
        self.assertEqual(meta["error_detail"]["http_status"], 502)
        self.assertEqual(meta["search_request_id"], "9b8c7d6e5f40")
        line = next(line for line in lines if "검색 오류" in line)
        self.assertIn("(http 502)", line)
        self.assertIn("upstream overloaded", line)
        self.assertIn("id=9b8c7d6e5f40", line)
        self.assertIn("endpoint=" + BRIDGE_URL, line)

    def test_timeout_without_message_still_names_its_type(self):
        error = httpx.ReadTimeout("", request=httpx.Request("POST", BRIDGE_URL))
        _pipeline, _results, meta, lines = self._search(_FakeMCP(error=error))
        self.assertEqual(meta["error"], "")
        line = next(line for line in lines if "검색 오류" in line)
        self.assertIn("error=ReadTimeout", line)

    def test_failure_causes_reach_search_health_and_are_capped(self):
        pipeline, _results, meta, _lines = self._search(_FakeMCP(DEGRADED_BRIDGE_RESPONSE))
        ctx = ConversationContext(post_id=11718077, post_data={}, comments=[])
        for index in range(7):
            ctx.record_search_outcome(
                0, degraded=True, purpose="platform_title_search", producer_query=f"q{index}", producer_meta=meta,
            )
        health = pipeline._build_search_health_public_fields(ctx)
        self.assertEqual(health["status"], "SEARCH_DEGRADED")
        causes = health["failure_causes"]
        self.assertEqual(len(causes), failure_cause.FAILURE_CAUSE_LIMIT_PER_POST)
        self.assertTrue(causes[0].startswith("'q0' [platform_title_search] id=3f2a9c1b0d4e "))
        self.assertIn("unresponsive=naver: timeout", causes[0])

    def test_clean_post_has_no_failure_causes(self):
        pipeline = _pipeline_with(_FakeMCP({}))
        ctx = ConversationContext(post_id=1, post_data={}, comments=[])
        ctx.record_search_outcome(2, purpose="p", producer_query="q", producer_meta={"error_status": "NONE"})
        self.assertNotIn("failure_causes", pipeline._build_search_health_public_fields(ctx))


class ClientAdmissionRecordTest(unittest.TestCase):
    def _admissions(self, *, response=None, error=None):
        env = {"MCP_CLIENT_ENDPOINT_FAILOVER": "0", "MCP_CLIENT_SEARCH_MAX_RETRIES": "0", "MCP_ENDPOINTS": ""}
        mocked = {"side_effect": error} if error is not None else {"return_value": response}
        stderr = io.StringIO()
        with patch.dict(os.environ, env), patch.object(search_client.httpx, "post", **mocked), redirect_stderr(stderr):
            client = search_client.MCPClient(endpoint="http://127.0.0.1:3354")
            try:
                client.search("q", purpose="p")
            except httpx.HTTPError:
                pass
        return _log_records(stderr, "[mcp_search_admission] ")

    def test_http_error_keeps_status_body_and_request_id(self):
        (record,) = self._admissions(response=_bridge_502())
        self.assertEqual((record["http_status"], record["error_type"]), (502, "HTTPStatusError"))
        self.assertEqual(record["search_request_id"], "9b8c7d6e5f40")
        self.assertIn("upstream overloaded", record["response_head"])

    def test_connection_error_keeps_its_message(self):
        (record,) = self._admissions(error=httpx.ConnectError("All connection attempts failed"))
        self.assertEqual((record["error_type"], record["error"]), ("ConnectError", "All connection attempts failed"))

    def test_success_keeps_request_id_from_body(self):
        ok = httpx.Response(
            200, json={"results": [], "search_request_id": "a1b2c3d4e5f6"}, request=httpx.Request("POST", BRIDGE_URL),
        )
        (record,) = self._admissions(response=ok)
        self.assertEqual(record["search_request_id"], "a1b2c3d4e5f6")
        self.assertIsNone(record["error_type"])


if __name__ == "__main__":
    unittest.main()
