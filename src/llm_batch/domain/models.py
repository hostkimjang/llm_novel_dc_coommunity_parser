"""입력·출력·증거를 표현하는 Pydantic 도메인 모델.

런타임 실행이나 저장소를 import하지 않으며, 직렬화 경계와 값 검증만 소유한다.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .batch_context import normalize_batch_context_learning_envelope


class ContentBlock(BaseModel):
    type: str
    url: Optional[str] = None
    text: Optional[str] = None


class PostInput(BaseModel):
    gallery_id: str = "test"  # 테스트용 기본값 추가
    post_id: int
    title: str
    author: Optional[str] = None
    ip: Optional[str] = None
    author_ip: Optional[str] = None
    post_ip: Optional[str] = None
    author_id: Optional[str] = None  # 작성자 계정 식별자(수집된 경우). 댓글 화자 판별에만 쓴다.
    created_at: Optional[str] = None
    url: Optional[str] = None
    content_blocks: List[ContentBlock] = Field(default_factory=list)
    page_no: Optional[int] = None
    comments: List[Any] = Field(default_factory=list)  # Staged pipeline용 comments
    comment_metadata: Optional[List[Dict[str, Any]]] = None  # 평문 댓글과 같은 순서의 화자 메타(수집된 경우)
    judge_seed: Optional[Dict[str, Any]] = None
    search_results: Optional[List[Dict[str, Any]]] = None
    source_search_results: Optional[List[Dict[str, Any]]] = None
    precomputed_search_results: Optional[List[Dict[str, Any]]] = None
    search_evidence_catalog: Optional[List[Dict[str, Any]]] = None
    native_web_seed: Optional[Dict[str, Any]] = None
    source_evidence: Optional[Dict[str, Any]] = None
    projection_followup: Optional[Dict[str, Any]] = None


class CommentInput(BaseModel):
    comment_id: str
    author: Optional[str] = None
    content: str
    content_html: Optional[str] = None
    created_at: Optional[str] = None
    ip: Optional[str] = None
    reply_to_comment_id: Optional[str] = None
    reply_level: Optional[int] = None
    post_id: int


class NovelIdentity(BaseModel):
    official_title: Optional[str]
    heretic_url: Optional[str] = None  # 작품 공식 페이지 URL (제목과 별도)
    confidence: str
    alias_resolution_sources: Optional[List[Dict[str, Any]]] = None


class Evidence(BaseModel):
    found_in_comment: bool
    source_text: Optional[str] = None


class SlangInsight(BaseModel):
    # LLM이 종종 null을 넣는 경우가 있어 Optional로 허용.
    # (원칙상 null이면 slang_insight 자체를 생략하는 게 맞지만, 파이프라인 안정성을 위해 완화)
    detected_term: Optional[str] = None
    decoded_term: Optional[str] = None
    decode_verified: Optional[bool] = None
    cultural_context: Optional[str] = None  # 밈/은어의 유래·용법·커뮤니티 맥락 설명
    canonical_work_alias: Optional[str] = None
    alias_scope: Optional[Literal[
        "pure_work_alias",
        "work_plus_character",
        "work_plus_author",
        "work_plus_meme",
        "mixed_unknown",
    ]] = None
    attached_entity_text: Optional[str] = None
    attached_entity_type: Optional[Literal["character", "author", "meme", "other"]] = None
    store_in_slang_db: Optional[bool] = None
    store_reason: Optional[str] = None


class Inference(BaseModel):
    type: str
    topic: str


class OutputItem(BaseModel):
    post_id: int
    is_relevant: bool
    novel_identity: Optional[NovelIdentity] = None
    evidence: Optional[Evidence] = None
    slang_insight: Optional[SlangInsight] = None
    inference: Optional[Inference] = None
    reason: Optional[str] = None
    reason_lines: Optional[List[str]] = None


#
# Pickvel V2: 식별(identity) + 담론 분석(analysis)
#


class PickvelIdentity(BaseModel):
    """
    post_id를 제외한 '작품 식별' 결과.
    (V1 OutputItem과 거의 동일하지만, V2에서는 post_id는 바깥 래퍼가 가진다)
    """

    is_relevant: bool
    # is_relevant는 기존대로 작품 자체를 논의하는지 나타낸다.
    # 커뮤니티 관련성과 단일 작품 식별 여부를 분리해, 작품명을 기억하지 못하거나
    # 아직 식별하지 못한 글에 제목을 억지로 붙이거나 잡음으로 버리지 않는다.
    is_novel_related: Optional[bool] = None
    is_resolved_work_discussion: Optional[bool] = None
    title_resolution_state: Optional[Literal[
        "resolved",
        "unresolved_matchable",
        "unresolvable_memory_query",
        "context_only",
        "author_new_work_context",
        "ocr_explicit_title_unresolved",
        "multi_work",
        "adjacent",
        "nonwork",
        "technical_missing",
    ]] = None
    title_resolution_allowed: Optional[bool] = None
    novel_identity: Optional[NovelIdentity] = None
    # novel_identity.confidence 하나에 섞여 있던 세 가지 뜻을 따로 둔다. 기존 값은 호환용으로 그대로 둔다.
    # identity_confidence: 공개 게이트 전에 판단 대상 제목(공개 제목, 없으면 보류한 후보)에 매긴 판단 등급이다.
    #   Max는 게시글 속 공식 URL로 확정했다는 표시였으므로 High로 접고 evidence_tier에 남긴다. 판단 대상이 없으면 null이다.
    # evidence_tier: 판단 대상 제목을 받치는 근거 종류다. 판단 대상이 없으면 none이다.
    # publication_status: 공개 계약의 결론이다. 제목 공개(published), 후보만 보류(candidate_held), 공개할 후보 없음(rejected).
    identity_confidence: Optional[Literal["None", "Low", "Medium", "High"]] = None
    evidence_tier: Optional[Literal[
        "post_official_url",
        "official_detail",
        "official_search",
        "listing",
        "community",
        "mixed",
        "llm_only",
        "unknown",
        "none",
    ]] = None
    publication_status: Optional[Literal["published", "candidate_held", "rejected"]] = None
    discussion_type: Optional[Literal[
        # === is_relevant=true 가능 ===
        "review",            # 작품 분석/평가
        "spoiler",           # 스포일러 토론
        "anticipation",      # 기대/응원/기우제
        "meme",              # 작품 관련 밈/드립
        "character_talk",    # 캐릭터 감상
        "general",           # 기타 작품 관련 토론
        # === 항상 is_relevant=false ===
        "author_talk",       # 작가 토론/비평 (작품 특정 안됨)
        "recommendation",    # 추천 요청
        "meta",              # 플랫폼 메타 (뱃지, 이모티콘, UI, 이벤트)
        "trope_discussion",  # 장르/트로프 일반 토론 (특정 작품 없음)
        "community_banter",  # 커뮤니티 잡담/뻘글 (장붕 은어, 유저 간 대화)
        "genre_opinion",     # 장르/소재 범용 의견 ("~하는 소설 없냐", "하렘은~")
        "image_post",        # 이미지 중심 게시글 (텍스트 부족으로 식별 불가)
        "off_topic",         # 소설/웹소설과 완전 무관 (게임, 현실, 정치, 일상)
        "noise",             # 기타 미분류 노이즈
        # === 해독불가 (작품 논의이지만 특정 불가) ===
        "undecodable_reference"  # 작품 언급이 있으나 마스킹/닉네임/캐릭터명만으로 특정 불가
    ]] = None
    evidence: Optional[Evidence] = None
    slang_insight: Optional[SlangInsight] = None
    inference: Optional[Inference] = None
    # 관련 게시글에서 단일 official_title 외에 후보군을 함께 노출
    # (복수 작품/작품군 비교 맥락, 미확정 케이스 대응)
    title_candidates: Optional[List["DetectedTitle"]] = None
    primary_work: Optional["DetectedTitle"] = None
    mentioned_works: Optional[List["DetectedTitle"]] = None
    future_watch_target: Optional["DetectedTitle"] = None
    comparison_target: Optional["DetectedTitle"] = None
    recommendation_candidates: Optional[List["DetectedTitle"]] = None
    primary_subject_type: Optional[str] = None
    primary_subject_text: Optional[str] = None
    secondary_reference_works: Optional[List["DetectedTitle"]] = None
    entity_mentions: Optional[List["EntityMention"]] = None
    topicality: Optional[Literal[
        "core_relevant",
        "adjacent_relevant",
        "unrelated",
    ]] = None
    relevance_scope: Optional[Literal[
        "core",
        "adjacent",
        "off_topic",
    ]] = None
    subtype: Optional[Literal[
        "resolved_work",
        "unresolved_work",
        "multi_work_compare",
        "support_cheer",
        "resume_announcement",
        "character_talk",
        "plot_spoiler",
        "review_reaction",
        "author_meta",
        "platform_meta",
        "release_serialization_meta",
        "recommendation_request",
        "genre_trope_discussion",
        "community_work_banter",
        "fandom_meta",
        "daily_life",
        "realworld_social_talk",
        "cross_media_game",
        "pure_meme",
        "other_quarantine",
    ]] = None
    work_resolution: Optional[Literal[
        "resolved",
        "unresolved",
        "multi_work",
        "none",
    ]] = None
    anchor_type: Optional[Literal[
        "title_alias",
        "title_exact",
        "character",
        "author",
        "platform",
        "genre",
        "neighbor",
        "image",
        "none",
    ]] = None
    anchor_strength: Optional[Literal["high", "medium", "low", "none"]] = None
    context_sources: Optional[List[Literal[
        "title",
        "body",
        "comments",
        "neighbor_posts",
        "search",
        "image",
    ]]] = None
    consistency_flags: Optional[List[str]] = None
    # 정성 검토용으로 검색 결과 일부만 공개한다. 원본 응답 전체는 저장하지 않는다.
    search_evidence_catalog: Optional[List[Dict[str, Any]]] = None
    # 게시글별 검색 상태로 근거가 없는 경우와 검색 장애로 결과를 얻지 못한 경우를 구분한다.
    search_health: Optional[Dict[str, Any]] = None
    # 워커 로그나 판정 사유를 뒤지지 않고 이미지 근거를 검토할 수 있도록 VLM/OCR 요약을 공개한다.
    image_evidence_catalog: Optional[List[Dict[str, Any]]] = None
    # 이미지 근거 텍스트가 있어도 VLM/OCR을 실행했다고 단정할 수 없어 행별 실행 횟수를 공개한다.
    vlm_enabled: Optional[bool] = None
    ocr_enabled: Optional[bool] = None
    vlm_enrichment_used: Optional[bool] = None
    image_fetch_count: Optional[int] = None
    image_fetch_success: Optional[int] = None
    vlm_chunks_sent: Optional[int] = None
    vlm_total_bytes: Optional[int] = None
    image_enrichment_limitations: Optional[List[str]] = None
    # 핵심 작품과 무관한 title_candidates를 최종 제목에서 제외해도 감사용 후보 참조는 남긴다.
    candidate_preservation_sources: Optional[List[Dict[str, Any]]] = None
    candidate_ledger: Optional[Dict[str, Any]] = None
    promotion_decision: Optional[Dict[str, Any]] = None
    promotion_gate_state: Optional[Dict[str, Any]] = None
    promotion_gate_evidence: Optional[List[Dict[str, Any]]] = None
    publish_contract_trace: Optional[Dict[str, Any]] = None
    publish_ledger: Optional[Dict[str, Any]] = None
    publish_contract_input_fingerprint: Optional[str] = None
    publish_contract_version: Optional[str] = None
    blocked_official_title: Optional[str] = None
    blocked_official_title_url: Optional[str] = None
    candidate_ledger_status: Optional[Literal[
        "candidate_generation_miss",
        "promotion_blocked",
        "hold_unresolved",
        "hold_without_candidates",
        "safe_resolved",
        "official_title_lint",
        "identity_consistency_lint",
        "output_consistency_lint",
        "review_only",
    ]] = None
    candidate_generation_miss: Optional[bool] = None
    promotion_blocked: Optional[bool] = None
    hold_unresolved: Optional[bool] = None
    hold_without_candidates: Optional[bool] = None
    safe_resolved: Optional[bool] = None
    official_title_lint: Optional[List[str]] = None
    identity_consistency_lint: Optional[List[str]] = None
    output_consistency_lint: Optional[List[str]] = None
    reason: Optional[str] = None
    reason_lines: Optional[List[str]] = None
    system_state: Optional[Literal[
        "clean",
        "verifier_failed",
        "search_degraded",
        "partial_evidence",
        "pending_retry",
    ]] = None
    identity_state: Optional[Literal[
        "resolved_title",    # 관련 + 정식 제목 확정
        "unresolved_title",  # 관련이나 정식 제목 미확정
        "adjacent_relevant", # 주변 관련
        "technical_inconclusive",  # 기술 실패로 비관련으로 단정하기 어려움
        "non_relevant",      # 비관련
    ]] = None


class DetectedTitle(BaseModel):
    """텍스트에서 감지된 후보 작품(여러 개일 수 있음)."""

    official_title: Optional[str] = None
    heretic_url: Optional[str] = None  # 작품 공식 페이지 URL (제목과 별도)
    confidence: Literal["None", "Low", "Medium", "High", "Max"] = "None"
    alias_or_mention: Optional[str] = None
    source_tier: Optional[Literal[
        "official_detail",
        "official_search",
        "community",
        "listing",
        "llm_only",
        "mixed",
    ]] = None
    page_type: Optional[str] = None
    content_status: Optional[str] = None
    locked: Optional[bool] = None
    # rank1/rank3 precision 게이트가 lock(locked)을 분리한 뒤에도, 게이트 전에 확정할 수 있었던
    # (lock 가능했던) 정당한 resolved 후보임을 표시해 다운스트림에서 밀려나지(displace) 않게 한다. locked(precision)과
    # 별개인 recall 보호 신호이며, final-semantic-reread demotion 가드(has_official_candidate)가 참조한다.
    resolved_recall_anchor: Optional[bool] = None
    negative_evidence: Optional[List[str]] = None
    reference_role: Optional[Literal[
        "primary",
        "mentioned",
        "future_watch_target",
        "candidate",
    ]] = None


class EntityMention(BaseModel):
    """작품/작가/캐릭터/밈 등 엔티티를 평탄화하지 않고 보존."""

    text: str
    entity_type: Literal["work", "author", "character", "slang", "meme", "other"] = "other"
    canonical_value: Optional[str] = None
    confidence: Literal["None", "Low", "Medium", "High", "Max"] = "None"
    source: Optional[str] = None
    role: Optional[Literal[
        "primary",
        "mentioned",
        "future_watch_target",
        "author_focus",
        "character_focus",
        "slang",
        "meme",
        "candidate",
    ]] = None


class SentimentProfile(BaseModel):
    """
    커뮤니티 담론에서 추출되는 '보이지 않는 메타데이터' 요약.
    """

    pacing: Optional[Literal["Fast", "Normal", "Slow", "FastStart_SlowEnd", "Unknown"]] = "Unknown"
    drift_risk: Optional[Literal["Low", "High", "Critical", "Unknown"]] = "Unknown"
    sentiment: Optional[Literal["Positive", "Neutral", "Negative", "Mixed", "Unknown"]] = "Unknown"


class CommunityAugmentation(BaseModel):
    """공개된 글의 내용을 자연어 검색용으로 정리한 결과. 작품·상품 판정에는 쓰지 않는다."""

    schema_version: Literal["pickvel_community_aug_v1", "pickvel_community_aug_v2"] = "pickvel_community_aug_v2"
    # UEV가 판정한 담화 역할 6종 중 하나. UEV 기록이 없으면 None이다.
    discourse_role: Optional[Literal[
        "primary_story", "primary_work_meta", "side_mention_only",
        "comparison_or_multi", "community_or_author_meta", "other_medium_or_non_novel",
    ]] = None
    topic_summary: str = ""
    story_elements: List[str] = Field(default_factory=list, max_length=16)
    characters: List[str] = Field(default_factory=list, max_length=12)
    scene_or_dialogue_summary: Optional[str] = None
    captured_excerpt_highlights: List[str] = Field(default_factory=list, max_length=8)
    reader_reaction_summary: Optional[str] = None
    spoiler_level: Literal["none", "mild", "major", "unknown"] = "unknown"
    search_index_text: str = ""
    augmentation_source: Literal["llm_stage2", "uev_promoted_only", "fallback"] = "fallback"
    enrichment_status: Literal["ok", "disabled", "failed_fallback"] = "ok"
    enrichment_error: Optional[str] = None
    # 모델이 본 글 유형. 공개 행에 쓸 수 없는 유형이면 identity.discussion_type에는 반영하지 않는다.
    observed_discussion_type: Optional[str] = None
    # v1 저장본에는 아래 필드가 없으므로 값이 없으면 None이나 빈 목록으로 둔다.
    identification_rationale: Optional[str] = None
    community_reputation_summary: Optional[str] = None
    character_notes: List[str] = Field(default_factory=list, max_length=12)
    natural_search_queries: List[str] = Field(default_factory=list, max_length=6)
    vector_document: Optional[str] = None


class PickvelAnalysis(BaseModel):
    """
    벡터 DB 적재를 위한 담론 분석 결과.
    - micro_tags: 고구마/사이다/드리프트/후집피/4드론/아카데미물 등의 마이크로 태그(가능하면 순화된 표현)
    - is_nsfw: 고수위/성인 표현(직설 은어 포함) 감지 여부
    - user_segment: 누렁이/무틀딱/대역퍼거 등 리뷰어 성향
    """

    detected_titles: List[DetectedTitle] = Field(default_factory=list)
    micro_tags: List[str] = Field(default_factory=list)
    sentiment_profile: Optional[SentimentProfile] = None
    is_nsfw: bool = False
    # 평가를 어디까지 했는지 나타낸다. false나 MODEL_REPORTED는 이미지 전체의 안전 확인을 뜻하지 않는다.
    nsfw_assessment_status: Optional[Literal[
        "MODEL_REPORTED", "SOURCE_RULE_POSITIVE", "NOT_EVALUATED",
    ]] = None
    nsfw_assessment_reason: Optional[Literal[
        "MODEL_BOOLEAN_REPORTED", "SOURCE_TEXT_RULE_POSITIVE", "SOURCE_IMAGE_RULE_POSITIVE",
        "NOISE_EARLY_RETURN_NO_MODEL_ASSESSMENT", "NOISE_OUTPUT_WITHOUT_MODEL_ASSESSMENT",
        "MODEL_ASSESSMENT_MISSING_OR_INVALID",
    ]] = None
    user_segment: Optional[str] = None
    notes: Optional[str] = None
    community_augmentation: Optional[CommunityAugmentation] = None


class PickvelOutputItemV2(BaseModel):
    """
    V2 출력: post_id별로 identity + analysis를 함께 반환.
    """

    model_config = ConfigDict(validate_assignment=True)

    post_id: int
    identity: PickvelIdentity
    analysis: Optional[PickvelAnalysis] = None
    # 공개 후 BatchContext 학습에 필요한 정보만 제한적으로 남긴다. 프롬프트와 페이지 원문은 제외한다.
    # 약칭 근거가 요건을 충족하면 재검증에 필요한 원본 행의 허용 필드만 보존한다.
    batch_context_learning_envelope: Optional[Dict[str, Any]] = None

    @field_validator("batch_context_learning_envelope", mode="before")
    @classmethod
    def _normalize_batch_context_learning_envelope(cls, value: Any):
        if value is None:
            return None
        normalized = normalize_batch_context_learning_envelope(value)
        if normalized is None:
            raise ValueError("invalid batch context learning envelope schema")
        return normalized


class BatchInput(BaseModel):
    posts: List[PostInput]
    comments: List[CommentInput]
    metadata: Dict[str, Any] = Field(default_factory=dict)
