"""검색 결과 URL의 추적용 쿼리(노벨피아 ?sid= 등)를 근거로 받기 전에 지우는지 확인한다.

2026-11-18 80건 재실행에서 google cse가 돌려준 https://novelpia.com/novel/233173?sid=bnr_novel_233173 이
검색 근거에 그대로 들어가 heretic_url·official_url·최종 판정 문구의 공식 URL까지 이어졌다.
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from llm_batch.agentic_pipeline import AgenticPipeline  # noqa: E402
from llm_batch.domain.rules import strip_tracking_query  # noqa: E402
from llm_batch.experts.orchestrator import ConversationContext  # noqa: E402

SID_URL = "https://novelpia.com/novel/233173?sid=bnr_novel_233173"
CLEAN_URL = "https://novelpia.com/novel/233173"
SEARCH_TITLE = "웹소설로 꿈꾸는 세상! - 죽었다 깨어도 수선 - 노벨피아"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (SID_URL, CLEAN_URL),
        ("https://novelpia.com/novel/217943?sid=main5", "https://novelpia.com/novel/217943"),
        ("https://m.novelpia.com/novel/217943?sid=main5", "https://m.novelpia.com/novel/217943"),
        # 남는 쿼리는 순서와 인코딩을 그대로 둔다.
        ("https://novelpia.com/novel/1?page=2&sid=x&q=%ED%85%8C", "https://novelpia.com/novel/1?page=2&q=%ED%85%8C"),
        # utm_*·fbclid·gclid는 사이트와 관계없이 지우고 작품 식별 쿼리는 남긴다.
        (
            "https://series.naver.com/novel/detail.series?productNo=23456&utm_source=x&UTM_Medium=y",
            "https://series.naver.com/novel/detail.series?productNo=23456",
        ),
        ("https://page.kakao.com/content/12345?fbclid=abc#comments", "https://page.kakao.com/content/12345#comments"),
        ("https://www.joara.com/book/1?book_code=1&gclid=z", "https://www.joara.com/book/1?book_code=1"),
    ],
)
def test_strip_tracking_query_removes_only_tracking_keys(url, expected):
    assert strip_tracking_query(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        # 노벨피아가 아닌 사이트의 sid는 식별자일 수 있어 그대로 둔다.
        "https://example.com/view?sid=42",
        "https://series.naver.com/novel/detail.series?productNo=13855621",
        "https://gall.dcinside.com/mgallery/board/view/?id=genrenovel&no=12896937",
        "https://namu.wiki/w/%EC%A3%BD%EC%97%88%EB%8B%A4",
        CLEAN_URL,
        "",
        "not a url ?sid=1",
    ],
)
def test_strip_tracking_query_returns_input_when_nothing_to_strip(url):
    assert strip_tracking_query(url) is url


def test_strip_tracking_query_passes_non_strings_through():
    assert strip_tracking_query(None) is None


def test_search_ingestion_stores_clean_url_on_the_same_row_object():
    ctx = ConversationContext(
        post_id=11718075,
        post_data={"post_id": 11718075, "title": "죽깨수 언제 옴"},
        comments=[],
    )
    row = {"title": SEARCH_TITLE, "url": SID_URL, "content": "작가명 돌마늘"}

    assert ctx.add_search_results([row]) == 1

    stored = ctx.search_results[0]
    # filtered preview 회수는 같은 dict 객체로 짝을 찾으므로 행 객체를 바꾸지 않는다.
    assert stored is row
    assert stored["url"] == CLEAN_URL
    assert CLEAN_URL in ctx.source_trust_scores
    assert SID_URL not in ctx.source_trust_scores
    # 추적값만 다른 같은 작품 URL은 중복이다.
    assert ctx.add_search_results([{"title": SEARCH_TITLE, "url": "https://novelpia.com/novel/233173?sid=main5"}]) == 0


class _GoogleCseMCP:
    def __init__(self) -> None:
        self.calls = 0

    def search(self, query: str, purpose: str = ""):
        self.calls += 1
        return {
            "results": [{"title": SEARCH_TITLE, "url": SID_URL, "content": "작가명 돌마늘", "engine": "google cse"}],
            "raw_total": 1,
            "total": 1,
        }


def _pipeline_with(mcp) -> AgenticPipeline:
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


def test_mcp_search_results_reach_the_pipeline_without_tracking_query():
    mcp = _GoogleCseMCP()
    pipeline = _pipeline_with(mcp)

    results, _meta = pipeline._search_with_meta("죽깨수 돌마늘 웹소설", "source_anticipation_probe")
    cached, cached_meta = pipeline._search_with_meta("죽깨수 돌마늘 웹소설", "source_anticipation_probe")

    assert [row["url"] for row in results] == [CLEAN_URL]
    assert mcp.calls == 1 and cached_meta.get("from_cache")
    assert [row["url"] for row in cached] == [CLEAN_URL]
