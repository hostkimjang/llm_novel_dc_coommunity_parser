"""Hybrid M3 파이프라인 패키지. 검증을 마친 M2.5+ 연구 코드를 운영용으로 옮겼다.

구성:
  - catalog: 여러 스레드가 함께 쓰는 SQLite FTS5·별칭·인물 카탈로그. 작품 묶기, UTF-8 바이트로 검증하는
    인용 구간, 표기·인물 근거 가드를 맡는다.
  - metadata_gate: Upgrade 1. 공식 페이지 메타데이터 추출, 표시 제목 갱신, 결정론적 메타데이터 충돌 게이트.
  - t2_discovery: MCPClient로 필요할 때만 실행하는 웹 탐색. 검색 힌트를 별칭으로 주입하지 않는다.
  - judge: 구조화된 T1 판정기(M2.5 프롬프트)와 Upgrade 2 반증 검증기.
  - pipeline: AgenticPipeline 자리에 그대로 끼우는 HybridM3Pipeline. promotion_gate 계약 투영과
    대시보드 이벤트 발행을 맡는다.
"""

from .catalog import (
    CanonicalWorkGroup,
    HybridCatalog,
    evaluate_hybrid_decision,
    group_canonical_works,
    verify_quote_span,
)
from .metadata_gate import (
    OfficialMetaCache,
    check_metadata_conflict,
    clean_official_display_title,
    refresh_verified_display_title,
)
from .pipeline import HybridM3Pipeline

__all__ = [
    "CanonicalWorkGroup",
    "HybridCatalog",
    "HybridM3Pipeline",
    "OfficialMetaCache",
    "check_metadata_conflict",
    "clean_official_display_title",
    "evaluate_hybrid_decision",
    "group_canonical_works",
    "refresh_verified_display_title",
    "verify_quote_span",
]
