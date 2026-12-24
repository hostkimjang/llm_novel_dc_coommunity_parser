"""Wave 50 offline regression fixtures."""
import asyncio
import base64
import gzip
import json
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from llm_batch.browser_search import server as side
from llm_batch.hybrid_m3 import metadata_gate as gate, pipeline
from llm_batch.mcp_bridge import server as bridge
from tests import test_wave49_strong_cue_and_novelpia_ep1 as old
from tools import audit_sidecar_v2 as validator

ROOT = Path(__file__).resolve().parents[1]
CAPTURES = ROOT / "out/m3_wave50_20261224/track1_badge_e_margin/_evidence/html"
W49 = ROOT / "out/m3_wave49_20261223/s4_official_shadow1200/docker_logs"
NOVEL = "https://novelpia.com/novel/"
MUN = "https://www.munpia.com/novel/detail/"
R1 = "novelpia_rendered_ep1_v2"
M1 = "munpia_ep1_loop_title_v1"
CANARY = dict(query="전지적 독자 시점", num_results=5, purpose="official_title_verify", run_id="w50-canary-1")
ITEM = dict(title="전지적 독자 시점", url=NOVEL + "111", content="공식 소설", engine="headless_naver_playwright")
DAY = "2022-07-03"


@pytest.fixture(scope="module")
def pages():
    captured = {}
    for path in CAPTURES.glob("batch*.out"):
        for line in path.read_text(encoding="utf8").splitlines():
            if line.startswith("@@"):
                item = json.loads(line[2:])
                assert item["final_url"] == item["url"]
                captured[item["url"]] = gzip.decompress(base64.b64decode(item["html"])).decode()
    return captured


def novel_html():
    return old.rendered("121059", [old.episode(i, 1000+i, name, day) for i, (name, day) in enumerate([
        ("000. 프롤로그", "22.07.03"), ("001. 재회", "22.07.03"), ("002. 재회 (2)", "22.07.04")])])


@pytest.mark.parametrize("title", ["000. 프롤로그", "001. 재회", "002. 재회 (2)"])
def test_long_episode_titles_fail_before_regex(title):
    url = NOVEL + "121059"
    raw = novel_html().replace(title, ("0화 " * 10667)[:32000])
    started = time.perf_counter()
    assert bridge._novelpia_first_episode_fields(raw, url, url) == {}
    assert time.perf_counter() - started < .1


@pytest.mark.parametrize("changes,expected", [
    ({}, DAY), (dict(one="1. 재회", two="2. 재회"), DAY),
    (dict(one="1 - 재회", two="2 - 재회"), DAY), (dict(one="1.", two="2."), DAY),
    (dict(zero="프롤로그", one="1. 재회(1)", two="1. 재회(2)"), DAY),
    (dict(zero="001. 시작 (1)", one="002. 시작 (2)", two="003. 시작 (3)", number="275975"), None),
    (dict(zero="1. 재회(1)", one="1. 재회(2)", two="1. 재회(3)"), None),
    *[(dict(zero=title, one="1. 재회", two="2. 재회"), None)
      for title in ("1. 시작", "1화 시작", "시작 (1)")],
    *[(dict(one=title), None) for title in (
        "1.5 재회", "1-1. 재회", "1년 후", "1부 재회", "1 - 2화 통합", "1~3. 재회",
        "1/3 재회", "10. 재회", "0. 재회", "2. 재회", "1. 2화", "1. 제2화", "1. 재회 (수정)",
        "1. 공지", "1. 리뷰 이벤트", "1. 재회 (하)", "1. 재회 2")],
    *[(dict(two=title), None) for title in ("3. 재회", "재회", "1. 재회")],
    (dict(one="001. 재회</b><b>비공개"), None), (dict(owner=True), None),
    (dict(other=True), None), (dict(redirect=True), None), (dict(backwards=True), None),
    (dict(future=True), None), (dict(missing=True), None),
    (dict(one='1. &lt;li data-episode-no="1"&gt;'), None),
])
def test_novelpia_mutations(pages, changes, expected):
    number = changes.get("number", "121059")
    url = NOVEL + number
    raw = pages.get(NOVEL + "121059", novel_html()).replace("121059", number)
    start = pos = raw.index('id="episode_table"')
    for key, title in zip(("zero", "one", "two"), ("000. 프롤로그", "001. 재회", "002. 재회 (2)")):
        i = raw.index(title, pos)
        new = changes.get(key, title)
        raw = raw[:i] + new + raw[i+len(title):]
        pos = i + len(new)
    if changes.get("owner"):
        raw = raw.replace("novel_page_121059", "novel_page_999")
    if changes.get("other"):
        url = NOVEL + "999"
    if changes.get("backwards"):
        raw = raw[:start] + raw[start:].replace("22.07.03", "22.07.09")
    if changes.get("future"):
        raw = raw[:start] + re.sub(r"22\.(\d\d\.\d\d)", r"30.\1", raw[start:])
    if changes.get("missing"):
        raw = raw[:start] + re.sub(r"EP\.1(?=\s*<)", "EP.2", raw[start:], count=1)
    result = bridge._novelpia_first_episode_fields(raw, url, NOVEL+"1" if changes.get("redirect") else url)
    assert result.get("first_episode_published_at") == expected
    assert result.get("first_episode_evidence") == (R1 if expected else None)


def mun_html(number="346981", title="서序 - 0회차", day="2023.01.18"):
    return (f'<p>작품등록일 2023.01.18</p><ul class="episode-list" data-novel-no="{number}">'
            f'<li data-episode-no="1">1. {title} {day} 조회 300 좋아요 20 글자수 9쪽 댓글 무료</li>'
            '<li data-episode-no="2">2. 다음 2023.01.20</li></ul>')


@pytest.mark.parametrize("title,day,expected", [
    ("서序 - 0회차", "2023.01.18", "2023-01-18"), ("서序 - 0회차", "2023.01.19", None),
    ("서序 - 0회차 (수정)", "2023.01.18", None), ("0회차 ~ 3회차", "2023.01.18", None),
    ("0회차 2화", "2023.01.18", None),
])
def test_munpia_mutations(pages, title, day, expected):
    url = MUN + "346981"
    raw = pages.get(url, mun_html())
    j = raw.index("서序 - 0회차")
    k = raw.index("2023.01.18", j)
    raw = raw[:j] + title + raw[j+len("서序 - 0회차"):k] + day + raw[k+10:]
    info = gate.page_publication_fields(url, html_text=raw)
    result = bridge._munpia_first_episode_fields(raw, url, url, info)
    assert result.get("first_episode_published_at") == expected
    assert result.get("first_episode_evidence") == (M1 if expected else None)


@pytest.mark.parametrize("number,day", [
    ("274451", "2024-04-30"), ("347085", "2025-04-07"), ("307276", "2024-10-01"),
    ("52791", "2021-10-03"), ("121059", DAY), ("156911", "2022-11-15"),
    ("96311", "2022-04-01"), ("283012", "2024-06-11"), ("219439", None), ("201091", None),
    ("346981", "2023-01-18"), ("351376", None),
])
def test_captured_products(pages, number, day):
    if not pages:
        pytest.skip("offline capture archive absent")
    mun = number in {"346981", "351376"}
    url = (MUN if mun else NOVEL) + number
    raw = pages[url]
    if mun:
        info = bridge._extract_novel_platform_info(raw, url)
        result = bridge._munpia_first_episode_fields(raw, url, url, info)
    else:
        if not day:
            assert re.search(r"프롤로그\s*웹만화", raw)
        result = bridge._novelpia_first_episode_fields(raw, url, url)
    assert result.get("first_episode_published_at") == day
    if day:
        assert result["first_episode_evidence"] == (M1 if mun else R1)
        assert result["first_episode_published_source"] == "owned_first_episode_row"


@pytest.mark.parametrize("number", ["405693", "395131"])
def test_existing_munpia_registration_precedes_episode(number):
    url = MUN + number
    raw = mun_html(number, "시작", "2023.01.19")
    info = gate.page_publication_fields(url, html_text=raw)
    assert info["first_episode_published_at"] == "2023-01-19"
    assert not bridge._munpia_first_episode_fields(raw, url, url, info)


def test_m1_requires_owned_adjacent_numbers_and_same_url():
    url = MUN + "346981"
    info = gate.page_publication_fields(url, html_text=mun_html())
    assert bridge._munpia_first_episode_fields(mun_html(), url, url, info)
    for raw in (mun_html("123"), mun_html().replace('episode-no="2"', 'episode-no="3"')):
        assert not bridge._munpia_first_episode_fields(raw, url, url, info)
    assert not bridge._munpia_first_episode_fields(mun_html(), url, MUN+"1", info)


@pytest.mark.parametrize("url,tag", [(NOVEL+"121059", R1), (MUN+"346981", M1)])
def test_provenance_reaches_live_receipt_and_replay(monkeypatch, pages, url, tag):
    raw = pages.get(url, mun_html() if tag == M1 else novel_html())
    response = old.fetch(monkeypatch, url, raw)
    assert response["structured_info"]["first_episode_evidence"] == tag
    cache = gate.OfficialMetaCache()
    instance = pipeline.HybridM3Pipeline(llm=None, mcp=SimpleNamespace(fetch=lambda _: response), meta_cache=cache)
    page = cache.get_or_fetch(url, instance.mcp, current_run=True)
    receipt = cache.live_receipt(url, page)
    identity = old.live("예언의아이 리뷰", url=url, instance=instance, page=page, receipt=receipt)
    assert identity["search_health"]["retrieval_diagnostics"]["first_episode_evidence"] == tag
    lines = identity["reason_lines"]
    assert "first_episode_evidence=" + tag in lines
    assert json.loads(next(x.split("=", 1)[1] for x in lines if x.startswith("u1_verified_receipt=")))["first_episode_evidence"] == tag


@pytest.mark.parametrize("value,unread", [
    *((s, True) for s in ("거름", "거름ㅋㅋ", "거름요", "거름이다", "그냥거름")),
    *((s, False) for s in ("거름망", "#거름망", "거름더미", "밑거름이 됐다")),
])
def test_unread(value, unread):
    assert bool(pipeline._UNREAD_MENTION.search(value)) is unread


@pytest.mark.parametrize("enabled", [False, True, None, "error"])
def test_route_order_and_resource_types(monkeypatch, enabled):
    pw = MagicMock()
    launch = pw.sync_playwright.return_value.__enter__.return_value.chromium.launch
    context = launch.return_value.new_context.return_value
    page = context.new_page.return_value
    page.content.return_value = "<html>ok</html>"
    page.url = "https://search.naver.com/"
    page.goto.return_value.status = 200
    monkeypatch.setitem(sys.modules, "playwright.sync_api", pw)
    monkeypatch.setattr(side, "_provider_blocked", lambda _: False)
    monkeypatch.setattr(side, "_parse_naver_results", lambda *_: [ITEM])
    snapshot = Mock(return_value={"enabled": enabled}, side_effect=RuntimeError if enabled == "error" else None)
    monkeypatch.setattr(side.solver_bridge, "health_snapshot", snapshot)
    assert side._perform_search_naver("work", 5, deadline=time.monotonic()+5)["results"] == [ITEM]
    assert 0 < launch.call_args.kwargs["timeout"] <= 5000
    if enabled is not False:
        context.route.assert_not_called()
        return
    assert [call[0] for call in context.method_calls[:2]] == ["route", "new_page"]
    pattern, callback = context.route.call_args.args
    assert pattern == "**/*"
    for kind in ("stylesheet", "image", "font", "media", "document", "script", "xhr", "fetch"):
        route = Mock()
        route.request.resource_type = kind
        callback(route)
        if kind in {"stylesheet", "image", "font", "media"}:
            route.abort.assert_called_once_with("blockedbyclient")
            route.continue_.assert_not_called()
        else:
            route.continue_.assert_called_once_with()
            route.abort.assert_not_called()


def test_other_providers_do_not_install_filter():
    import inspect
    for provider in (side._perform_search_cloak, side._perform_search_playwright, side._perform_search_ucd):
        assert ".route(" not in inspect.getsource(provider)


def test_local_delayed_static_and_diagnostics(tmp_path, monkeypatch):
    pw = pytest.importorskip("playwright.sync_api")
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            data = ('<meta charset="utf-8"><link rel="stylesheet" href="/slow.css">'
                    '<img src="/slow.png"><script>window.ok=true</script>'
                    '<div class="web_wrap"><a href="https://novelpia.com/novel/111">전지적 독자 시점</a></div>')
            if self.path != "/":
                time.sleep(.2)
                data = ""
            self.send_response(200)
            self.send_header("Content-Type", "text/html" if self.path == "/" else "text/css")
            self.end_headers()
            self.wfile.write(data.encode())

    monkeypatch.setenv("BROWSER_SEARCH_EVIDENCE_DIR", str(tmp_path))
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            with pw.sync_playwright() as engine:
                browser = engine.chromium.launch(headless=True, args=["--disable-background-networking"])
                try:
                    results = []
                    for blocked in (False, True):
                        hits.clear()
                        context = browser.new_context()
                        if blocked:
                            context.route("**/*", side._filter_naver_static)
                        page = context.new_page()
                        page.goto(f"http://127.0.0.1:{server.server_port}/", timeout=5000)
                        assert page.evaluate("window.ok")
                        assert all((url in hits) != blocked for url in ("/slow.css", "/slow.png"))
                        results.append(side._parse_naver_results(page, 5))
                        if blocked:
                            diag = side._record_diagnostic("naver", "synthetic", "empty", page=page,
                                                           stage="parse", html=page.content())
                            for suffix in (".png", ".html.gz", ".json"):
                                assert (tmp_path / (diag["evidence_id"] + suffix)).stat().st_size
                        context.close()
                    assert results[0] == results[1] and results[0][0]["url"] == ITEM["url"]
                finally:
                    browser.close()
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("field,value", [
    ("bridge_deadline_unix_ns", True), ("bridge_deadline_unix_ns", 0), ("bridge_deadline_unix_ns", "1"),
    ("bridge_deadline_unix_ns", 1.5), ("budget_sec", True), ("canary_bypass_cache", 1),
    ("run_id", True), ("origin", True), ("attempt_id", True), ("search_request_id", True),
])
def test_strict_envelope(field, value):
    with pytest.raises(ValidationError):
        side.BrowserSearchRequest(query="x", **{field: value})


def test_deadlines_and_prelaunch(monkeypatch):
    monkeypatch.setattr(side, "_request_max_sec", lambda: 14)
    monkeypatch.setattr(side, "time", Mock(wraps=time, time_ns=lambda: 100_000_000, monotonic=lambda: 10))
    resolve = side._resolve_request_deadline
    assert resolve(17.5) == 24
    assert resolve(17.5, solver_enabled=True) == 27.5
    assert resolve(17.5, bridge_deadline_unix_ns=17_500_000_000) == 24
    assert resolve(9.5, bridge_deadline_unix_ns=9_500_000_000) == pytest.approx(18.9)
    monkeypatch.setattr(side, "PROVIDER_ORDER", ("naver",))
    monkeypatch.setattr(side, "_perform_search_naver", Mock(side_effect=AssertionError))
    result = side.search(side.BrowserSearchRequest(query="x", bridge_deadline_unix_ns=600_000_000))
    assert result["deadline_exceeded"] and result["degraded"] and not result["cached"]


def test_cache_id_isolation_and_bypass(monkeypatch):
    monkeypatch.setattr(side, "_CACHE", {})
    perform = Mock(side_effect=lambda *a, **kw: dict(results=[ITEM], provider="naver", raw_total=1))
    monkeypatch.setattr(side, "_perform_search", perform)

    def call(**extra):
        return side.search(side.BrowserSearchRequest(**{**CANARY, **extra}))

    first = call()
    second = call(run_id="elsewhere", canary_bypass_cache=True)
    assert second["cached"] and first["attempt_id"] != second["attempt_id"]
    assert not {"run_id", "attempt_id", "search_request_id"}.intersection(next(iter(side._CACHE.values())))
    with patch.object(side, "_cache_put", side_effect=AssertionError), patch.object(side, "_cache_get", side_effect=AssertionError):
        assert call(canary_bypass_cache=True)["cached"] is False
    for change in (dict(query="x"), dict(num_results=6), dict(purpose="probe"), dict(run_id="w50-canary-")):
        call(**change)
        assert call(**change, canary_bypass_cache=True)["cached"]


def test_canary_peer_payload_and_failure_closed(monkeypatch):
    call = Mock(return_value=dict(results=[ITEM], raw_total=1, http_status=200, nav_http_status=200,
                                  provider="naver", engine=ITEM["engine"], cached=False, attempt_id="test"))
    monkeypatch.setattr(bridge, "_call_headless_search", call)
    path = "/internal/naver-canary"
    with TestClient(bridge.app, client=("192.0.2.1", 8000)) as client:
        assert client.post(path, json=CANARY, headers={"X-Forwarded-For": "127.0.0.1"}).status_code == 403
    with TestClient(bridge.app, client=("::1", 8000)) as client:
        for change in (dict(query="x"), dict(num_results="5"), dict(num_results=True), dict(purpose="x"),
                       dict(run_id="w50-canary-"), dict(extra=True)):
            assert client.post(path, json={**CANARY, **change}).status_code == 400
        call.assert_not_called()
        assert client.post(path, json=CANARY).json()["degraded"] is True
        call.return_value["degraded"] = False
        result = client.post(path, json=CANARY).json()
        assert result["degraded"] is False and result["normalized_count"] == 1
        assert call.call_args.kwargs["timeout"] == 8 and call.call_args.kwargs["budget_limited"]
        assert call.call_args.kwargs["canary_bypass_cache"] is True


def test_path_b_partial_and_trace(monkeypatch):
    monkeypatch.setenv("MCP_DISCOVER_PUBLIC_INSTANCES", "0")
    monkeypatch.setenv("MCP_SEARCH_MAX_PAGES", "1")
    monkeypatch.setenv("MCP_SEARCH_MAX_RETRIES", "0")
    monkeypatch.setenv("MCP_OPENSERP_GOOGLE_URL", "")
    monkeypatch.setattr(bridge, "_headless_fallback_reason", lambda **kw: "empty_results")
    monkeypatch.setattr(bridge.httpx, "get", lambda url, **kw: httpx.Response(
        200, request=httpx.Request("GET", url), json={"results": [ITEM]}))
    call = Mock(return_value=dict(results=[], deadline_exceeded=True, diagnostics=[dict(evidence_id="e")]))
    monkeypatch.setattr(bridge, "_call_headless_search", call)
    for host, expected in (("127.0.0.1", True), ("192.0.2.1", False)):
        with TestClient(bridge.app, client=(host, 1234)) as client:
            result = client.post("/mcp/search", json=CANARY).json()
        assert result["partial"] and result["degraded"] and result["deadline_exceeded"]
        assert result["headless_diagnostics"][0]["evidence_id"] == "e"
        assert call.call_args.kwargs["search_request_id"] == result["search_request_id"]
        assert call.call_args.kwargs["run_id"] == CANARY["run_id"]
        assert call.call_args.kwargs["canary_bypass_cache"] is expected


def test_roundtrip_audit_and_deadline(monkeypatch, capsys):
    monkeypatch.setattr(side, "_CACHE", {})
    monkeypatch.setattr(bridge, "HEADLESS_SEARCH_URL", "http://warp-1:8765/search")
    services = {"sidecar:1": side, "bridge:1": bridge}
    bounds = {key: {"before": service._audit_snapshot()} for key, service in services.items()}
    sent = []

    async def post(body, timeout):
        sent.append(body)
        assert body["budget_sec"] == timeout
        assert 3.8 < (body["bridge_deadline_unix_ns"] - time.time_ns()) / 1e9 <= timeout
        payload = side.search(side.BrowserSearchRequest(**body))
        return httpx.Response(200, request=httpx.Request("POST", "http://mock/search"), json=payload)

    def provider(*args, **kwargs):
        side._observe("nav_dispatch", provider="naver")
        side._navigation_status(SimpleNamespace(status=200))
        return dict(results=[ITEM], raw_total=1, provider="naver")

    monkeypatch.setattr(bridge, "_post_headless_search", post)
    monkeypatch.setattr(side, "_perform_search", provider)
    for cached in (False, True):
        reply = bridge._call_headless_search(**CANARY, timeout=4.5)
        assert reply["cached"] is cached and reply["degraded"] is False
        assert reply["nav_http_status"] == 200 and reply["engine"] == ITEM["engine"]
    assert len(sent) == 2 and sent[0]["attempt_id"] != sent[1]["attempt_id"]
    rows = [json.loads(x) for x in capsys.readouterr().err.splitlines() if x.startswith("{")]
    b, s = ([x for x in rows if x["service"] == service] for service in ("bridge", "sidecar"))
    assert [x["event"] for x in s] == ["start", "nav_dispatch", "terminal", "start", "terminal"]
    assert validator.audit(b, s)["verdict"] == "GO"
    for key, service in services.items():
        bounds[key]["after"] = service._audit_snapshot()
    assert validator.audit(b, s, bounds=bounds, shards=1)["verdict"] == "GO"
    bounds["bridge:1"]["after"]["in_flight"] = 1
    assert validator.audit(b, s, bounds=bounds, shards=1)["coverage_failed"]


@pytest.mark.parametrize("fault,expected", [
    (asyncio.CancelledError, "cancel"), (TimeoutError, "timeout"), (ValueError, "error"),
])
def test_bridge_abort_once(fault, expected, monkeypatch, capsys):
    async def fail(body, timeout):
        raise fault()

    monkeypatch.setattr(bridge, "_HEADLESS_BACKOFF_UNTIL", 0)
    monkeypatch.setattr(bridge, "_post_headless_search", fail)
    if expected == "cancel":
        with pytest.raises(asyncio.CancelledError):
            bridge._call_headless_search(**CANARY, timeout=1)
    else:
        assert bridge._call_headless_search(**CANARY, timeout=1)["degraded"]
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.startswith("{")]
    assert [r["event"] for r in events] == ["dispatch", "terminal"]
    assert events[-1]["outcome"] == expected and events[-1]["abort_ns"] > 0


@pytest.mark.parametrize("stage", ["read", "parse"])
def test_post_goto_expiry_never_parses(monkeypatch, stage):
    pw = MagicMock()
    browser = pw.sync_playwright.return_value.__enter__.return_value.chromium.launch.return_value
    page = browser.new_context.return_value.new_page.return_value
    clock = Mock(wraps=time, monotonic=Mock(return_value=100))
    monkeypatch.setattr(side, "time", clock)
    monkeypatch.setattr(side, "_provider_blocked", lambda _: False)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", pw)
    monkeypatch.setattr(side, "_parse_naver_results", Mock(side_effect=AssertionError))

    def expire(*args, **kwargs):
        clock.monotonic.return_value = 110
        return ""

    target = page.goto if stage == "read" else page.content
    target.side_effect = expire
    reply = side._perform_search_naver("synthetic", 5, deadline=105)
    assert reply["deadline_exceeded"] and reply["diagnostic"]["stage"] == stage
    if stage == "read":
        page.content.assert_not_called()
    browser.close.assert_called_once()


def test_exception_and_cleanup_terminal(monkeypatch, capsys):
    def fail(*args, **kwargs):
        side._observe("diagnostic", provider="naver", stage="goto", outcome="error",
                      error_type="TimeoutError", evidence_id="e")
        side._close_browser(SimpleNamespace(close=Mock(side_effect=RuntimeError)))

    monkeypatch.setattr(side, "_perform_search", fail)
    monkeypatch.setattr(side, "_CACHE", {})
    with pytest.raises(RuntimeError):
        side.search(side.BrowserSearchRequest(query="x"))
    rows = [json.loads(x) for x in capsys.readouterr().err.splitlines()]
    assert [r["event"] for r in rows] == ["start", "diagnostic", "terminal"]
    assert not rows[-1]["cleanup_ok"] and rows[-1]["evidence_ids"] == ["e"]
    assert rows[-1]["degraded"] is True and rows[-1]["outcome"] == "error"


@pytest.mark.parametrize("service", [side, bridge])
def test_atomic_audit_line(monkeypatch, service):
    stream = Mock()
    monkeypatch.setattr(sys, "stderr", stream)
    monkeypatch.setattr(service, "_AUDIT_SEQ", 0)
    service._audit_event({"attempt_id": "one"}, "diagnostic", stage="a\nb")
    stream.write.assert_called_once()
    line = stream.write.call_args.args[0]
    assert line.endswith("\n") and line.count("\n") == 1
    assert json.loads(line)["schema"] == "v2"


@pytest.fixture
def fallback(monkeypatch):
    for key, value in dict(MCP_DISCOVER_PUBLIC_INSTANCES="0", MCP_SEARCH_MAX_PAGES="1",
                           MCP_SEARCH_MAX_RETRIES="0", MCP_OPENSERP_GOOGLE_URL="",
                           MCP_DIRECT_SEARCH_FALLBACK="0", BROWSER_SEARCH_EVIDENCE_DIR="off").items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(side, "_CACHE", {})
    monkeypatch.setattr(side, "_PROVIDER_BLOCKED_UNTIL", {})
    monkeypatch.setattr(side, "PROVIDER_ORDER", ("naver",))
    monkeypatch.setattr(bridge, "_HEADLESS_BACKOFF_UNTIL", 0)
    monkeypatch.setattr(bridge, "_headless_fallback_reason", lambda **kw: "empty_results")
    monkeypatch.setattr(bridge.httpx, "get", lambda url, **kw: httpx.Response(
        200, request=httpx.Request("GET", url), json={"results": [], "unresponsive_engines": []}))

    async def post(body, timeout):
        payload = side.search(side.BrowserSearchRequest(**body))
        return httpx.Response(200, request=httpx.Request("POST", "http://mock/search"), json=payload)

    monkeypatch.setattr(bridge, "_post_headless_search", post)
    with TestClient(bridge.app, client=("127.0.0.1", 1234)) as client:
        yield client


def _check_trace(capsys, degraded):
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines()
              if line.startswith("{") and '"schema":"v2"' in line]
    b, s = ([e for e in events if e["service"] == name] for name in ("bridge", "sidecar"))
    assert len(b) == 2 and s[-1]["event"] == "terminal"
    assert s[-1]["degraded"] is degraded
    assert validator.audit(b, s)["verdict"] == ("NO-GO" if degraded else "GO")
    return s[-1]


@pytest.mark.parametrize("query,capture", [
    pytest.param('"블렌타인 초콧릿 사랑"', "browser-search-15/20261221T104317Z_naver_no_result_links_125e7f4f.html.gz",
                 id="W46-b0661e0d63b3"),
    pytest.param('"대진철 탈출 정상화"', "browser-search-2/20261222T022250Z_naver_no_result_links_e56302ba.html.gz",
                 id="W47-3b2fdd6152da"),
])
def test_genuine_empty_page(fallback, monkeypatch, capsys, query, capture):
    path = ROOT / "out/browser_search_evidence" / capture
    if not path.exists():
        pytest.skip("archived SERP absent")
    pw = MagicMock()
    browser = pw.sync_playwright.return_value.__enter__.return_value.chromium.launch.return_value
    page = browser.new_context.return_value.new_page.return_value
    page.url = "https://search.naver.com/search.naver?where=web"
    page.content.return_value = gzip.decompress(path.read_bytes()).decode()
    page.goto.return_value.status = 200
    page.evaluate.return_value = []
    monkeypatch.setitem(sys.modules, "playwright.sync_api", pw)
    reply = fallback.post("/mcp/search", json=dict(query=query, num_results=8, purpose="official_title_verify")).json()
    assert reply["degraded"] is False and not reply["headless_error"] and not reply["results"]
    diag, = reply["headless_diagnostics"]
    assert (diag["verdict"], diag["outcome"], diag["http_status"]) == ("ok", "no_result_links", 200)
    term = _check_trace(capsys, False)
    assert term["outcome"] == "empty" and term["results_count"] == 0
    canary = fallback.post("/internal/naver-canary", json=CANARY).json()
    assert canary["normalized_count"] == 0 and canary["degraded"] is True
    assert fallback.post("/mcp/search", json=CANARY).json()["degraded"] is True


@pytest.mark.parametrize("fault", ["parse_zero", "blocked", "skipped", "deadline_exceeded", "timeout",
                                   "error", "exception", "cleanup", "http_503", "unknown_empty"])
def test_failed_provider_is_not_empty(fallback, monkeypatch, capsys, fault):
    def provider(query, *args, **kw):
        if fault not in ("skipped", "deadline_exceeded"):
            side._observe("nav_dispatch", provider="naver")
        if fault in ("parse_zero", "http_503"):
            diag = dict(verdict="ok", http_status=503 if fault == "http_503" else 200,
                        result_links=int(fault == "parse_zero"))
            return side._empty_page_result("naver", query, diag, "")
        if fault == "exception":
            raise ValueError("failed")
        if fault == "cleanup":
            side._close_browser(SimpleNamespace(close=Mock(side_effect=RuntimeError)))
        payload = dict(results=[], provider="naver")
        if fault != "unknown_empty":
            payload[fault] = "navigation error" if fault == "error" else True
        return payload

    monkeypatch.setattr(side, "_perform_search_naver", provider)
    reply = fallback.post("/mcp/search", json={"query": "인식 실패"}).json()
    assert reply["degraded"] is True
    term = _check_trace(capsys, True)
    assert term["outcome"] == (fault if fault in ("blocked", "skipped", "deadline_exceeded", "timeout") else "error")
    assert term["cleanup_ok"] is (fault != "cleanup")


@pytest.mark.parametrize("payload", [
    None, {}, {"results": [ITEM]}, {"blocked": True}, {"error": "goto:Error"},
    *[dict(results=[ITEM], degraded=v) for v in (True, None, 0, 1, "false", [])],
    *[dict(results=[ITEM], degraded=False, **{key: True}) for key in ("blocked", "timeout", "error", "skipped")],
    dict(results=[ITEM], degraded=False, cleanup_ok=False),
])
def test_fail_closed_fallback(fallback, monkeypatch, payload):
    async def post(body, timeout):
        return httpx.Response(200, request=httpx.Request("POST", "http://mock/search"),
                              content=json.dumps(payload))

    monkeypatch.setattr(bridge, "_post_headless_search", post)
    for request in (CANARY, {"query": "정상 검색"}):
        reply = fallback.post("/mcp/search", json=request).json()
        assert reply["headless_used"] and reply["degraded"] is True


def test_no_headless_call_does_not_require_sidecar_fields(fallback, monkeypatch):
    monkeypatch.setattr(bridge, "_headless_fallback_reason", lambda **kw: "")
    monkeypatch.setattr(bridge.httpx, "get", lambda url, **kw: httpx.Response(
        200, request=httpx.Request("GET", url), json={"results": [ITEM]}))
    reply = fallback.post("/mcp/search", json=CANARY).json()
    assert reply["results"] and not reply["headless_used"] and reply["degraded"] is False


def test_skipped_provider_then_success_retains_evidence(fallback, monkeypatch, capsys):
    monkeypatch.setattr(side, "PROVIDER_ORDER", ("cloak", "naver"))
    monkeypatch.setattr(side, "_perform_search_cloak", lambda *a, **kw: dict(skipped=True, results=[]))

    def provider(*args, **kw):
        side._observe("nav_dispatch", provider="naver")
        return dict(results=[ITEM], provider="naver", raw_total=1)

    monkeypatch.setattr(side, "_perform_search_naver", provider)
    for cached in (False, True):
        reply = fallback.post("/mcp/search", json={"query": CANARY["query"]}).json()
        assert reply["results"] and reply["degraded"] is True
        term = _check_trace(capsys, True)
        assert term["cached"] is cached and term["results_count"] == 1


@pytest.mark.parametrize("fault,counter", [
    ("clean", None), ("late", "late"), ("abort", "aborted"), ("missing", "unresolved"),
    ("duplicate", "duplicate"), ("gap", "coverage_failed"), ("restart", "coverage_failed"),
    ("orphan", "orphan"), ("key", "unresolved"), ("expired", "post_deadline_dispatch"),
    ("timeout", "provider_timeout"), ("bad_json", "coverage_failed"), ("no_end", "unresolved"),
    ("duplicate_nav", "duplicate"), ("empty", None), ("empty_nonzero", "coverage_failed"),
    ("empty_degraded", "coverage_failed"), ("zero", "coverage_failed"), ("negative", "coverage_failed"),
    ("bool_count", "coverage_failed"), ("float_count", "coverage_failed"),
    *[(f"{key}:{value}", "coverage_failed") for key in ("deadline_exceeded", "timeout", "degraded")
      for value in ("missing", "null", "0", "1", '"false"')],
])
def test_audit(fault, counter):
    def row(event, seq, stamp, **kw):
        return dict(schema="v2", attempt_id="a", search_request_id="s", origin="bridge", run_id="r",
                    shard="1", event=event, seq=seq, utc_ns=stamp, mono_ns=stamp, deadline_unix_ns=100,
                    budget_ms=10, instance_id="process", **kw)

    b = [row("dispatch", 1, 1), row("terminal", 2, 80, outcome="reply", status=200, elapsed_ms=1, abort_ns=None)]
    s = [row("start", 1, 2), row("nav_dispatch", 2, 3, provider="naver"),
         row("terminal", 3, 75, provider="naver", cached=False, results_count=1, outcome="success",
             stage="complete", elapsed_ms=1, evidence_ids=[], cleanup_ok=True, error_type=None,
             degraded=False, deadline_exceeded=False, timeout=False)]
    if ":" in fault:
        field, value = fault.split(":")
        if value == "missing":
            del s[-1][field]
        else:
            s[-1][field] = json.loads(value)
    elif fault == "duplicate_nav":
        s.insert(2, dict(s[1], seq=3, utc_ns=4, mono_ns=4))
        s[-1]["seq"] = 4
    elif fault.startswith("empty"):
        s[-1].update(outcome="empty", results_count=3 if fault == "empty_nonzero" else 0,
                     degraded=fault == "empty_degraded")
    elif fault in ("zero", "negative", "bool_count", "float_count"):
        s[-1]["results_count"] = {"zero": 0, "negative": -1, "bool_count": True, "float_count": 1.0}[fault]
    elif fault == "late":
        s[-1]["utc_ns"] = 81
    elif fault == "abort":
        b[-1].update(outcome="cancel", abort_ns=55)
    elif fault == "missing":
        s.pop()
    elif fault == "duplicate":
        b.append(dict(b[-1], seq=3))
    elif fault == "gap":
        s[-1]["seq"] = 4
    elif fault == "restart":
        s[-1]["instance_id"] = "new"
    elif fault == "orphan":
        b.clear()
    elif fault == "key":
        s[-1]["run_id"] = "other"
    elif fault == "expired":
        s[1]["utc_ns"] = 101
    elif fault == "timeout":
        s[-1].update(error_type="TimeoutError", outcome="error")
    elif fault == "bad_json":
        s.append('{"schema":"v2",')
    elif fault == "no_end":
        b.pop()
    report = validator.audit(b, s)
    if counter:
        assert report[counter] and report["verdict"] == "NO-GO"
    else:
        assert report["verdict"] == "GO" and report["accounting_consistent"]


def test_w49_legacy_regression():
    if not W49.exists():
        pytest.skip("W49 archival logs absent")
    result = validator.legacy(W49)
    assert (result["dispatch"], result["access"], result["late"], result["unresolved"]) == (81, 73, 7, 1)
    assert not result["accounting_consistent"] and result["verdict"] == "NO-GO"
