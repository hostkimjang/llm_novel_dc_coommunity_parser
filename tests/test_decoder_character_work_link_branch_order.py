"""본문증거 가드의 통과 분기 순서가 본문 인물-작품 검증 기록을 바꾸지 않는지 확인한다.

11718097 《망겜의 힐러》는 실행마다 같은 검색 근거(나무위키 작품 문서에 오행복·박태양)가
있었지만, 작가 검증 분기가 먼저 term을 통과시키거나 제목 앵커가 인물명으로 잡히면
verified_character_work_links가 빠져 공개 판정에서 보류됐다.
이 시험이 실패하면 같은 검색 근거에서도 통과 분기 순서나 문자열 해시 시드에 따라
작품 근거가 생기거나 빠져 공개 판정이 실행마다 달라질 수 있다는 뜻이다.
"""
from __future__ import annotations

import io
import sys
from contextlib import redirect_stderr
from copy import deepcopy
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from llm_batch.agentic_pipeline import AgenticPipeline  # noqa: E402
from llm_batch.domain.models import ContentBlock, PostInput  # noqa: E402
from llm_batch.experts.decoder import DecoderExpert  # noqa: E402
from llm_batch.experts.orchestrator import ConversationContext  # noqa: E402

TITLE = "망겜의 힐러"
POST_ID = 11718097
POST_URL = "https://gall.dcinside.com/mgallery/board/view/?id=genrenovel&no=11718097"
NAMU_ROW = {
    "title": "망겜의 힐러 - 나무위키",
    "url": "https://namu.wiki/w/%EB%A7%9D%EA%B2%9C%EC%9D%98%20%ED%9E%90%EB%9F%AC",
    "content": (
        "오행복의 양아들로, 세계 멸망 초기에 부모가 박태양을 오행복에게 떠넘긴 뒤 자살했고, "
        "그것을 확인한 오행복이 박태양을 입양하면서 부모자식 관계가 되었다."
    ),
}
OFFICIAL_ROW = {
    "title": "망겜의 힐러 - 네이버 시리즈",
    "url": "https://series.naver.com/novel/detail.series?productNo=9146730",
    "content": "망겜의 힐러. 작가 검미성.",
}


class _NoExternal:
    pass


def _pipeline() -> AgenticPipeline:
    return AgenticPipeline(llm=_NoExternal(), mcp=_NoExternal(), max_iterations=2)


def _context(pipeline: AgenticPipeline, search_results: list[dict]) -> ConversationContext:
    post = PostInput(
        gallery_id="genrenovel",
        post_id=POST_ID,
        title="망겜힐은 오행복 박태양이 빌런이였어야돼",
        author="ㅇㅇ",
        url=POST_URL,
        content_blocks=[
            ContentBlock(type="image", url="https://dcimg7.dcinside.co.kr/viewimage.php?id=test&no=1"),
            ContentBlock(type="text", text="그냥 빌런이 아니라 오행복은 한 마을을 책임져야 하는 사람과의 입장 차이에서 오는 대립"),
            ContentBlock(type="text", text="박태양은 박태양 스스로도 어쩔 수 없는 사건들에 휘말리면서 결국은 대립"),
            ContentBlock(
                type="text",
                text="근데 ts녀를 너무 사랑해서 괴롭힐 수 없기 때문에 족장님도 참으면서 선 안넘고 박태양도 비중 사라짐",
            ),
        ],
        comments=[
            "그랬으면 도파민 더 돌긴했을듯",
            "검미성이면 할 수 있는데 빼니까 밋밋해짐",
            "검미성은 이쪽이 익숙한맛인데 검미성이 ts녀를 사랑해서...",
        ],
    )
    ctx = ConversationContext(post_id=POST_ID, post_data=pipeline._post_to_dict(post), comments=list(post.comments))
    ctx.search_results = deepcopy(search_results)
    return ctx


def _gatekeeper(characters=("오행복", "박태양")) -> dict:
    return {
        "detected_entities": {
            "possible_titles": ["망겜힐"],
            "possible_characters": list(characters),
            "possible_authors": ["검미성"],
        },
        "key_terms": ["망겜힐", "오행복", "박태양", "빌런", "ts녀", "검미성"],
    }


def _term(original, *, morphemes, interp_type, anchor_type, confidence="high"):
    return {
        "original": original,
        "morphemes": list(morphemes),
        "interpretations": [{"type": interp_type, "value": original, "context_fit": "high"}],
        "candidates": [],
        "best_match": {"title": TITLE, "confidence": confidence},
        "grounding": {"is_grounded": True, "anchor_type": anchor_type},
        "is_author_name": False,
    }


def _decoder_result(alias_confidence="high", extra_terms=()) -> dict:
    """21:31 실행처럼 Decoder LLM이 작가 term에도 작품명을 붙인 출력."""
    author = {
        "original": "검미성",
        "morphemes": ["검미성"],
        "interpretations": [{"type": "author_name", "value": "검미성", "context_fit": "high"}],
        "candidates": [],
        "best_match": {"title": TITLE, "confidence": "high"},
        "grounding": {"is_grounded": True, "anchor_type": "author_mention"},
        "is_author_name": True,
        "author_info": {"name": "검미성"},
    }
    return {
        "decoded_terms": [
            _term("망겜힐", morphemes=("망겜", "힐"), interp_type="novel_title",
                  anchor_type="title_mention", confidence=alias_confidence),
            _term("오행복", morphemes=("오행복",), interp_type="character_name", anchor_type="character_mention"),
            _term("박태양", morphemes=("박태양",), interp_type="character_name", anchor_type="character_mention"),
            *extra_terms,
            author,
        ],
        "overall_confidence": "high",
    }


def _run_guard(ctx, result=None, gatekeeper=None):
    decoder = DecoderExpert(llm_client=_NoExternal())
    buffer = io.StringIO()
    with redirect_stderr(buffer):
        out = decoder._guard_no_body_evidence(result or _decoder_result(), gatekeeper or _gatekeeper(), ctx)
    return out, buffer.getvalue()


def _links(ctx):
    return [link for link in (getattr(ctx, "verified_character_work_links", None) or []) if isinstance(link, dict)]


def test_author_verified_branch_still_records_character_work_link_and_bridges_gate():
    pipeline = _pipeline()
    ctx = _context(pipeline, [NAMU_ROW, OFFICIAL_ROW])
    before_rows = deepcopy(ctx.search_results)

    _, log = _run_guard(ctx)

    assert "본문 작가명이 해당 작품의 작가로 Decoder 검증됨" in log
    links = _links(ctx)
    assert len(links) == 1, links
    assert links[0]["title"] == TITLE
    assert links[0]["abbreviation"] == "망겜힐"
    assert links[0]["verified_character"] in {"오행복", "박태양"}
    assert ctx.search_results == before_rows
    assert pipeline._has_strong_verified_character_work_links(ctx, TITLE)
    assert pipeline._has_strict_direct_work_anchor_for_no_work_rescue(ctx, TITLE)


def test_title_anchor_prefers_work_alias_over_equal_length_character_names():
    pipeline = _pipeline()
    ctx = _context(pipeline, [NAMU_ROW])

    out, log = _run_guard(ctx)

    assert "캐릭터 드리프트 가드: term='오행복'" not in log
    assert "캐릭터 드리프트 가드: term='박태양'" not in log
    by_original = {term["original"]: term for term in out["decoded_terms"]}
    assert by_original["오행복"]["best_match"]["title"] == TITLE
    assert by_original["박태양"]["best_match"]["title"] == TITLE


@pytest.mark.parametrize("with_plain_alias", [False, True])
def test_particle_attached_alias_term_records_particle_free_strong_link(with_plain_alias):
    """11-30 3333 실행 w2_r1: Decoder가 '망겜힐은'(조사 포함) term을 먼저 내 링크 별칭이 일반어로 판정됐다."""
    pipeline = _pipeline()
    ctx = _context(pipeline, [NAMU_ROW, OFFICIAL_ROW])
    particle = _term("망겜힐은", morphemes=("망겜", "힐"), interp_type="novel_title", anchor_type="title_mention")
    result = _decoder_result()
    rest = [term for term in result["decoded_terms"] if term["original"] not in {"오행복", "박태양"}]
    if not with_plain_alias:
        rest = [term for term in rest if term["original"] != "망겜힐"]
    result["decoded_terms"] = [particle, *rest]

    _run_guard(ctx, result=result)

    links = _links(ctx)
    assert len(links) == 1, links
    assert links[0]["abbreviation"] == "망겜힐"
    assert links[0]["title"] == TITLE
    assert pipeline._has_strong_verified_character_work_links(ctx, TITLE)


_FAMILY_TERM = _term("족장님", morphemes=("족장", "님"), interp_type="novel_title", anchor_type="plot_mention")


@pytest.mark.parametrize(
    "case, rows, result_kwargs, characters",
    [
        (
            "other_work_row",
            [
                {
                    "title": "오, 행복 - 웹소설 - 카카오페이지",
                    "url": "https://page.kakao.com/content/48688616",
                    "content": "로맨스 웹소설. 오행복 박태양 검색에서 우연히 잡힌 다른 작품.",
                },
                OFFICIAL_ROW,
            ],
            {},
            ("오행복", "박태양"),
        ),
        (
            "generic_role_only",
            [{**NAMU_ROW, "content": "빌런 플레이어가 등장하는 아포칼립스물"}],
            {},
            ("빌런",),
        ),
        (
            "self_post_row",
            [
                {
                    "title": "망겜의 힐러 오행복 박태양 - 장르소설 마이너 갤러리",
                    "url": POST_URL,
                    "content": "망겜힐은 오행복 박태양이 빌런이였어야돼",
                }
            ],
            {},
            ("오행복", "박태양"),
        ),
        (
            "alias_mismatch_term",
            [NAMU_ROW],
            {"alias_confidence": "none", "extra_terms": (_FAMILY_TERM,)},
            ("오행복", "박태양"),
        ),
        (
            "low_confidence_alias",
            [NAMU_ROW],
            {"alias_confidence": "low"},
            ("오행복", "박태양"),
        ),
    ],
)
def test_character_work_link_requires_work_row_specific_character(case, rows, result_kwargs, characters):
    pipeline = _pipeline()
    ctx = _context(pipeline, rows)
    result = _decoder_result(**result_kwargs)
    if case in {"alias_mismatch_term", "low_confidence_alias"}:
        # 인물 term은 다른 분기에서 따로 기록될 수 있으므로 alias 규칙만 남긴다.
        result["decoded_terms"] = [
            term for term in result["decoded_terms"] if term["original"] not in {"오행복", "박태양"}
        ]

    _run_guard(ctx, result=result, gatekeeper=_gatekeeper(characters))

    assert _links(ctx) == [], case
    assert not pipeline._has_strong_verified_character_work_links(ctx, TITLE), case
