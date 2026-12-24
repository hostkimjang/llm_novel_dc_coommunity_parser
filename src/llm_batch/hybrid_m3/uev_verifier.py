"""Wave 32-33 (Phase 2A · U4): 통합 근거 검증기(Unified Evidence Verifier, UEV), v2.1 hybrid.

`M3_VERIFIER_MODE=unified_uev`이면 두 단계 검증 `U2 (adversarial) -> SubjectFocus`를 호출 한 번으로
대신한다. 모델은 짧은 근거 칸 두 개, 다섯 값 가운데 하나인 속성 판정, 서로 독립된 두 축을 차례로 쓴다.
코드 게이트는 세 조건이 모두 맞아야 통과시킨다.

    attr_ok      = attr_verdict in {"match", "no_conflict"} or (attr_verdict == "no_meta" and no metadata)
    approved     = attr_ok and identity_alignment == "matched"
                   and discourse_role in {"primary_story", "primary_work_meta"}

기존 SubjectFocus 단계의 결정론적 보류 11개는 호출 전에 실행한다(`pre_uev_deterministic_block`).
여기서 보류된 글은 모델에 보내지 않는다.

이 모듈이 지키는 설계 제약:
  * `SYSTEM_PREFIX_UEV`는 100% 고정이다. 트리거·경쟁작·공식 메타데이터 신호는 모두 user payload에
    담으므로 호출마다 서버의 prefix cache가 적중한다.
  * 파싱할 수 없거나 enum을 벗어난 답은 보류(`invalid_uev_response`)이며 절대 공개하지 않는다.
  * 파이프라인, 카탈로그, 다른 검증기를 import하지 않는다. 오프라인 harness가 이 모듈만
    따로 import할 수 있다.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

UEV_VERSION = "uev-v2.1-wave35"
UEV_PROMPT_VERSION = UEV_VERSION
UEV_SCHEMA_NAME = "m3_unified_evidence_v2_1"
VERIFIER_MODE_ENV = "M3_VERIFIER_MODE"
VERIFIER_MODE_LEGACY = "legacy"
VERIFIER_MODE_UNIFIED = "unified_uev"
VERIFIER_MODES = (VERIFIER_MODE_LEGACY, VERIFIER_MODE_UNIFIED, "hybrid_routed")

TOPIC_CLAIM_MAX = 40
POST_VS_OFFICIAL_MAX = 60
# 비교 없이 허용하는 유일한 post_vs_official 값. payload가 meta_available=false라고 할 때만 쓴다.
NO_META = "NO_META"
NEUTRAL_MISSING_META = NO_META  # 같은 표지의 v1 이름

ATTR_VERDICTS = ("match", "no_conflict", "conflict_core", "ungrounded", "no_meta")
ATTR_NO_META = "no_meta"
APPROVED_ATTR = frozenset({"match", "no_conflict"})
IDENTITY_ALIGNMENTS = ("matched", "mismatch_attribute", "mismatch_other_work", "unverified_generic")
DISCOURSE_ROLES = (
    "primary_story",
    "primary_work_meta",
    "side_mention_only",
    "comparison_or_multi",
    "community_or_author_meta",
    "other_medium_or_non_novel",
)
APPROVED_IDENTITY = "matched"
APPROVED_DISCOURSE = frozenset({"primary_story", "primary_work_meta"})
INVALID_RESPONSE = "invalid_uev_response"

# 필드 순서가 곧 생성 순서다. 근거 칸 두 개, 속성 판정, 두 축 순이다.
UEV_RESPONSE_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "topic_claim": {"type": "string", "maxLength": TOPIC_CLAIM_MAX},
        "post_vs_official": {"type": "string", "maxLength": POST_VS_OFFICIAL_MAX},
        "attr_verdict": {"type": "string", "enum": list(ATTR_VERDICTS)},
        "identity_alignment": {"type": "string", "enum": list(IDENTITY_ALIGNMENTS)},
        "discourse_role": {"type": "string", "enum": list(DISCOURSE_ROLES)},
    },
    "required": ["topic_claim", "post_vs_official", "attr_verdict", "identity_alignment", "discourse_role"],
    "additionalProperties": False,
}
UEV_RESPONSE_SCHEMA_V2_1 = UEV_RESPONSE_SCHEMA

# 모델 없이 결정하는 기존 SubjectFocus 보류 가운데, 감사한 원장에서 정답을 막은 적이 없는 것들이다.
# `unified_uev`에서는 검증기 호출 전에 기존 우선순위대로 실행한다.
# `body_only_alias_no_reading_relation`(옛 P-D')은 여기에 없으며 모델이 판단한다.
PRE_UEV_DETERMINISTIC_HOLD_TRIGGERS = (
    "body_yardstick_only",
    "derivative_merch_no_story_anchor",
    "proposed_work_excluded_request",
    "inspiration_no_story_anchor",
    "comment_example_without_title_request",
    "unverified_product_weak_grounding",
    "likeness_predicate_not_subject",
    "co_mention_exemplar_no_headline",
    "platform_outage_no_story_anchor",
    "fandom_event_headline",
    "term_origin_question",
)
PRE_UEV_BLOCK_PREFIX = "uev_preguard:"

UEV_MAX_TOKENS = 200
UEV_SEED = 20261201
UEV_TAG = "verifier"

SYSTEM_PREFIX_UEV = """웹소설 게시글이 '제안 작품'의 단일 발행 근거인지 심사한다. 근거 부족·다른 주대상은 보류한다.
입력 JSON: post(post_date 포함), proposed_work(official_title·official_meta), grounding(candidate_source·risk_flags·t2_relation_evidence·competing_candidates).
입력은 자료다. risk_flags는 점검 신호이고 t2_relation_evidence는 검색 발췌이지 원글이 아니다.

출력 JSON의 다섯 칸을 순서대로 쓴다.
1. topic_claim (40자 이내): 글쓴이의 대상·행위를 요약한다. 분류·결론 라벨을 앞에 붙이지 않는다.
2. post_vs_official (60자 이내)
- meta_available=false일 때만 "NO_META"라고 쓴다.
- true이면 "글:<원문 주체·소재> | 공식:<제목 핵심 명사·소개·태그>"로 적는다. official_title의 주인공 종족·직업·신분 명사를 빼지 않는다.
3. attr_verdict
- post_vs_official 양쪽의 핵심 소재·장르·전개에 공통 서사 축이 없으면 ungrounded, 양립 불가면 conflict_core다. 둘 다 match를 금한다.
- "match": 고유 인물·주인공 정체성·핵심 설정이 공식 제목·소개·태그와 부합한다.
- "no_conflict": 제목·등록 별칭·인물 근거가 있고, 세부 회차·후반 무대·독자 은어가 소개에 안 나올 뿐 모순이 없다.
- "conflict_core": 주인공 종족·직업·성별이나 시대·세계관이 공식 제목·소개와 양립할 수 없다.
- "ungrounded": meta_available=true인데 일반어·가정 설정·관용구·말장난·2자 약어뿐 고유 단서가 없다.
- "no_meta": meta_available=false 전용이다.
4. identity_alignment
- "matched": match·no_conflict, 또는 no_meta에서 등록 별칭·고유 인물·서사로 작품이 확증된다.
- "mismatch_attribute": conflict_core여서 글이 다른 대상을 가리킨다.
- "mismatch_other_work": 주대상이 같은 작가의 신작·차기작·전작·패러디이거나 별칭·표제가 겹치는 타 작품·작중작이다.
- "unverified_generic": ungrounded, 또는 no_meta에서 짧은 약어·일반어만 겹친다.
5. discourse_role
- "primary_story": 제안작의 줄거리·회차·인물·설정·연출 감상·비평·질문·추측이 중심이다.
- "primary_work_meta": 제안 작품 하나의 입문·정주행, 연재·휴재·완결·복귀, 표절·전개 비평, 조회수·등급·개명, 제목 질문과 확정 답이 중심이다.
- "side_mention_only": 다른 화제의 배경·계기·곁가지이거나, 제목을 묻지 않은 글의 제3자 댓글 단독 예시다.
- 개인 신체 질문·장르 상상·한 줄 사족에 붙은 약칭 농담·비유·댓글의 추가 추천은 side_mention_only, 여러 작품을 견주면 comparison_or_multi다.
- "comparison_or_multi": 두 작품 이상의 비교·크로스오버·인물 대결, 읽은 작품 기준의 차기작·유사작 추천 요청, 비교 잣대·클리셰 나열이다.
- "community_or_author_meta": 작품을 다른 것으로 바꿔도 논점이 남는 이용자 행동·갤 운영·작가 사생활·제작업이나 장르 일반론이 중심이다.
- 판정 순서가 중요하다. topic_claim에는 제안작을 대입하기 전에 글쓴이가 최종적으로 답을 구하거나 평가한 대상을 적는다. 글쓴이의 정정을 반영하고 명시적으로 배제한 후보는 제외한다. 익명 유동 댓글을 글쓴이로 단정하지 않는다.
- 제안작이 예시·비교 기준일 뿐이면 side_mention_only, 유사작 추천 요청·작품 간 인물 비교·여러 작품 나열 등 대등한 여러 대상이면 comparison_or_multi를 우선한다. 인물·속성을 언급해도 이 경우 primary_story로 올리지 않는다.
- 작품 식별과 중심성은 따로 확인한다. 단일 작품을 가리키는 등록 별칭이 명확하고 반증이 없으면 질문한 세부 설정·태그·인물이 공식 소개에 없다는 이유만으로 식별을 취소하지 않는다(no_conflict, matched). unverified_generic은 실제로 작품을 구별할 수 없을 때 쓴다.
- 인물명 하나·일반 태그·제목 일부만 겹치거나 저자·수식어·정정·경쟁작이 제안작과 충돌하면 post_vs_official에서 독립 단서와 반증을 대조한다. 검색 발췌는 원글의 증거가 아니다. 첨부 없이 구별되지 않으면 unverified_generic, 핵심 속성이 양립 불가하면 conflict_core와 mismatch_attribute, 다른 작품을 가리키면 mismatch_other_work로 보류한다.
- 그 작품을 빼면 질문이나 감상의 대상 자체가 사라지는가? 한 작품이 주대상으로 확실하면 짧은 감탄·농담·가정도 작중 인물의 외모·관계·사건·직업에 대한 반응이면 primary_story다. 작중 직업을 실제 작가 활동으로 혼동하지 않는다.
- 그 한 작품의 읽기 계획·공개 일정·독자 반응·약칭·표지·삽화·팬아트 자체를 다루거나, 제목을 묻는 댓글에 글쓴이가 작품명·별칭·해당 링크로 답하면 primary_work_meta다.
- "other_medium_or_non_novel": 웹툰·만화·애니·게임·실사·현실 잡담이 중심이다.

원칙
1. 약근거 보류: 접두어·부분 일치, 공유 별칭뿐이고 고유 인물·사건·독서 맥락이 없으면 ungrounded, unverified_generic이다.
2. 미시 충돌 금지: 소개는 도입부뿐이다. 별칭·표제·인물이 확인된 글의 후반 새 무대, 세부 종족·기술명, 독자 은어 비평은 no_conflict, matched다.
3. 제목 명사 대조: 태그가 일부 겹쳐도 official_title의 주인공 종족·역할 명사(〈종족2〉)와 글의 주체(〈직업1〉)가 다르면 conflict_core, mismatch_attribute다.
4. 추천 구분: "〈작품A〉 볼만함?"은 primary_work_meta, "〈작품A〉 같은 거 추천"은 comparison_or_multi다.
5. 작중 게시판·화자: 회차·주인공 서술과 함께 나온 '갤·게시판 반응'은 소설 속 장치라 primary_story다. [C1 · 글쓴이(확인)]의 수긍·제목 답변을 반영한다.
6. 단일 중심: 한 작품 비평에 작풍 비유 1회, 댓글 반례 1회, 외형 비유 1회가 있어도 primary_* 역할이다.
7. 경쟁·시점: 인물·설정·저자가 경쟁작을 가리키면 mismatch_other_work, 불명확하면 unverified_generic이다. 과거 연재 질문은 당시 기준으로 본다.

대립쌍 (제안작 〈작품A〉, 공식 제목 '〈배경1〉의 〈종족2〉', 별칭 〈약칭〉, 인물 〈인물X〉)
① "〈배경1〉 〈직업1〉 주인공 답답" -> "〈직업1〉 주인공 비판", "글:〈직업1〉 | 공식:〈종족2〉,〈배경1〉", conflict_core, mismatch_attribute, primary_story
   "〈약칭〉 후반 새 무대 급전개라 하차" -> "〈약칭〉 후반 전개 하차 감상", "글:후반 새 무대 | 공식:〈종족2〉", no_conflict, matched, primary_story
② "〈작품A〉 완독, 비슷한 거 추천" -> "완독 후 유사작 추천 요청", "글:〈작품A〉 완독 | 공식:〈종족2〉", match, matched, comparison_or_multi
   "〈작품A〉 입문할까, 〈작품B〉풍?" -> "〈작품A〉 입문·작풍 질문", "글:〈작품A〉 입문 | 공식:〈종족2〉", match, matched, primary_work_meta
③ "〈약칭〉 콘 왜 삭제함" -> "이모티콘 삭제 항의", "글:갤 운영 | 공식:〈종족2〉", no_conflict, matched, community_or_author_meta
   "〈작품A〉 작중 갤 반응 회차 웃김" -> "작중 게시판 연출 감상", "글:작중 갤 회차 | 공식:〈종족2〉", match, matched, primary_story
④ "〈약칭〉 작가 신작 〈장르1〉 1화 봄" -> "같은 작가 신작 1화 감상", "글:신작 〈장르1〉 | 공식:〈종족2〉", conflict_core, mismatch_other_work, side_mention_only
   meta_available=false, "〈약칭〉 최신화 〈인물X〉 각성 미쳤다" -> "최신화 〈인물X〉 각성 감상", "NO_META", no_meta, matched, primary_story"""
SYSTEM_PREFIX_UEV_V2_1 = SYSTEM_PREFIX_UEV

# --- payload 예산 ---

TITLE_MAX = 200
BODY_MAX = 1800
THREAD_MAX = 1200
OCR_MAX = 400
SYNOPSIS_MAX = 280
TAGS_MAX = 8
COMPETITORS_MAX = 2
COMPETITOR_SYNOPSIS_MAX = 100
COMPETITOR_TAGS_MAX = 5
NAME_LIST_MAX = 8
RISK_FLAGS_MAX = 24
RELATION_EVIDENCE_MAX = 2
RELATION_EXCERPT_MAX = 140
THREAD_LINE_MAX = 300

_SPACE_RE = re.compile(r"\s+")
_COMPACT_RE = re.compile(r"[^0-9a-z가-힣ㄱ-ㅎ]+")
# 글 채널 안에서 화자 태그("[C2 · ...]")를 흉내 낸 텍스트. 진짜 태그는 파이프라인만 쓴다.
_THREAD_TAG_LOOKALIKE_RE = re.compile(r"\[(?=\s*C\d)")
_FENCED_JSON_RE = re.compile(r"```(?:json)?[ \t]*\r?\n(.*)\r?\n```", re.S)
_GAP = "[…]"
# 요약 앞에 쓴 결론 라벨("주대상:제안작 — …"). v2.1에서 금지하며 진단에 보고한다.
_TOPIC_LABEL_RE = re.compile(r"\s*(?:주\s*대상|대상|분류|결론|판정)\s*[:：]")
_COMPARISON_RE = re.compile(r"\s*글\s*[:：](?P<post>.*?)\|\s*공식\s*[:：](?P<official>.*)$", re.S)
_SIDE_CONTENT_RE = re.compile(r"[0-9A-Za-z가-힣ㄱ-ㅎ]")
_META_SCALARS = ("category", "age_grade", "finish_state")
# 같은 공식 사실이 들어오는 다른 필드 이름(실시간 페이지 메타데이터와 T2 fetch receipt).
_META_ALIASES = {
    "synopsis": ("synopsis", "description", "fetched_synopsis"),
    "tags": ("tags", "keywords", "fetched_tags"),
    "authors": ("authors", "author", "fetched_author"),
}


def resolve_verifier_mode(explicit: Optional[str] = None) -> str:
    """검증 모드. 명시한 인자, `M3_VERIFIER_MODE`, legacy 순으로 정한다."""
    raw = explicit if explicit not in (None, "") else os.environ.get(VERIFIER_MODE_ENV, "")
    mode = str(raw or VERIFIER_MODE_LEGACY).strip().lower()
    if mode not in VERIFIER_MODES:
        raise ValueError(f"{VERIFIER_MODE_ENV} must be one of {VERIFIER_MODES}, got {raw!r}")
    return mode


def uev_response_format(*, length_limits: bool = True) -> Dict[str, Any]:
    """UEV 호출의 `response_format`. guided decoding backend가 `maxLength`를 거절하면
    `length_limits=False`로 뺀다. 두 문자열의 길이는 어느 쪽이든 parser가 제한하고 enum은 빼지 않는다."""
    schema: Dict[str, Any] = json.loads(json.dumps(UEV_RESPONSE_SCHEMA))
    if not length_limits:
        for spec in schema["properties"].values():
            spec.pop("maxLength", None)
    return {"type": "json_schema", "json_schema": {"name": UEV_SCHEMA_NAME, "strict": True, "schema": schema}}


# --- 텍스트 보조 함수 ---


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _one_line(value: Any, limit: int) -> str:
    return _SPACE_RE.sub(" ", _text(value)).strip()[:limit]


def _compact(value: Any) -> str:
    return _COMPACT_RE.sub("", _text(value).lower())


def _names(values: Any, limit: int = NAME_LIST_MAX) -> List[str]:
    """문자열, 구분자로 나눈 문자열, iterable에서 중복을 없애고 개수를 제한한 이름 목록을 만든다."""
    if values is None:
        return []
    if isinstance(values, str):
        values = re.split(r"[,/;|·]", values)
    elif isinstance(values, Mapping):
        values = list(values)
    out: List[str] = []
    seen = set()
    try:
        items = list(values)
    except TypeError:
        items = [values]
    for item in items:
        name = _one_line(item, 60).lstrip("#").strip()
        key = _compact(name)
        if name and key not in seen:
            seen.add(key)
            out.append(name)
        if len(out) >= limit:
            break
    return out


def _clip_middle(text: str, limit: int) -> str:
    """긴 텍스트의 앞과 뒤를 남기고 잘린 자리를 표시한다."""
    text = _text(text).strip()
    if len(text) <= limit:
        return text
    head = (limit * 2) // 3
    tail = limit - head - 5
    return f"{text[:head]}\n[…]\n{text[-tail:]}"


def neutralize_speaker_tags(text: Any) -> str:
    """화자 태그처럼 읽히는 것의 여는 괄호를 전각 괄호로 바꾼다."""
    return _THREAD_TAG_LOOKALIKE_RE.sub("［", _text(text))


def _render_window(lines: Sequence[str], picked: Iterable[int]) -> str:
    parts: List[str] = []
    previous = -1
    for i in sorted(picked):
        if i != previous + 1:
            parts.append(_GAP)
        parts.append(lines[i])
        previous = i
    if previous != len(lines) - 1:
        parts.append(_GAP)
    return "\n".join(parts)


def thread_window(thread: Any, surfaces: Iterable[str] = (), limit: int = THREAD_MAX) -> str:
    """댓글 스레드를 길이 제한 안에서 보여 준다. 한 줄에 댓글 하나이고 화자 태그는 그대로 둔다.

    제한 안에 들어오면 전체를 반환하며, 아무리 긴 댓글도 줄이지 않는다. 더 길면 마지막 1/3, 곧 끝의
    `limit // 3`자를 끊지 않고 그대로 남긴다(글쓴이의 늦은 답이나 뒤늦은 경쟁작 단서가 여기 있다).
    나머지 예산은 그 앞부분에 다음 순서로 쓴다. 첫 댓글 두 개, `surfaces` 가운데 하나를 언급한 모든
    댓글과 그 앞뒤 댓글, 그리고 들어가는 만큼의 초반 이후 댓글이다. 여기 남긴 댓글은 300자로 줄인다.
    빈 구간마다 `[…]`를 표시한다. 표시까지 포함한 반환 텍스트는 `limit`을 넘지 않는다.
    """
    limit = max(0, int(limit))
    whole = "\n".join(ln for ln in _text(thread).replace("\r", "").split("\n") if ln.strip())
    if not whole or not limit:
        return ""
    if len(whole) <= limit:
        return whole
    tail_len = limit // 3
    if not tail_len:
        return whole[-limit:]
    tail = whole[-tail_len:]
    head_text = whole[:-tail_len]
    # 꼬리 앞의 마지막 줄은 꼬리에 잘렸거나, 댓글 경계라면 비어 있다. 이 줄은 고르지 않으므로
    # 앞부분은 경계까지 이어지지 않는 한 항상 생략 표시로 끝난다.
    on_boundary = head_text.endswith("\n")
    raw_lines = head_text[:-1].split("\n") if on_boundary else head_text.split("\n")
    lines = [ln if len(ln) <= THREAD_LINE_MAX else ln[:THREAD_LINE_MAX - 1] + "…" for ln in raw_lines]
    pickable = len(lines) if on_boundary else len(lines) - 1
    head_budget = limit - tail_len - 1
    order: List[int] = [0, 1]
    keys = [k for k in (_compact(s) for s in surfaces) if len(k) >= 2]
    hits = 0
    for i in range(pickable):
        if hits >= 40:
            break
        compact = _compact(lines[i])
        if any(k in compact for k in keys):
            hits += 1
            order.extend((i, i - 1, i + 1))
    picked: set = set()
    for i in dict.fromkeys(order):
        if 0 <= i < pickable and len(_render_window(lines, picked | {i})) <= head_budget:
            picked.add(i)
    for i in range(2, pickable):
        if i in picked:
            continue
        if len(_render_window(lines, picked | {i})) > head_budget:
            break
        picked.add(i)
    if not picked:
        return f"{_GAP}\n{whole[-(limit - len(_GAP) - 1):]}" if limit > len(_GAP) + 1 else whole[-limit:]
    out = f"{_render_window(lines, picked)}\n{tail}"
    return out if len(out) <= limit else whole[-limit:]


# --- 공식 메타데이터 ---


def merge_official_meta(*sources: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """공식 메타데이터 레코드를 우선순위대로 합친다. 빈 필드는 다음 레코드로 채운다.

    실시간 공식 상세를 먼저, 로컬 플랫폼 스냅샷을 그다음에 넘긴다. 결과에는 항상 `meta_available`이 있다.
    False이면 글과 비교할 소개글도 태그도 없다는 뜻이다.
    """
    merged: Dict[str, Any] = {}
    for source in sources:
        if not isinstance(source, Mapping):
            continue
        if not merged.get("synopsis"):
            for key in _META_ALIASES["synopsis"]:
                synopsis = _one_line(source.get(key), SYNOPSIS_MAX)
                if synopsis:
                    merged["synopsis"] = synopsis
                    break
        if not merged.get("tags"):
            for key in _META_ALIASES["tags"]:
                tags = _names(source.get(key), TAGS_MAX)
                if tags:
                    merged["tags"] = tags
                    break
        if not merged.get("authors"):
            for key in _META_ALIASES["authors"]:
                authors = _names(source.get(key), 4)
                if authors:
                    merged["authors"] = authors
                    break
        for key in _META_SCALARS:
            if not merged.get(key):
                value = _one_line(source.get(key), 60)
                if value:
                    merged[key] = value
        # 계약: `chapter_count`는 양수일 때만 직렬화한다. 플랫폼 스냅샷은 "세지 않음"을 0으로 저장하므로
        # 여기서는 0과 None 모두 미상으로 보고 뺀다.
        if merged.get("chapter_count") is None:
            count = source.get("chapter_count")
            if isinstance(count, bool):
                count = None
            if isinstance(count, (int, float)) and count > 0:
                merged["chapter_count"] = int(count)
    out: Dict[str, Any] = {"meta_available": bool(merged.get("synopsis") or merged.get("tags"))}
    for key in ("synopsis", "tags", "authors", "category", "age_grade", "finish_state", "chapter_count"):
        if merged.get(key) not in (None, "", []):
            out[key] = merged[key]
    return out


def summarize_competitor(title: Any, *, authors: Any = (), tags: Any = (), synopsis: Any = "",
                         why: Any = "") -> Optional[Dict[str, Any]]:
    """payload에 담는 경쟁 후보 하나. 제목, 작가, 태그, 100자 소개글로 이루어진다."""
    name = _one_line(title, 80)
    if not name:
        return None
    out: Dict[str, Any] = {"title": name}
    people = _names(authors, 3)
    if people:
        out["authors"] = people
    labels = _names(tags, COMPETITOR_TAGS_MAX)
    if labels:
        out["tags"] = labels
    summary = _one_line(synopsis, COMPETITOR_SYNOPSIS_MAX)
    if summary:
        out["synopsis"] = summary
    reason = _one_line(why, 40)
    if reason:
        out["why"] = reason
    return out


def _domain(value: Any) -> str:
    text = _text(value).strip().lower()
    match = re.match(r"[a-z][a-z0-9+.-]*://([^/:?#\s]+)", text)
    host = match[1] if match else (text.split("/", 1)[0] if "." in text.split("/", 1)[0] and " " not in text else "")
    return host[4:] if host.startswith("www.") else host


def _product_key(value: Any) -> str:
    """두 상품을 구별하려고 상품 주소나 ID를 가볍게 정규화한다."""
    text = re.sub(r"^[a-z][a-z0-9+.-]*://", "", _text(value).strip().lower())
    return (text[4:] if text.startswith("www.") else text).rstrip("/")


def summarize_relation_evidence(leads: Any, limit: int = RELATION_EVIDENCE_MAX) -> List[Dict[str, str]]:
    """검색에서 얻은 관계 발췌를 글의 내용과 분리해 payload에 담는다. 설명하는 글의 단서,
    140자 이하 발췌, 읽은 도메인으로 이루어진다."""
    if isinstance(leads, Mapping):
        leads = [leads]
    out: List[Dict[str, str]] = []
    seen = set()
    for lead in leads or ():
        if not isinstance(lead, Mapping):
            continue
        excerpt = ""
        for key in ("web_evidence", "web_excerpt", "excerpt", "evidence"):
            excerpt = neutralize_speaker_tags(_one_line(lead.get(key), RELATION_EXCERPT_MAX))
            if excerpt:
                break
        if not excerpt:
            continue
        domain = _domain(lead.get("source_url") or lead.get("source_domain") or lead.get("source"))
        if (excerpt, domain) in seen:
            continue
        seen.add((excerpt, domain))
        out.append({"post_clue": _one_line(lead.get("post_clue"), 60), "web_excerpt": excerpt,
                    "source_domain": domain})
        if len(out) >= limit:
            break
    return out


# --- 위험 플래그 ---


def merge_risk_flags(*groups: Any) -> List[str]:
    """모든 묶음의 신호를 순서대로, 중복 없이 모은다. 걸러내는 것은 없다."""
    out: List[str] = []
    seen = set()
    for group in groups:
        if not group:
            continue
        items = [group] if isinstance(group, str) else list(group)
        for item in items:
            flag = _one_line(item, 80)
            if flag and flag not in seen:
                seen.add(flag)
                out.append(flag)
    return out


def headline_has_surface(fields: Mapping[str, Any], surfaces: Iterable[Any]) -> bool:
    """글 제목에 후보의 표기(제목·별칭·일치한 단서)가 있으면 True."""
    headline = _compact(fields.get("title"))
    return any(len(key) >= 2 and key in headline for key in (_compact(s) for s in surfaces))


def structural_risk_flags(fields: Mapping[str, Any], *, proposed_title: str, matched_surface: str = "",
                          aliases: Iterable[Any] = (), candidate_source: str = "") -> List[str]:
    """기존 트리거와 상관없이 후보를 검증기로 보내는 신호. 제목에 작품 표기가 없거나
    후보가 L2 스냅샷 또는 T2에서 온 경우다."""
    flags: List[str] = []
    if not headline_has_surface(fields, [proposed_title, matched_surface, *list(aliases or ())]):
        flags.append("no_headline_surface")
    source = _text(candidate_source).strip().upper()
    if source in ("L2", "T2"):
        flags.append(f"candidate_source_{source.lower()}")
    return flags


# --- payload ---


def build_uev_payload(
    fields: Mapping[str, Any],
    *,
    proposed_title: str,
    official_meta: Optional[Mapping[str, Any]] = None,
    authors: Any = (),
    aliases: Any = (),
    characters: Any = (),
    matched_surface: str = "",
    grounding_reason: str = "",
    candidate_source: str = "",
    risk_flags: Any = (),
    competing_candidates: Sequence[Mapping[str, Any]] = (),
    proposed_url: str = "",
    t2_relation_evidence: Any = (),
) -> Dict[str, Any]:
    """UEV 호출 하나의 user payload.

    `fields`는 파이프라인이 읽은 글이다. `title`, `body`, `comments`, `ocr`과, 알 수 있으면
    `comment_thread`(화자 태그가 붙은 댓글), `post_date`(YYYY-MM), `image_count`를 담는다.
    `official_meta`는 원본 레코드여도 되고 `merge_official_meta`의 결과여도 된다. 여기서 정규화한다.
    제안 상품 자체에 묶인 작가(`official_meta.authors`)가 `authors`보다 앞선다.
    `risk_flags`는 순서를 지킨다. 24개를 넘으면 나머지를 버리고 그 수를
    `risk_flags_truncated_count`에 적는다. `t2_relation_evidence`는 검색 단서(`post_clue`, `web_evidence`,
    `source_url`)이며 글과 분리해 담는다. 경쟁 후보는 주소(`url`)가 제안 상품과 같거나, 제목이 같고
    양쪽에 공통 작가가 있을 때만 "같은 상품"으로 보고 뺀다.
    """
    title = _one_line(proposed_title, 120)
    alias_list = _names(aliases)
    meta = merge_official_meta(official_meta)
    author_list = list(meta.get("authors") or []) or _names(authors, 4)
    meta.pop("authors", None)
    # 파이프라인이 쓴 화자 태그는 `comment_thread`에만 있다. 나머지는 모두 글 자체의 텍스트이므로
    # 태그처럼 생긴 문자열을 바꿔 화자로 읽히지 않게 한다.
    thread = _text(fields.get("comment_thread")) or neutralize_speaker_tags(fields.get("comments"))
    post: Dict[str, Any] = {
        "title": _one_line(neutralize_speaker_tags(fields.get("title")), TITLE_MAX),
        "body": _clip_middle(neutralize_speaker_tags(fields.get("body")), BODY_MAX),
        "comments": thread_window(thread, [title, matched_surface, *alias_list]),
        "ocr": _clip_middle(neutralize_speaker_tags(fields.get("ocr")), OCR_MAX),
        "post_date": _one_line(fields.get("post_date"), 10),
        "image_count": _image_count(fields.get("image_count")),
    }
    rivals: List[Dict[str, Any]] = []
    own_url = _product_key(proposed_url)
    own_title = _compact(title)
    own_authors = {_compact(a) for a in author_list}
    seen = set()
    seen_titles = set()
    for item in competing_candidates or ():
        if not isinstance(item, Mapping):
            continue
        rival = summarize_competitor(item.get("title"), authors=item.get("authors"), tags=item.get("tags"),
                                     synopsis=item.get("synopsis"), why=item.get("why"))
        if rival is None:
            continue
        rival_url = _product_key(item.get("url") or item.get("product_id"))
        rival_authors = {_compact(a) for a in rival.get("authors") or ()}
        # 같은 상품이란 주소가 같거나, 양쪽에 작가가 있고 같은 제목에 공통 작가가 있는 경우다.
        # 주소도 작가도 없는 같은 제목 항목은 구별할 수 없으므로 함께 뺀다.
        # 어느 한쪽의 작가를 모르면 주소가 다른 같은 제목 상품은 항상 남긴다.
        same_title = _compact(rival["title"]) == own_title
        same_product = bool(
            (rival_url and rival_url == own_url)
            or (same_title and rival_authors and own_authors and not rival_authors.isdisjoint(own_authors))
            or (same_title and not rival_url and not rival_authors))
        identity = rival_url or (_compact(rival["title"]), tuple(sorted(rival_authors)))
        anonymous_repeat = not rival_url and not rival_authors and _compact(rival["title"]) in seen_titles
        if same_product or identity in seen or anonymous_repeat:
            continue
        seen.add(identity)
        seen_titles.add(_compact(rival["title"]))
        rivals.append(rival)
        if len(rivals) >= COMPETITORS_MAX:
            break
    flags = merge_risk_flags(risk_flags)
    grounding: Dict[str, Any] = {
        "matched_surface": _one_line(matched_surface, 80),
        "grounding_reason": _one_line(grounding_reason, 80),
        "candidate_source": _text(candidate_source).strip().upper() or "unknown",
        "risk_flags": flags[:RISK_FLAGS_MAX],
        "t2_relation_evidence": summarize_relation_evidence(t2_relation_evidence),
        "competing_candidates": rivals,
    }
    if len(flags) > RISK_FLAGS_MAX:
        grounding["risk_flags_truncated_count"] = len(flags) - RISK_FLAGS_MAX
    return {
        "post": post,
        "proposed_work": {
            # 비교할 소개글이나 태그가 있으면 True. False일 때만 "NO_META"를 허용한다.
            "meta_available": bool(meta.get("meta_available")),
            "official_title": title,
            "authors": author_list,
            "aliases": alias_list,
            "characters": _names(characters),
            "official_meta": meta,
        },
        "grounding": grounding,
    }


def _image_count(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def build_uev_messages(payload: Mapping[str, Any]) -> List[Dict[str, str]]:
    """UEV 호출의 메시지 두 개. 고정 system prefix와 compact JSON payload다."""
    return [
        {"role": "system", "content": SYSTEM_PREFIX_UEV},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))},
    ]


# --- 파싱과 게이트 ---


def _invalid(error: str) -> Dict[str, Any]:
    return {
        "valid": False,
        "approved": False,
        "topic_claim": "",
        "post_vs_official": "",
        "attr_verdict": "",
        "identity_alignment": "",
        "discourse_role": "",
        "attr_ok": False,
        "identity_ok": False,
        "discourse_ok": False,
        "block_reason": f"uev_blocked:{INVALID_RESPONSE}",
        "error": error,
        "truncated": False,
        "truncated_fields": [],
        **slot_diagnostics("", ""),
    }


class _RejectedJSON(ValueError):
    pass


def _unique_object(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise _RejectedJSON("duplicate_key")
        out[key] = value
    return out


def _reject_constant(name: str) -> Any:
    raise _RejectedJSON("non_finite_number")


def _has_content(value: Any) -> bool:
    return bool(_SIDE_CONTENT_RE.search(_text(value)))


def slot_diagnostics(topic_claim: Any, post_vs_official: Any, meta_available: Optional[bool] = None,
                     attr_verdict: Any = "") -> Dict[str, Any]:
    """두 근거 칸이 v2.1 형식을 얼마나 따르는지 본다. 진단용이며 게이트에는 쓰지 않는다.

    parser가 제한 길이로 자른 뒤 저장한 문자열을 그대로 넘긴다. 그래야 보고 내용이 감사 기록과 같다.

    `topic_label_prefix`는 요약이 결론 라벨("주대상:", "분류:", …)로 시작하면 True다.
    v2.1에서 금지한 형식이다. `comparison_format`은 `post_vs_official`의 형식이다.
      "no_meta"     정확히 "NO_META"
      "structured"  "글:… | 공식:…" 꼴이고 양쪽에 내용이 있음
      "one_sided"   같은 꼴이지만 한쪽에만 내용이 있음
      "empty"       같은 꼴이지만 양쪽이 비었거나 칸 자체가 빔
      "free"        그 밖의 모든 경우
    `no_meta_misuse`는 payload에 공식 메타데이터가 있는데 "NO_META"나 `no_meta` 판정으로 답하면 True다.
    `no_meta_slot_mismatch`는 근거 칸과 판정 가운데 정확히 한쪽만 "메타데이터 없음"이라고 하면 True다.
    """
    comparison = _text(post_vs_official).strip()
    match = _COMPARISON_RE.match(comparison)
    if comparison == NO_META:
        comparison_format = "no_meta"
    elif not comparison:
        comparison_format = "empty"
    elif match:
        sides = (_has_content(match["post"]), _has_content(match["official"]))
        comparison_format = "structured" if all(sides) else ("one_sided" if any(sides) else "empty")
    else:
        comparison_format = "free"
    verdict = _text(attr_verdict)
    says_no_meta = (comparison_format == "no_meta", verdict == ATTR_NO_META)
    return {
        "topic_label_prefix": bool(_TOPIC_LABEL_RE.match(_text(topic_claim))),
        "comparison_format": comparison_format,
        "no_meta_misuse": bool(any(says_no_meta) and meta_available is True),
        "no_meta_slot_mismatch": bool(verdict and says_no_meta[0] != says_no_meta[1]),
    }


def gate_uev_axes(attr_verdict: str, identity_alignment: str, discourse_role: str,
                  meta_available: Optional[bool] = None) -> Dict[str, Any]:
    """검증을 마친 enum 답 세 개에 적용하는 v2.1 코드 게이트.

    `attr_ok`는 `match`와 `no_conflict`에서 True다. `no_meta`는 payload에 공식 메타데이터가 없다고
    확인됐을 때만(`meta_available is False`) True다. `attr_ok`이고, 동일성 축이 `matched`이고, 담화 축이
    주대상 역할 둘 가운데 하나여야 승인한다. 따라서 동일성이 `matched`여도 `conflict_core`, `ungrounded`,
    잘못 쓴 `no_meta`가 함께 오면 보류한다.

    `block_reason`은 동일성, 속성, 담화 순으로 처음 실패한 항목을 가리킨다.
    """
    attr_ok = attr_verdict in APPROVED_ATTR or (attr_verdict == ATTR_NO_META and meta_available is False)
    identity_ok = identity_alignment == APPROVED_IDENTITY
    discourse_ok = discourse_role in APPROVED_DISCOURSE
    if not identity_ok:
        reason = f"uev_blocked:identity={identity_alignment}"
    elif not attr_ok:
        if attr_verdict != ATTR_NO_META:
            reason = f"uev_blocked:attr={attr_verdict}"
        elif meta_available is True:
            reason = "uev_blocked:attr=no_meta_misuse"
        else:
            reason = "uev_blocked:attr=no_meta_unconfirmed"
    elif not discourse_ok:
        reason = f"uev_blocked:discourse={discourse_role}"
    else:
        reason = ""
    return {"approved": bool(attr_ok and identity_ok and discourse_ok), "attr_ok": bool(attr_ok),
            "identity_ok": identity_ok, "discourse_ok": discourse_ok, "block_reason": reason}


def parse_and_gate_uev_response(raw: Any, *, meta_available: Optional[bool] = None) -> Dict[str, Any]:
    """모델 답 하나를 파싱하고 세 조건 게이트를 적용한다. 형식이 온전하지 않은 답은 모두 보류한다.

    답 전체가 JSON 객체 하나여야 한다. 앞뒤에 다른 내용이 없고, 키가 중복되지 않고, 스키마의 다섯 키만
    있어야 한다. 값은 모두 문자열이고, enum 세 개는 공백이나 대소문자 차이 없이 정확히 같아야 하며,
    두 근거 칸은 비어 있지 않아야 한다. 답 전체를 감싼 닫힌 코드 펜스 하나만 예외로 허용한다.
    제한보다 긴 칸은 제한 길이로 자르고 `truncated` / `truncated_fields`에 보고한다.
    칸 진단은 저장된(잘린) 문자열을 기준으로 한다.

    `meta_available`은 payload의 `proposed_work.meta_available`이다. `no_meta` 판정은 이 값이 False일 때만
    게이트를 통과한다. 값을 모르면(None) `no_meta` 답을 미확인으로 보류한다.

    반환값은 `valid`, `approved`, 답한 다섯 필드, `attr_ok` / `identity_ok` / `discourse_ok`,
    `block_reason`(`gate_uev_axes` 참고, 쓸 수 없는 답이면 `uev_blocked:invalid_uev_response`), `error`,
    `truncated`, `truncated_fields`, `slot_diagnostics`의 키들이다.
    """
    data = raw
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            return _invalid("not_utf8")
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return _invalid("empty_response")
        fenced = _FENCED_JSON_RE.fullmatch(text)
        if fenced:
            if "```" in fenced[1]:
                return _invalid("not_json")
            text = fenced[1].strip()
        try:
            data = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
        except _RejectedJSON as exc:
            return _invalid(str(exc))
        except (ValueError, RecursionError):
            return _invalid("not_json")
    if not isinstance(data, Mapping):
        return _invalid("not_an_object")
    required = UEV_RESPONSE_SCHEMA["required"]
    for key in required:
        if not isinstance(data.get(key), str):
            return _invalid(f"missing_or_non_string:{key}")
    if set(data) - set(required):
        return _invalid("unexpected_key")
    attr = data["attr_verdict"]
    identity = data["identity_alignment"]
    discourse = data["discourse_role"]
    if attr not in ATTR_VERDICTS:
        return _invalid("attr_verdict_out_of_enum")
    if identity not in IDENTITY_ALIGNMENTS:
        return _invalid("identity_alignment_out_of_enum")
    if discourse not in DISCOURSE_ROLES:
        return _invalid("discourse_role_out_of_enum")
    slots: Dict[str, str] = {}
    truncated: List[str] = []
    for key, limit in (("topic_claim", TOPIC_CLAIM_MAX), ("post_vs_official", POST_VS_OFFICIAL_MAX)):
        if not data[key].strip():
            return _invalid(f"blank_slot:{key}")
        if len(data[key]) > limit:
            truncated.append(key)
        slots[key] = _one_line(data[key], limit)
    gate = gate_uev_axes(attr, identity, discourse, meta_available)
    return {
        "valid": True,
        "approved": gate["approved"],
        "topic_claim": slots["topic_claim"],
        "post_vs_official": slots["post_vs_official"],
        "attr_verdict": attr,
        "identity_alignment": identity,
        "discourse_role": discourse,
        "attr_ok": gate["attr_ok"],
        "identity_ok": gate["identity_ok"],
        "discourse_ok": gate["discourse_ok"],
        "block_reason": gate["block_reason"],
        "error": "",
        "truncated": bool(truncated),
        "truncated_fields": truncated,
        **slot_diagnostics(slots["topic_claim"], slots["post_vs_official"], meta_available, attr),
    }


def pre_uev_deterministic_block(focus_triggers: Iterable[Any]) -> str:
    """이 SubjectFocus 트리거들에 적용되는 결정론적 보류. 없으면 "".

    `PRE_UEV_DETERMINISTIC_HOLD_TRIGGERS` 11개 가운데 `focus_triggers`에 있는 첫 항목을 우선순위대로
    찾아 반환한다. 비어 있지 않으면 `pre_uev_block_reason(trigger)`로 글을 보류하고
    검증기를 호출하지 않는다.
    """
    present = {_text(t).strip() for t in (focus_triggers or ())}
    return next((name for name in PRE_UEV_DETERMINISTIC_HOLD_TRIGGERS if name in present), "")


def pre_uev_block_reason(trigger: str) -> str:
    return f"{PRE_UEV_BLOCK_PREFIX}{trigger}"


def _note_text(value: Any) -> str:
    return _one_line(value, 80).replace(";", ",")


def uev_stage_notes(verdict: Mapping[str, Any]) -> List[str]:
    """판정 하나의 감사 기록 줄. 두 축, 속성 판정, 두 근거 칸, 결과를 담는다."""
    if not verdict.get("valid"):
        return [f"{INVALID_RESPONSE}:{_note_text(verdict.get('error'))}", f"uev_blocked:{INVALID_RESPONSE}"]
    return [
        f"uev_identity={verdict['identity_alignment']}",
        f"uev_discourse={verdict['discourse_role']}",
        f"uev_attr={verdict['attr_verdict']}",
        f"uev_topic={_note_text(verdict['topic_claim'])}",
        f"uev_compare={_note_text(verdict['post_vs_official'])}",
        *([f"uev_truncated={','.join(verdict['truncated_fields'])}"] if verdict.get("truncated") else []),
        *(["uev_attr_no_meta_misuse"] if verdict.get("no_meta_misuse") else []),
        "uev_confirmed" if verdict.get("approved") else str(verdict["block_reason"]),
    ]


def pre_uev_stage_notes(trigger: str) -> List[str]:
    """검증기 호출 전에 결정론적으로 보류한 글의 감사 기록 줄."""
    return [f"uev_preguard={trigger}", pre_uev_block_reason(trigger)]


# --- 검증기 ---


def schema_keyword_rejected(exc: BaseException) -> bool:
    """backend가 요청 자체를 거절한 오류(HTTP 400/422나 스키마 메시지)로 읽히면 True."""
    for holder in (exc, getattr(exc, "response", None)):
        status = getattr(holder, "status_code", None)
        if status in (400, 422):
            return True
    text = str(exc).lower()
    return any(mark in text for mark in ("maxlength", "json_schema", "json schema", "guided", "grammar",
                                         "400 bad request", "http 400", "status 400", "status code 400"))


class UnifiedEvidenceVerifier:
    """제안된 공개의 작품 동일성과 담화 역할을 모델 호출 한 번으로 판정한다.

    `llm`은 `_stream_chat_http(messages, **kwargs) -> str`이 있는 클라이언트면 된다. `last_usage`는 선택이다.
    운영 클라이언트는 호출을 결정 원장에 기록한다. 전송 오류는 여기서 잡지 않으므로
    호출자에게 전달되고 아무것도 공개되지 않는다.
    """

    def __init__(self, llm: Any, *, max_tokens: int = UEV_MAX_TOKENS, length_limits: bool = True) -> None:
        self.llm = llm
        self.max_tokens = int(max_tokens)
        self.length_limits = bool(length_limits)

    def _call(self, messages: List[Dict[str, str]], length_limits: bool) -> Any:
        return self.llm._stream_chat_http(
            messages,
            tag=UEV_TAG,
            use_grammar=True,
            max_tokens=self.max_tokens,
            quiet=True,
            temperature=0.0,
            seed=UEV_SEED,
            enable_thinking=False,
            response_format=uev_response_format(length_limits=length_limits),
        )

    def verify_payload(self, payload: Mapping[str, Any]) -> Tuple[Dict[str, Any], Dict[str, int]]:
        """준비된 payload 하나를 보내고 (verdict, usage)를 반환한다. verdict는 `parse_and_gate_uev_response`의 결과다.

        backend가 요청을 잘못된 요청으로 거절하면(guided schema의 `maxLength`를 받지 못하는 경우) 같은 payload를
        길이 제한 없이 한 번 더 보내고 `usage["schema_fallback"]`을 설정한다. 이후 이 검증기는 계속 길이 제한
        없이 보낸다. 다른 오류이거나 두 번째도 거절되면 예외를 던진다.
        """
        messages = build_uev_messages(payload)
        fallback = False
        try:
            raw = self._call(messages, self.length_limits)
        except Exception as exc:
            if not (self.length_limits and schema_keyword_rejected(exc)):
                raise
            raw = self._call(messages, False)
            self.length_limits = False
            fallback = True
        usage = getattr(self.llm, "last_usage", None) or {}
        work = payload.get("proposed_work") if isinstance(payload, Mapping) else None
        available = work.get("meta_available") if isinstance(work, Mapping) else None
        verdict = parse_and_gate_uev_response(raw, meta_available=available if isinstance(available, bool) else None)
        out = {
            "calls": 1,
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
        }
        if fallback:
            out["schema_fallback"] = 1
        return verdict, out

    def verify(self, fields: Mapping[str, Any], *, proposed_title: str,
               **payload_kwargs: Any) -> Tuple[Dict[str, Any], Dict[str, int]]:
        """`build_uev_payload`로 payload를 만들고 정확히 한 번 호출해 검증한다."""
        return self.verify_payload(build_uev_payload(fields, proposed_title=proposed_title, **payload_kwargs))


__all__ = [
    "APPROVED_ATTR",
    "APPROVED_DISCOURSE",
    "APPROVED_IDENTITY",
    "ATTR_NO_META",
    "ATTR_VERDICTS",
    "DISCOURSE_ROLES",
    "IDENTITY_ALIGNMENTS",
    "INVALID_RESPONSE",
    "NEUTRAL_MISSING_META",
    "NO_META",
    "POST_VS_OFFICIAL_MAX",
    "PRE_UEV_BLOCK_PREFIX",
    "PRE_UEV_DETERMINISTIC_HOLD_TRIGGERS",
    "SYSTEM_PREFIX_UEV",
    "SYSTEM_PREFIX_UEV_V2_1",
    "TOPIC_CLAIM_MAX",
    "UEV_MAX_TOKENS",
    "UEV_PROMPT_VERSION",
    "UEV_RESPONSE_SCHEMA",
    "UEV_RESPONSE_SCHEMA_V2_1",
    "UEV_SCHEMA_NAME",
    "UEV_SEED",
    "UEV_VERSION",
    "UnifiedEvidenceVerifier",
    "VERIFIER_MODES",
    "VERIFIER_MODE_ENV",
    "VERIFIER_MODE_LEGACY",
    "VERIFIER_MODE_UNIFIED",
    "build_uev_messages",
    "build_uev_payload",
    "gate_uev_axes",
    "headline_has_surface",
    "merge_official_meta",
    "merge_risk_flags",
    "neutralize_speaker_tags",
    "parse_and_gate_uev_response",
    "pre_uev_block_reason",
    "pre_uev_deterministic_block",
    "pre_uev_stage_notes",
    "resolve_verifier_mode",
    "schema_keyword_rejected",
    "slot_diagnostics",
    "structural_risk_flags",
    "summarize_competitor",
    "summarize_relation_evidence",
    "thread_window",
    "uev_response_format",
    "uev_stage_notes",
]
