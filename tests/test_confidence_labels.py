"""confidence 라벨 해석을 한곳으로 모은 뒤의 동작을 확인한다.

대문자 라벨(Max/High)이 Verifier에서 0.5로 뭉개지던 문제, arbiter의 0~3 변환에서
Max가 0으로 읽히던 문제의 회귀 시험도 함께 둔다. 전문가 시험은 가짜 LLM 응답만 쓴다.
"""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from llm_batch.domain.confidence import (  # noqa: E402
    canonical_confidence_label,
    confidence_at_least,
    confidence_display_label,
    confidence_is,
    confidence_label_from_rank,
    confidence_rank,
    confidence_unit_score,
    expert_confidence_label,
    normalize_confidence_label,
)
from llm_batch.experts.arbiter import ArbiterExpert  # noqa: E402
from llm_batch.experts.decoder import DecoderExpert  # noqa: E402
from llm_batch.experts.gatekeeper import GatekeeperExpert  # noqa: E402
from llm_batch.experts.orchestrator import ConversationContext, ExpertType  # noqa: E402
from llm_batch.experts.verifier import VerifierExpert  # noqa: E402


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("Max", "max"), (" HIGH ", "high"), ("Medium", "medium"), ("mid", "medium"),
        ("low", "low"), ("None", "none"), ("very high", None), ("", None), (None, None), (0.9, None),
    ],
)
def test_normalize_confidence_label(raw, expected):
    assert normalize_confidence_label(raw) == expected


def test_confidence_rank_orders_labels_without_case():
    assert [confidence_rank(label) for label in ("None", "low", "MEDIUM", "High", "max")] == [0, 1, 2, 3, 4]


def test_collapse_max_keeps_zero_to_three_scale_and_reads_max():
    # 예전 arbiter conf_to_num·_st_conf_num에는 max가 없어 Max가 0(none)이 됐다.
    assert confidence_rank("Max", collapse_max=True) == 3
    assert confidence_rank("High", collapse_max=True) == 3
    assert confidence_rank("medium", collapse_max=True) == 2


@pytest.mark.parametrize("value, expected", [(0.95, 3), (0.7, 3), (0.69, 2), (0.5, 2), (0.3, 1), (0.29, 0), (3, 3)])
def test_numbers_use_the_existing_floors(value, expected):
    assert confidence_rank(value) == expected
    assert confidence_rank(value, collapse_max=True) == expected


def test_default_and_numeric_switch():
    assert confidence_rank("very high") == 0
    assert confidence_rank("unknown", default=1) == 1
    assert confidence_rank(None, default=1) == 1
    assert confidence_rank(0.9, numeric=False) == 0
    assert confidence_rank(0.9, numeric=False, default=1) == 1
    # bool은 숫자 confidence로 보지 않는다.
    assert confidence_rank(True) == 0


def test_label_from_rank_and_canonical_label():
    assert [confidence_label_from_rank(r) for r in (-1, 0, 1, 2, 3, 4, 9)] == [
        "None", "None", "Low", "Medium", "High", "Max", "Max",
    ]
    assert canonical_confidence_label(" max ") == "Max"
    assert canonical_confidence_label("max", collapse_max=True) == "High"
    assert canonical_confidence_label("mid") == "Medium"
    assert canonical_confidence_label("unknown") == "None"
    assert canonical_confidence_label(0.9) == "None"


@pytest.mark.parametrize(
    "value, expected",
    [
        ("Max", 1.0), ("high", 0.9), ("Medium", 0.65), ("low", 0.35), ("none", 0.0),
        ("very_high", 0.95), ("Very High", 0.95), (85, 0.85), (0.4, 0.4), (250, 1.0), (-0.2, 0.0),
        ("0.65", 0.65), ("85", 1.0),
    ],
)
def test_unit_score_keeps_existing_values(value, expected):
    assert confidence_unit_score(value) == pytest.approx(expected)


def test_unit_score_default_for_unreadable_values():
    assert confidence_unit_score("", default=0.4) == 0.4
    assert confidence_unit_score("unknown", default=0.4) == 0.4
    assert confidence_unit_score(None, default=0.4) == 0.4


def test_expert_label_keeps_capitalized_labels():
    # Verifier는 Max/High를 대문자로 낸다. 예전 소문자 키 매핑은 이 값을 모두 기본값 0.5로 만들었다.
    assert expert_confidence_label("Max", default="low") == "max"
    assert expert_confidence_label("High", default="low") == "high"
    assert expert_confidence_label(None, default="low") == "low"
    assert expert_confidence_label("  ", default="medium") == "medium"
    assert expert_confidence_label("very sure", default="medium") == "unknown"


def test_display_label():
    assert confidence_display_label("max") == "Max"
    assert confidence_display_label("unknown") == "Unknown"
    assert confidence_display_label(0.6) == "0.60"


def test_strongest_label_choice_prefers_max_over_high():
    # Decoder의 overall_confidence 재계산 규칙이다. 예전 매핑은 대소문자를 가리고 max가 없어 첫 값을 골랐다.
    labels = ["medium", "Max", "High"]
    assert max(labels, key=lambda c: confidence_rank(c, numeric=False)) == "Max"


@pytest.mark.parametrize(
    "value, labels, expected",
    [
        ("High", ("high",), True), (" high ", ("High",), True), ("mid", ("medium",), True),
        ("Max", ("high",), False), ("None", ("none",), True), (None, ("none",), False),
        ("", ("none", "low"), False), (0.9, ("high",), False), ("very high", ("high",), False),
    ],
)
def test_confidence_is_ignores_case_but_not_meaning(value, labels, expected):
    assert confidence_is(value, *labels) is expected


@pytest.mark.parametrize(
    "value, label, expected",
    [
        ("Max", "high", True), ("high", "high", True), ("MEDIUM", "high", False), ("mid", "medium", True),
        ("None", "none", True), (None, "none", False), ("unknown", "low", False), (0.95, "high", False),
    ],
)
def test_confidence_at_least_follows_label_order(value, label, expected):
    assert confidence_at_least(value, label) is expected


def test_comparison_rejects_unknown_reference_label():
    # 비교 기준 라벨의 오타는 조용히 False가 되지 않고 바로 드러나야 한다.
    with pytest.raises(ValueError):
        confidence_is("High", "hgih")
    with pytest.raises(ValueError):
        confidence_at_least("High", "very high")
    with pytest.raises(ValueError):
        confidence_is("High")


def _context(post_id: int) -> ConversationContext:
    post = {
        "post_id": post_id,
        "title": "아카살 좋다",
        "content_blocks": [{"type": "text", "text": "아카살 정주행 중"}],
    }
    return ConversationContext(post_id=post_id, post_data=post, comments=[])


class _FakeDecoderLLM:
    def __init__(self, confidence: str):
        self.confidence = confidence

    def _stream_chat_http(self, *args, **kwargs):
        return (
            '{"decoded_terms":[],"needs_verification":false,'
            '"overall_confidence":"' + self.confidence + '","notes":"ok"}'
        )


class _FakeGatekeeperLLM:
    def _stream_chat_http(self, *args, **kwargs):
        return (
            '{"is_noise": false, "post_type": "discussion", "confidence": "High", '
            '"key_terms": ["아카살"], "detected_entities": {}, "context_clues": {}}'
        )


@pytest.mark.parametrize("raw, expected", [("Max", "max"), ("High", "high"), ("none", "none")])
def test_decoder_records_its_own_label(raw, expected):
    ctx = _context(1)
    DecoderExpert(llm_client=_FakeDecoderLLM(raw)).analyze(
        gatekeeper_result={"_post_id": 1, "key_terms": ["아카살"], "context_clues": {}},
        search_results=[],
        slang_dictionary={},
        ctx=ctx,
    )
    assert ctx.expert_confidence["decoder"] == expected


def test_gatekeeper_records_its_own_label():
    ctx = _context(2)
    GatekeeperExpert(llm_client=_FakeGatekeeperLLM()).analyze(
        post=deepcopy(ctx.post_data), comments=[], rules_config={}, ctx=ctx,
    )
    assert ctx.expert_confidence["gatekeeper"] == "high"


class _CapturedRequest(BaseException):
    """첫 전송 경계에서 멈춰 모델 응답을 만들지 않는다."""


class _CaptureOnlyTransport:
    def __init__(self):
        self.calls = []

    def _stream_chat_http(self, **kwargs):
        self.calls.append(deepcopy(kwargs))
        raise _CapturedRequest()


def test_arbiter_prompt_shows_expert_labels_instead_of_numbers():
    ctx = _context(81002)
    ctx.set_expert_output(ExpertType.DECODER, {
        "decoded_terms": [{"original": "아카살", "best_match": {"title": "아카데미에서 살아남기", "confidence": "High"}}],
        "overall_confidence": "high",
    })
    ctx.expert_confidence.update({"gatekeeper": "medium", "decoder": "high", "verifier": "max"})
    transport = _CaptureOnlyTransport()

    with pytest.raises(_CapturedRequest):
        ArbiterExpert(transport).analyze(ctx)

    assert len(transport.calls) == 1 and transport.calls[0]["tag"] == "arbiter"
    system, user = (message["content"] for message in transport.calls[0]["messages"])
    assert "- max=1.0, high=0.95, medium=0.7, low=0.4, none=0" in system
    assert "gatekeeper=Medium, decoder=High, verifier=Max" in user
    assert "순서: Max > High > Medium > Low > None" in user
    assert "Verifier 0.95=high" not in user


def _verified(title: str, label: str) -> dict:
    return {"verification_result": {"is_relevant": True, "novel_identity": {"official_title": title, "confidence": label}}}


@pytest.mark.parametrize(
    "label, verified_score, other_score",
    [("High", 0.9, 0.4), ("Max", 0.9, 0.4), (" high ", 0.9, 0.4), ("Medium", 0.7, 0.4), ("Low", 0.4, 0.3)],
)
def test_verifier_suspected_titles_follow_capitalized_labels(label, verified_score, other_score):
    # Verifier는 High·Max를 대문자로 낸다. 예전 소문자 비교는 이를 Low처럼 처리해 확인된 제목의 점수를
    # 0.1 깎고, 다른 작품 후보도 Low 기준으로만 낮췄다.
    ctx = _context(81003)
    ctx.suspected_titles = [{"title": "아카데미에서 살아남기", "confidence": 0.5}, {"title": "다른 작품", "confidence": 0.6}]
    VerifierExpert(llm_client=None)._update_suspected_titles(_verified("아카데미에서 살아남기", label), ctx)
    scores = {item["title"]: item["confidence"] for item in ctx.suspected_titles}
    assert scores["아카데미에서 살아남기"] == pytest.approx(verified_score)
    assert scores["다른 작품"] == pytest.approx(other_score)


@pytest.mark.parametrize("label, expected", [("Max", 0.9), ("High", 0.9), ("Medium", 0.7), ("Low", 0.7)])
def test_verifier_adds_newly_verified_title_by_label(label, expected):
    ctx = _context(81004)
    ctx.suspected_titles = [{"title": "다른 작품", "confidence": 0.6}]
    VerifierExpert(llm_client=None)._update_suspected_titles(_verified("아카데미에서 살아남기", label), ctx)
    added = next(item for item in ctx.suspected_titles if item["title"] == "아카데미에서 살아남기")
    assert added["confidence"] == pytest.approx(expected)
    assert added["status"] == "verified"


# ── 3단계: confidence 하나에 섞여 있던 판단 등급·근거 종류·공개 여부를 나눠 기록 ──

from llm_batch.agentic_pipeline import AgenticPipeline  # noqa: E402
from llm_batch.domain.models import DetectedTitle, PickvelIdentity  # noqa: E402
from llm_batch.experts.deliberation import EvidenceScorer  # noqa: E402
from llm_batch.promotion_gate import (  # noqa: E402
    EvidenceRecord,
    GroundingState,
    PromotionDecision,
    ScopeState,
    apply_publish_contract,
    evaluate_publish_contract,
    publication_status_for_decision,
)


@pytest.mark.parametrize(
    "status, publish_allowed, preserved, expected",
    [
        ("publish", True, False, "published"),
        ("candidate_only", False, True, "candidate_held"),
        ("hold", False, True, "candidate_held"),
        ("reject", False, False, "rejected"),
    ],
)
def test_publication_status_follows_gate_decision(status, publish_allowed, preserved, expected):
    decision = PromotionDecision(status=status, publish_allowed=publish_allowed, candidate_preserved=preserved)
    assert publication_status_for_decision(decision) == expected


def _publish_state(**overrides) -> GroundingState:
    values = dict(
        post_id=81101,
        candidate_title="잘생기면 편해지는 인방 생활",
        candidate_url="https://novelpia.com/novel/384016",
        source="confidence_meaning_test",
        official_title_exists=True,
        row_discusses_work_as_work=True,
        title_resolution_state="resolved",
        work_resolution="resolved",
        discussion_type="review",
        scope=ScopeState(scope_kind="current_work", confidence="high", direct_bridge_sources=["direct_body_alias"]),
    )
    values.update(overrides)
    return GroundingState(**values)


_ALIAS_EVIDENCE = [
    EvidenceRecord(
        kind="alias_bridge",
        strength="strong",
        source_path_or_snippet="잘생기면 편해지는 인방 생활",
        supports_publish=True,
        reason_code="alias_bridge",
        candidate_title="잘생기면 편해지는 인방 생활",
    )
]


@pytest.mark.parametrize(
    "state_overrides, evidence, expected",
    [
        ({}, _ALIAS_EVIDENCE, "published"),
        ({"row_discusses_work_as_work": False, "discussion_type": "community_banter"}, [], "candidate_held"),
        ({"candidate_title": "", "candidate_url": ""}, [], "rejected"),
    ],
)
def test_publish_contract_writes_publication_status(state_overrides, evidence, expected):
    # 공개 계약이 제목을 쓰거나 지울 때 공개 여부도 함께 남긴다. confidence 값은 건드리지 않는다.
    contract = evaluate_publish_contract(_publish_state(**state_overrides), evidence)
    identity = {"novel_identity": {"official_title": contract.state.candidate_title, "confidence": "High"}}
    apply_publish_contract(identity, contract)
    assert identity["publication_status"] == expected
    assert identity["novel_identity"]["confidence"] == "High"
    assert bool(identity["novel_identity"]["official_title"]) is (expected == "published")


def _meaning(contract_identity, *, judged_pair=None, candidates=(), preserved=None, flags=None, native=None):
    pipeline = object.__new__(AgenticPipeline)
    ctx = _context(81102)
    if native is not None:
        ctx._source_native_official_detail_identity = native
    if judged_pair is None:
        novel = contract_identity["novel_identity"]
        judged_pair = (
            novel.get("official_title") or contract_identity.get("blocked_official_title") or "",
            novel.get("heretic_url") or contract_identity.get("blocked_official_title_url") or "",
        )
    return pipeline._confidence_meaning_fields(
        ctx=ctx,
        contract_identity=contract_identity,
        judged_pair=judged_pair,
        candidates=list(candidates),
        preserved_sources=preserved,
        consistency_flags=flags,
    )


def test_meaning_fields_for_published_title():
    fields = _meaning(
        {"novel_identity": {"official_title": "괴담 호텔 탈출기", "confidence": "High"}, "publication_status": "published"},
        candidates=[None, DetectedTitle(official_title="괴담 호텔 탈출기", confidence="High", source_tier="official_detail")],
    )
    assert fields == {"publication_status": "published", "identity_confidence": "High", "evidence_tier": "official_detail"}


def test_meaning_fields_keep_pre_gate_label_for_held_candidate():
    # 공개 게이트가 막아도 판단 등급은 남는다. 예전에는 novel_identity가 비면서 이 값이 사라졌다.
    fields = _meaning(
        {
            "novel_identity": {"official_title": None, "confidence": "Medium"},
            "blocked_official_title": "망겜의 힐러",
            "publication_status": "candidate_held",
        },
        preserved=[
            {"official_title": "망겜 힐러", "source_tier": "llm_only"},
            {"title": "망겜의 힐러", "confidence": "High", "source_tier": "community"},
        ],
    )
    assert fields == {"publication_status": "candidate_held", "identity_confidence": "Medium", "evidence_tier": "community"}


def test_meaning_fields_use_the_reselected_candidate_label():
    url = "https://novelpia.com/novel/1002"
    fields = _meaning(
        {
            "novel_identity": {"official_title": None, "confidence": "High"},
            "blocked_official_title": "보류된 작품",
            "blocked_official_title_url": url,
            "publication_status": "candidate_held",
        },
        judged_pair=("다른 작품", "https://novelpia.com/novel/1001"),
        preserved=[{"title": "보류된 작품", "url": url, "confidence": "Low", "source_tier": "official_detail"}],
    )
    assert fields == {"publication_status": "candidate_held", "identity_confidence": "Low", "evidence_tier": "official_detail"}


def test_meaning_fields_held_title_without_bound_judgment_has_no_label():
    fields = _meaning(
        {
            "novel_identity": {"official_title": None, "confidence": "None"},
            "blocked_official_title": "보류된 작품",
            "publication_status": "candidate_held",
        },
        judged_pair=("", ""),
    )
    assert fields == {"publication_status": "candidate_held", "identity_confidence": None, "evidence_tier": "unknown"}


@pytest.mark.parametrize("has_matching_source", [True, False])
def test_meaning_fields_do_not_mix_provenance_between_same_title_urls(has_matching_source):
    title = "같은 이름"
    different_url = "https://novelpia.com/novel/1001"
    selected_url = "https://novelpia.com/novel/1002"
    candidates = [DetectedTitle(
        official_title=title, heretic_url=different_url, confidence="Max", source_tier="official_detail",
    )]
    if has_matching_source:
        candidates.append(DetectedTitle(
            official_title=title, heretic_url=selected_url + "/", confidence="Medium", source_tier="official_search",
        ))
    fields = _meaning(
        {
            "novel_identity": {"official_title": title, "heretic_url": selected_url, "confidence": "Max"},
            "publication_status": "published",
        },
        judged_pair=(title, different_url),
        candidates=candidates,
        flags=["source_native_official_detail_precedence"],
        native={"title": title, "url": different_url},
    )
    assert fields == {
        "publication_status": "published",
        "identity_confidence": "Medium" if has_matching_source else None,
        "evidence_tier": "official_search" if has_matching_source else "unknown",
    }


def test_meaning_fields_move_post_url_max_to_evidence_tier():
    # 게시글 속 공식 URL로 확정할 때 붙던 Max는 근거 종류다. 판단 등급은 High로 접는다.
    fields = _meaning(
        {"novel_identity": {"official_title": "빌어먹을 환생", "confidence": "Max"}, "publication_status": "published"},
        candidates=[DetectedTitle(official_title="빌어먹을 환생", confidence="Max", source_tier="official_detail")],
        flags=["source_native_official_detail_precedence"],
        native={"title": "빌어먹을 환생", "url": "https://series.naver.com/novel/detail.series?productNo=5935188"},
    )
    assert fields["identity_confidence"] == "High"
    assert fields["evidence_tier"] == "post_official_url"


def test_meaning_fields_without_subject_or_known_tier():
    no_subject = _meaning(
        {"novel_identity": {"official_title": None, "confidence": "Low"}, "publication_status": "candidate_held"},
        preserved=[{"official_title": "후보", "source_tier": "community"}],
    )
    assert no_subject == {"publication_status": "candidate_held", "identity_confidence": None, "evidence_tier": "none"}
    unknown = _meaning(
        {"novel_identity": {"official_title": "후보", "confidence": "Low"}, "publication_status": "published"},
        preserved=[{"official_title": "후보", "source_tier": "web"}],
    )
    assert unknown["evidence_tier"] == "unknown"
    assert unknown["identity_confidence"] == "Low"


def test_identity_model_accepts_split_fields_but_not_max_judgment():
    identity = PickvelIdentity(
        is_relevant=True, identity_confidence="High", evidence_tier="post_official_url", publication_status="published"
    )
    assert identity.model_dump()["publication_status"] == "published"
    with pytest.raises(ValueError):
        PickvelIdentity(is_relevant=True, identity_confidence="Max")


def test_evidence_score_band_replaces_probability_name():
    result = EvidenceScorer.compute(_context(81103))
    assert result["evidence_score_band"] == result["relevance_probability"]
    text = EvidenceScorer.format_for_prompt(result)
    assert f"점수 구간: {result['evidence_score_band']}" in text
    assert "확률" not in text
    assert EvidenceScorer.score_band({"relevance_probability": "low"}) == "low"
