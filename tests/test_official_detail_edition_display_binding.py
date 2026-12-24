"""공식 상세의 판본 표시가 게시글이 말하지 않은 판본을 기본 제목에 덧붙이지 않는지 확인한다.

11718097 《망겜의 힐러》 15:00 실행은 Verifier가 노벨피아 연재본 상세(book.novelpia.com/novel/13336)를
고정했고, 표시 제목 결속이 '망겜의 힐러'에 '[연재본]'을 복원했다. 게시글은 판본을 말하지 않아
공개 판정의 판본 관계 검사(edition_current_relation_unverified)에서 보류됐다.
이 시험이 실패하면 어느 판본 상세가 먼저 고정되느냐에 따라 같은 글의 공개 판정이 다시 흔들릴 수 있다.
"""
from __future__ import annotations

import io
import sys
from contextlib import redirect_stderr
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from llm_batch.agentic_pipeline import AgenticPipeline  # noqa: E402
from llm_batch.domain.title_integrity import parse_title_integrity_parts  # noqa: E402
from llm_batch.experts.orchestrator import ConversationContext, ExpertType  # noqa: E402
from llm_batch.promotion_gate import (  # noqa: E402
    EvidenceRecord,
    GroundingState,
    ScopeState,
    unnamed_edition_suffix_markers,
)

TITLE = "망겜의 힐러"
URL = "https://book.novelpia.com/novel/13336"
POST_TITLE = "망겜힐은 오행복 박태양이 빌런이였어야돼"
BODY = "그냥 빌런이 아니라 오행복은 한 마을을 책임져야 하는 사람과의 입장 차이에서 오는 대립"
HEADER_TEXT = "\n".join([
    "앤드북스",
    "연재본 > 판타지",
    "망겜의 힐러 [연재본]",
    "작가 검미성",
    "출판사 문피아",
    "회차 173",
    "한 소방관이 눈을 떴을 때, 그는 조그만 소녀가 되어있었고...",
])
# 15:00 실행에서 제목을 확정할 때까지 들어온 검색 행. 기본 제목의 플랫폼 상세 행은 아직 없었다.
SEARCH_ROWS = [
    {"title": "망겜의 힐러 - 나무위키", "url": "https://namu.wiki/w/%EB%A7%9D%EA%B2%9C%EC%9D%98%20%ED%9E%90%EB%9F%AC",
     "content": "오행복의 양아들로, 부모가 박태양을 오행복에게 떠넘긴 뒤 오행복이 박태양을 입양했다."},
    {"title": "망겜의 힐러 [연재본]", "url": URL,
     "content": "연재본 > 판타지 망겜의 힐러 [연재본] 작가 검미성 출판사 문피아 회차 173 완결"},
    {"title": "망겜의 힐러 - 웹소설 문피아", "url": "https://novel.munpia.com/328421/neSrl/5169205",
     "content": "망겜의 힐러 173화"},
]


class _NoExternal:
    pass


def _pipeline() -> AgenticPipeline:
    pipeline = AgenticPipeline(llm=_NoExternal(), mcp=_NoExternal(), max_iterations=1)
    pipeline.enable_heretic_live_fetch = False
    return pipeline


def _context(body: str = BODY, *, extra_blocks: tuple = ()) -> ConversationContext:
    blocks = [{"type": "text", "text": body}, *({"type": "text", "text": text} for text in extra_blocks)]
    ctx = ConversationContext(
        post_id=11718097,
        post_data={"post_id": 11718097, "title": POST_TITLE, "content_blocks": blocks},
        comments=["검미성이면 할 수 있는데 빼니까 밋밋해짐"],
    )
    ctx.search_results = [dict(row) for row in SEARCH_ROWS]
    ctx.fetched_page_info = [{
        "url": URL,
        "text": HEADER_TEXT,
        "structured_info": {
            "title": "앤드북스", "page_title": "앤드북스", "page_type": "novel_page",
            "content_status": "active", "author": "검미성",
        },
    }]
    return ctx


def _suffix(title: str) -> tuple:
    return parse_title_integrity_parts(title).suffix_identity_components


@pytest.mark.parametrize(
    "display, source, expected",
    [
        ("망겜의 힐러[연재본]", POST_TITLE, ("연재본",)),
        ("망겜의 힐러 [단행본]", "망겜힐 재밌음", ("단행본",)),
        ("망겜의 힐러[연재본]", "망겜힐 연재 언제 끝남", ("연재본",)),
        ("망겜의 힐러[연재본]", "망겜힐 [연재본] 읽는 중", ()),
        ("망겜의 힐러[연재본]", "망겜힐 연재본으로 보는데", ()),
        ("망겜의 힐러 [연재본][19]", POST_TITLE, ()),
        ("망겜의 힐러 [D]", POST_TITLE, ()),
        ("나 혼자만 레벨업 [외전]", "나혼렙 외전", ()),
        ("망겜의 힐러", POST_TITLE, ()),
    ],
)
def test_unnamed_edition_suffix_markers(display, source, expected):
    assert unnamed_edition_suffix_markers(_suffix(display), display, source) == expected


def test_unnamed_edition_display_does_not_bind_base_title():
    pipeline = _pipeline()
    ctx = _context()
    with redirect_stderr(io.StringIO()):
        binding = pipeline._official_detail_display_title_binding(ctx, TITLE, URL)
        canonical = pipeline._canonical_official_detail_display_title_for_candidate(ctx, TITLE, URL)
        edition_binding = pipeline._official_detail_display_title_binding(ctx, "망겜의 힐러 [연재본]", URL)

    assert binding["status"] == "unavailable"
    assert binding["reason_code"] == "official_detail_display_edition_variant_unverified"
    assert _suffix(binding["edition_display_title"]) == ("연재본",)
    assert canonical is None
    # 이미 판본을 가진 후보의 정확한 결속은 바뀌지 않는다.
    assert edition_binding["status"] == "compatible"
    assert edition_binding["reason_code"] == "official_detail_display_title_exact"


@pytest.mark.parametrize(
    "body, extra_blocks",
    [
        ("연재본으로 보는데 오행복 박태양 대립이 아쉬움", ()),
        (BODY, (URL,)),
    ],
    ids=["post_names_edition", "post_links_edition_detail"],
)
def test_post_named_edition_keeps_display_restoration(body, extra_blocks):
    pipeline = _pipeline()
    ctx = _context(body, extra_blocks=extra_blocks)
    with redirect_stderr(io.StringIO()):
        binding = pipeline._official_detail_display_title_binding(ctx, TITLE, URL)

    assert binding["status"] == "compatible"
    assert binding["reason_code"] == "official_detail_display_identity_component_restored"
    assert _suffix(binding["canonical_title"]) == ("연재본",)


def test_final_title_correction_keeps_base_title_for_locked_edition_detail():
    pipeline = _pipeline()
    ctx = _context()
    ctx.set_expert_output(ExpertType.VERIFIER, {
        "verification_result": {
            "is_relevant": True,
            "novel_identity": {"official_novel_title": TITLE, "heretic_url": URL, "confidence": "High"},
            "relation_judgment": {
                "relation_type": "explicit_alias", "discussion_target": "specific_work",
                "promotion_decision": "allow", "confidence": "high",
            },
        },
    })
    log = io.StringIO()
    with redirect_stderr(log):
        corrected = pipeline._correct_title_final(TITLE, ctx, candidate_url=URL)

    assert "fast-path(verifier_official_lock)" in log.getvalue()
    assert corrected == TITLE


def test_public_gate_keeps_base_title_for_unnamed_edition_detail():
    pipeline = _pipeline()
    ctx = _context()
    final_decision: dict = {}
    with redirect_stderr(io.StringIO()):
        decision = pipeline._record_public_title_gate_decision(
            ctx,
            GroundingState(
                post_id=11718097,
                candidate_title=TITLE,
                candidate_url=URL,
                official_title_exists=True,
                row_discusses_work_as_work=True,
                title_resolution_state="resolved",
                work_resolution="resolved",
                scope=ScopeState(
                    scope_kind="current_work", confidence="high", direct_bridge_sources=["contract_test"],
                ),
            ),
            [EvidenceRecord(kind="contract_test", supports_publish=True, reason_code="contract_test",
                            candidate_title=TITLE)],
            final_decision=final_decision,
        )

    assert decision["publish_allowed"] is True
    assert decision["official_title"] == TITLE
    assert decision["official_url"] is None
    assert "edition_current_relation_unverified" not in decision["reason_codes"]
