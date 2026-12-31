"""Hybrid M3 운영 파이프라인. AgenticPipeline 자리에 그대로 끼우는 조정자다.

통합 구성:
  1. 스레드 안전 HybridCatalog(FTS5 + 별칭·인물·posting 검색)
  2. 검증된 M2.5 구조화 T1 판정기 + 원문 인용 재시도
  3. worker MCPClient로 필요할 때만 실행하는 T2 실시간 웹 탐색(검색 최대 3회, fetch 최대 3회)
  4. Upgrade 1: 공식 페이지 메타데이터 갱신과 결정론적 충돌 게이트
  5. Upgrade 2: 제안된 공개마다 실행하는 반증 검증
  6. 권위 있는 promotion_gate.py 계약 투영 -> PickvelOutputItemV2
  7. 실시간 대시보드 EventBus 알림과 DecisionTracingLLMClient 호환
"""

from __future__ import annotations

from array import array
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass
import hashlib
import html
from itertools import permutations
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence, Tuple
from weakref import WeakKeyDictionary
from zlib import crc32

from .. import promotion_gate as gate
from ..domain.title_integrity import exact_title_integrity_match
from ..domain.models import (
    DetectedTitle,
    EntityMention,  # _TieredIdentity가 물려받는 forward reference.
    Evidence,
    NovelIdentity,
    PickvelAnalysis,
    PickvelIdentity,
    PickvelOutputItemV2,
    PostInput,
)
from ..llm.client import LLMClient
from ..monitor.event_bus import monitor as _monitor_bus
from ..search.client import MCPClient, mcp_fetch_trace_context
from .content_enrichment import (CommunityContentEnricher, EnrichmentResult, apply_enrichment,
                                 promote_uev_to_augmentation)
from .catalog import (
    ALIAS_ENDING_RE,
    ANON_NICKS,
    CanonicalWorkGroup,
    NESTED_FICTION_RE,
    comment_title_query,
    nested_fiction_lead,
    DERIVATIVE_RIVAL,
    EDITION_TAG_RE,
    FIELDS,
    GENERIC_2CHAR_WORDS,
    GENERIC_ENTITY_NAMES,
    GENERIC_STOP_ABBREV,
    HybridCatalog,
    PARTICLE_SUFFIX_RE,
    VERSION,
    _hangul_initials,
    _is_single_jamo_substitution,
    _single_title_request,
    author_credits as _author_credits,
    author_named_titles,
    canonical_official_url,
    contextual_l1_alias,
    direct_comment_answer_url,
    edition_text,
    evaluate_hybrid_decision,
    group_canonical_works,
    headline_prefix_clue,
    norm_compact,
    official_urls_in_text,
    shared_alias_review_basis,
    specific_story_context,
    surface_spans,
    verified_headline_prefix,
    web_decoded_lead,
    work_title_key,
)
from .judge import (
    HEADLINE_RANK_COMPARISON,
    HybridT1Judge,
    MAX_T1_CANDIDATES,
    NarrowAdversarialVerifier,
    SubjectFocusVerifier,
    _ADDITIONAL_REC,
    _CAPTION_PREFIX,
    _DISCOURSE_OPENERS,
    _caption_text,
    _focus_characters,
    _headline_title_terms,
    _headline_work_surface,
    _isolated_character,
    _other_work_surfaces,
    _registered_non_person_work_surfaces,
    _surface_patterns,
    check_adversarial_triggers,
    check_subject_focus_triggers,
    merch_without_story,
    confirms_publish,
    confirms_subject_focus,
    u2_bypass_reason,
)
from .metadata_gate import (
    EXPLICIT_AUTHOR_PATTERNS,
    authored_official_urls as _authored_official_urls,
    OfficialMetaCache,
    PUBLICATION_PARSER_VERSION,
    PLATFORM_MENTION_RE,
    check_metadata_conflict,
    clean_platform_title,
    headline_title_base,
    id_order_existence_day,
    named_offer_platform,
    platform_attribution,
    predates_product,
    publication_day,
    episode_publication_source,
    is_series_modification_source,
    product_publication_day,
    verified_publication_dates,
    official_product_platform,
    refresh_verified_display_title,
    restore_snapshot_display_title,
    snapshot_matches_live_title,
    verified_episode_count,
)
from .output_tiers import (COMMENT_PAYMENT_UNCERTAIN, EDITION_PLATFORM_CONFLICT, PRODUCT_DEFER_PREFIX,
                           STORE_RELEASE_CONFLICT, STORE_USE_MISMATCH,
                           classify_output_tiers, corroborated_series_title, corroboration_rules, graph_listing,
                           graph_verification_flags,
                           series_badge_base, series_badge_corroboration)
from .product_alignment_verifier import (
    ProductAlignmentVerifier, alignment_notes, has_product_alignment_signal, invalid_alignment,
    known_work_products, resolve_product_alignment_mode,
)
from .t2_discovery import clean_search_hint, mark_decoded_phrase, run_t2_for_post, should_trigger_t2
from .work_entity_graph import (WorkEntityGraph, current_use_platform, edition_and_title, names_purchase_target,
                                store_reception_platform)
from .uev_verifier import (
    PRE_UEV_DETERMINISTIC_HOLD_TRIGGERS,
    RISK_FLAGS_MAX as UEV_RISK_FLAGS_MAX,
    UnifiedEvidenceVerifier,
    VERIFIER_MODE_UNIFIED,
    merge_official_meta,
    merge_risk_flags,
    pre_uev_block_reason,
    pre_uev_deterministic_block,
    pre_uev_stage_notes,
    resolve_verifier_mode,
    structural_risk_flags,
    uev_stage_notes,
)
from .vlm_ocr_assist import extract_inline_post_image_ocr


logger = logging.getLogger(__name__)

NUMERIC_UNIT_TITLE = re.compile(r"\d+(?:호|층|번|화|편|권|년|월|일|시|분|초|살|세|명|원|회|기|부)?")
MULTI_WORK_FRAME = re.compile(
    r"급이면|유니버스|세계관\s*연결|저\s*둘|둘만|둘\s*다|다\s*읽(?:었|고).*?(?:없을까|심심|추천|찾)"
    r"|떡밥.*?(?:정상화|도는구나|잘\s*돌)|보다\s*(?:먼저|빨리)\s*(?:복귀|연재|완결|나오)|이어지는\s*(?:작품|소설|세계관)", re.S,
)
SIDE_NOTE = re.compile(r"(?:소설|작품)\s*이야기\)|(?:사족|여담|추신)\)|(?<!\w)p\.?s\.?\s*[:)]", re.I)
SERIAL_CUE = re.compile(r"\d+\s*화|쿠키|최신화|연참|무료분")
VOLUME_CUE = re.compile(r"\d+\s*권|단행본|e\s*북|전자책|합본|세트", re.I)
VOLUME_FORMAT = r"(?:단행본|e\s*북|전자책|합본|전?\s*\d+\s*권(?:\s*세트)?)"
VOLUME_MARKER = re.compile(r"^\s*[\[(（【]\s*" + VOLUME_FORMAT + r"\s*[\])）】]\s*|"
                           r"\s*(?:[\[(（【]\s*)?" + VOLUME_FORMAT + r"\s*[\])）】]?\s*$", re.I)
PARODY_CUE = re.compile(r"패러디|팬\s*픽|2차\s*창작")


MAJOR_NOVEL_STORES = {"kakaopage", "naver_series", "munpia", "ridibooks", "novelpia"}
WRITER_SUBJECT = re.compile(
    r"(?<!\w)([가-힣A-Za-z][가-힣A-Za-z0-9_]{1,15})(?:이|가|은|는)\s+"
    r"(?:(?![가-힣]+(?:이|가|은|는)\s)[^\n.!?]){0,20}?"
    r"(?:연재|집필|쓰(?:는|고)|완결(?:내|짓|했))"
)
WORK_DISCUSSION = re.compile(
    r"연참|에피|표지|명대사|서술|인물상|인물\s*묘사|캐릭터|결말|엔딩|입문|유입|읽을\s*만|재독|정주행|스포"
)
FTS_TWO_TOKEN_MIN_IDF_BITS = 22.0
WEAK_PREFIX_MIN_COVERAGE = 0.25
_DC_APP_FOOTER_RE = re.compile(r"(?:^|\s)-\s*dc(?:\s+official)?\s+app\s*$", re.I | re.M)
_U2_OVERRIDE_BLOCK_RE = re.compile(
    r"말고|(?:비슷한|같은|다른)\s*(?:작품|소설)|추천\s*(?:좀|해)|웹툰|애니화|일러스트\s*작가|팬아트|굿즈|피규어|팬덤"
    r"|콜라보|카페|팝업|식당|티켓|행사|좌석|부스|예약\s*(?:판매|구매|주문|배송)|사전\s*예약",
    re.I,
)
_U2_OVERRIDE_U1_EVAL_RE = re.compile(r"재밌|재미있|볼\s*만|읽을\s*만")
_U2_OVERRIDE_U3_SERIAL_RE = re.compile(
    r"예약\s*(?:연재|업로드|공개|발행|회차|화|아직|없|안|떴|올라|걸)|연재|휴재|복귀|연참|(?:다음|이번|최신)\s*화"
)
_SF_AUTHOR_CACHE_MAX = 4096
_SERIES_SUBTITLE_SEP_RE = re.compile(r"\s*(?:[-–—]|[：:])\s*")
_SERIES_PARENS_EDITION_RE = re.compile(
    r"\s*[\[(（【]\s*(?:완전판|개정판|합본|단행본|특별판|외전|연재|세트|OST|ost)\s*[\])）】]\s*"
)
_SERIES_OST_NOISE_RE = re.compile(r"(?<!\w)(?:ost|bgm|사운드트랙|오디오북|드라마\s*cd)(?!\w)", re.I)
_RIVAL_DISPLAY_CREDIT_RE = re.compile(r"^(.+?)\s+\(([^()]+)\)$")
_RIVAL_NON_AUTHOR_PARENS = frozenset({
    "완결", "개정판", "단행본", "외전", "특별판", "완전판", "연재", "합본",
    "무삭제", "일반판", "성인판", "19금", "15세", "전체이용가", "웹소설", "e북", "독점",
})
_EQUATION_OPENERS = _DISCOURSE_OPENERS | {
    "걍", "혹시", "ㄹㅇ", "근데도", "사실", "아무튼", "암튼", "진심", "솔까", "어차피", "결국",
}
_DEICTIC_SUBJECTS = frozenset({
    "이거", "그거", "저거", "이게", "그게", "저게", "이건", "그건", "저건",
    "이것", "그것", "저것", "얘", "걔", "쟤", "여기", "거기",
    "이놈", "저놈", "이작품", "그작품", "이소설", "그소설",
    "사진", "표지", "그림", "일러", "짤", "장면",
})
_EQUATION_ENDING_RE = re.compile(r"\s*(?:아님|아니냐|아닌가(?:요)?|아니야|아냐|아니노)[?？!~\s]*$")


# --- Wave 37A/B: 시간 인과, 약한 단일 표기 근거, 경쟁작 도달 범위 ---
# 작품의 새 입점을 알리거나 기존 연재의 재개를 전하는 말. 둘 다 작품 자체가
# 그 소식의 문법적 주어일 때만 센다.
_NEW_LISTING_RE = re.compile(
    r"(?:연재|재연재|출시|출간|오픈|런칭|론칭|공개|업로드|유료화)\s*(?:할\s*)?예정"
    r"|올릴\s*(?:예정|계획|거래|거라|것이라)"
    r"|(?:새\s*글|새\s*작품|새로|재연재|리메이크|리부트)(?:로|으로)?[^.!?\n]{0,14}"
    r"(?:올리겠|올린[대데]|올린다[고네]|올릴|연재하겠|연재한[대데]|연재한다[고네]|연재할)"
    r"|(?:곧|조만간|머지않아|다음\s*(?:달|주)|내일|모레)[^.!?\n]{0,10}"
    r"(?:연재\s*시작|올라온[대데]|올린[대데]|나온[대데]|오픈|런칭)"
)
_RESUMPTION_RE = re.compile(
    r"(?:복귀|재개)\s*(?:할\s*)?예정|복귀\s*(?:하네|한다|한[대데]|함|소식|선언)|연재\s*재개"
)
_NOT_ANNOUNCED_RE = re.compile(
    r"않|못\s*[하한할했]|아니(?:다|라|야|었|래)|없[다어음네]|취소|무산|루머|[었았했]었|예전|옛날|작년|그때|[었았했]을\s*때")
_CLAUSE_SPLIT_RE = re.compile(r"[\n.!?？！…]+")
_SUBJECT_TOKEN_RE = re.compile(r"[가-힣A-Za-z0-9]{2,}(?:이|가|은|는)")
_WRITER_SUBJECT_TOKEN_RE = re.compile(r"작가(?:님|분)?(?:이|가|은|는|도)?")
_AWARD_CONTEST_RE = re.compile(
    r"작품상|올해의\s*(?:작품|소설|웹소설)|수상[작자](?![가-힣])|수상[작자](?=(?:이|가|은|는|을|를|도|의|로|들|임|인)(?![가-힣]))"
    r"|후보작|예상작|어워드|시상식|인기\s*투표|대상\s*(?:탈|탔|타[네는]|받|후보|감)"
)
_CONTEST_LINK_RE = re.compile(r"\b(?:or|vs)\b|이랑|랑|하고|아니면|또는|[,/·]", re.I)
_CONTEST_CHOICE_RE = re.compile(r"둘\s*중|중\s*(?:에|하나|누가|뭐가|어느)|누가|어느\s*(?:쪽|작품)|아니면|\b(?:or|vs)\b", re.I)
_CONTEST_FILLER_RE = re.compile(r"(?:이랑|랑|하고|아니면|또는|과|와|이|가|은|는|도|둘|중|다)+")
_REREAD_AS_EXAMPLE_RE = re.compile(
    r"(?:이나|나)(?:다시|또|마저|한번더|재탕|복습|정주행){0,2}(?:봐야|읽어야|해야|보러|읽으러|달려야|하러)")
_SINGLE_WORK_REVIEW_RE = re.compile(
    r"장면|결말|엔딩|완결|완독|읽고|읽었|읽는|봤|추천|울었|\d+\s*(?:화|권)|편에서|주인공|작가|전개|떡밥|최신화|이번\s*화")
_CLAUSE_TAIL_RE = re.compile(r"^(?:요|용|여|욤)?[\s.…,!?？！~ㅋㅎㅠㅜ;ㄷㄹㅇ]*$")
_MARKED_SUBJECT_TAIL_RE = re.compile(r"(?:^|[^가-힣A-Za-z0-9])([가-힣A-Za-z0-9]+?)(?:이|가|은|는|도)[\s.…,]*$")
# '내 원픽은 X': 화제 뒤의 단어는 명사 답이지 그 화제의 동사가 아니다.
_CHOICE_NOUN_RE = re.compile(r"(?:원픽|최애|픽|인생작|갓작|명작|수작|추천작?|정답|답|[1일]위|원탑|탑|승자|대표작|입문작|취향)$")
_PREDICATE_ENDING_RE = re.compile(r"(?:[었았였했]어|[었았였했]다|[었았였했]음|[었았였했]네|[었았였했]지|겠어|겠다|는다)$")
_ABBREVIATION_GROUNDINGS = frozenset({"title_wordstart_abbrev", "title_intraword_abbrev",
                                      "title_2char_wordstart_abbrev", "title_initial_abbrev"})
_CITED_INSTALMENT_RE = re.compile(r"(?<!\d)(\d{1,4})\s*(권|화)(?![가-힣]*\s*(?:짜리|무료|공개))")
SINGLE_WORD_COMMON_TITLE_MIN_DF = 3


# --- Wave 38A ---
ULTRA_SHORT_MAX_EPISODES = 3
# 세 회차를 이미 넘긴 연재를 두고 글이 하는 말.
_OUTGROWN_SERIAL_RE = re.compile(
    r"외전|후일담|정주행|재연재|리메이크|(?:연재\s*)?재개|시즌\s*\d|(?<!\d)\d+\s*부(?![가-힣])|\d+\s*권")
_SEPARATE_INSTALLMENT_RE = re.compile(
    r"별편|(?:새(?:로운)?|다른)\s*회차|(?:별도(?:로|의)?|별개(?:로|의)?|따로|추가(?:로)?|후속|다음)\s*(?:[한두]\s*)?"
    r"(?:회차|[화편]|연재|공개|등록|업로드|있|냈|나[오온왔올]|올[라리린렸릴])|"
    r"에필로그[는가를도]?\s*(?:(?:내일|곧|나중에)\s*)?(?:연재|공개|업로드|올라[왔온올])|"
    r"(?:[0-9]+|한)\s*(?:[편화]|회차)(?:[을를이가도])?\s*더|(?:연재|공개)\s*예정")
_SHORT_WORK_CUE_RE = re.compile(
    r"단편|엽편|프롤로그|신작|새\s*(?:글|소설|작품)|연재\s*시작|(?:방금|오늘|어제)\s*(?:올라|나온|시작)|\d+\s*화\s*(?:밖에|뿐|짜리)")
_EPISODE_NUMBER_RE = re.compile(r"(?<![\d,])([0-9]+(?:,[0-9]{3})*)\s*(?:화|회차)")
_OTHER_CREDIT_RE = re.compile(
    r"무관|관계\s*없|관련\s*없|상관\s*없|아니|아님|아닌|아닐|아닙|아냐|않|말고|별개|"
    r"비교|비슷|닮|처럼|보다는?|달리|다르게|다른\s*(?:작품|소설|책)|[?？]")
_CREDIT_PREDICATE_RE = re.compile(
    r"\s*(?:작가(?:님)?(?:의|가|는)?\s*)?(?:의\s*)?(?:거(?:라|임|야|예요)|"
    r"(?:작품|소설|글|신작)(?:이(?:다|라|네|야|에요)|임)|"
    r"(?:이\s*(?:작품|소설|글)(?:을|도)?\s*)?(?:썼(?:다|어)|집필했다)|"
    r"(?:쓴|집필한)\s*(?:작품|소설|글)(?:이다|임))"
    r"(?:요|(?<=라)\s+(?:믿고\s+)?(?:봄|읽음|(?:봤|읽었)(?:다|음|어(?:요)?)))?\s*")
_CREDIT_RECURRENCE_RE = re.compile(
    r"\s*(?:작가(?:님)?|이\s*(?:사람|분|놈|새끼|양반))\s+.{1,80}?에서도\s*"
    r".{0,80}?(?:더니|는데)\s*(?:여기서|이번\s*(?:작품|작|소설)에서)(?:도)?\s*(?:또|다시)")


# Wave 39A: 게시판 이야기와 그림에 기대는 표현. 이런 표현이 있는 글은 L1 일치만으로 공개하지 않고
# 검증기가 읽는다. '갤/갤러리'만 있는 경우는 제목이나 작중 소재일 수 있으므로 여기에 넣지 않는다.
_COMMUNITY_OR_IMAGE_CUE_RE = re.compile(
    r"념글|개념\s*글|인기\s*글|실베|실시간\s*베스트|힛갤|도배|어그로|분탕|댓글\s*창|"
    r"(?<![가-힣])합성\s*(?:사진|이미지|그림|영상|짤)|(?:사진|이미지|그림|영상|짤)\s*합성|움짤|"
    r"짤(?!막|랑|리|렸|려|림|린|릴|라[고는서])|(?<![가-힣])밈(?![가-힣]{2})|캡[처쳐]|스샷|스크린\s*샷")
COMMUNITY_OR_IMAGE_FLAG = "community_meta_or_image_cue"
# 연재 상태. 두 작품이 같은 상태를 공유할 수 있다.
_SERIAL_STATE = r"(?:휴재|연중|연재\s*중단|잠수|지각|펑크|완결|연참|유료화|탈주|런)"
_SHARED_STATE_PAIR_RES = (
    re.compile(r"^\s*(?P<a>[^\n,·/]{2,30}?)도\s*(?P<p>" + _SERIAL_STATE + r")[^\s,·/]{0,6}[\s,·/]+(?:그리고\s*)?"
               r"(?P<b>[^\n,·/]{2,30}?)도\s*(?P=p)"),
    re.compile(r"^\s*(?P<a>[^\n,·/]{2,30}?)\s*(?:이랑|랑|하고|와|과|[,·/])\s*(?P<b>[^\n,·/]{2,30}?)\s*"
               r"(?:둘\s*다|모두|전부|동시에?|같이|나란히|쌍으로|사이좋게)\s*(?P<p>" + _SERIAL_STATE + r")"),
)
_NEGATED_SERIAL_STATE = re.compile(
    r"^\s*(?:(?:[이가은는]\s*)?(?:아니|아님|아닌|아냐|않|말고)|"
    r"하?지(?:는|도)?\s*(?:않|못)|(?:할|될)\s*(?:계획|예정|생각|의사)(?:이|가|은|는|도)?\s*없)")
# 독자가 다음에 읽을 것을 묻고 ...
_NEXT_READ_REQUEST_RE = re.compile(
    r"(?:뭐|뭘|머|무슨|어떤)\s*(?:거|것|걸|책|작품|소설|글)?\s*(?:를|을)?\s*(?:보지|볼까|볼지|읽지|읽을까|읽을지|읽냐|보냐|"
    r"다운\s*받|받아\s*(?:놓|둘|갈)|깔아\s*(?:놓|둘)|담아\s*(?:놓|둘|갈)|챙겨)"
    r"|(?:읽을|볼)\s*(?:만한\s*)?(?:거|것|게|책|작품|소설|글)\s*(?:좀\s*)?(?:추천|없[나냐음어을]|있[나냐음]|뭐)"
    r"|(?:다음|담)(?:에|엔|으로)?\s*(?:읽을|볼)\s*(?:거|책|작품|소설)(?:[을를])?\s*(?:좀\s*)?(?:골라|알려)"
    r"|추천\s*(?:좀|해\s*줘|해\s*주|부탁|받[아습음는]|바람|ㄱㄱ|점)"
    r"|(?:볼|읽을|할)\s*(?:거|게|것)\s*(?:가|이)?\s*없")
_REPORTED_SPEECH = re.compile(
    r"(?:(?P<writer>내가|제가|나는|저는|우리가|우리는|저희가|저희는)\s+)?"
    r"""(?:“[^”\n]*”|‘[^’\n]*’|"[^"\n]*"|'[^'\n]*'|「[^」\n]*」|추천\s*(?:좀|점))\s*"""
    r"(?:이?라고|라며|이라며|하고)\s*(?:하|해|했|말|물|묻|요청|부탁)")
# ... 이미 다 읽은 작품은 그 요청의 배경이 된다.
_FINISHED_TAIL_RE = re.compile(
    r"^(?:[을를은는이가도만]|까지|까진|만\s*)?\s*(?:(?:요즘|요새|이제|드디어|어제|오늘|방금|겨우|벌써|진짜|이미)\s*)*"
    r"(?:(?:정주행|완독|완주)\s*(?:을|를)?\s*(?:다\s*)?(?:끝[냈내났나]|했|함|완료|마쳤|마치|하고|해서)"
    r"|다\s*(?:읽[었어고은음]|봤|봄|보고|본|끝[냈내났나]|따라잡)"
    r"|끝까지\s*(?:다\s*)?(?:읽[었어고은음]|봤|봄|보고)"
    r"|최신\s*화까지\s*(?:다\s*)?(?:읽[었어고은음]|봤|봄|보고|따라잡)"
    r"|완결까지\s*(?:다\s*)?(?:읽[었어고은음]|봤|봄|보고|달렸|달리고))")


def _linked_in_post(fields, url) -> bool:
    return url in _authored_official_urls(fields) or any(
        url in official_urls_in_text(fields.get(ch) or "") for ch in ("comments", "ocr"))


# 흔한 시간 표현, 대명사, 의문사만으로는 이야기를 특정할 수 없다.
_NON_IDENTIFYING_CLUES = frozenset(
    "오늘 어제 내일 요즘 지금 이번 그때 다시 이제 아직 그냥 정말 진짜 무슨 어떤 어느 누구 뭐야 어떻게 "
    "이런 저런 그런 하나 모두 다른 여기 거기 그거 이거 저거 이유 때문 생각 계속 처음 마지막".split()
)


def _synopsis_word_keys(texts) -> set[str]:
    """겹치지 않는 단어마다 키 하나. 페이지와 글에 같은 어미 규칙을 쓴다."""
    keys = set()
    for text in texts:
        for word in re.findall(r"[가-힣A-Za-z0-9]+", re.sub(r"<[^>]{1,80}>|&[a-z]+;", " ", text or "")):
            word = word.casefold()
            stem = ALIAS_ENDING_RE.sub("", word)
            while len(base := PARTICLE_SUFFIX_RE.sub("", stem)) >= 2 and base != stem:
                stem = base
            keys.add(stem)
    return keys - GENERIC_STOP_ABBREV - GENERIC_ENTITY_NAMES - GENERIC_2CHAR_WORDS


def _title_core_in_post(title, channels) -> bool:
    """제목에서 연속된 두 단어 이상, 전체의 절반 이상이 글에 붙어 나온다."""
    words = [w for w in (norm_compact(w) for w in re.findall(r"[가-힣A-Za-z0-9]+", edition_text(title))) if w]
    need = max(6, (len("".join(words)) + 1) // 2)
    runs = {"".join(words[i:j]) for i in range(len(words)) for j in range(i + 2, len(words) + 1)}
    runs = {run for run in runs if len(run) >= need}
    return any(surface_spans(ch, runs) for ch in channels)


def _shortened_credit(token, name) -> bool:
    """`token`이 필명 `name`의 줄임인지 본다. 앞 음절들이거나, 순서를 지킨 첫 음절과 끝 음절이어야 한다."""
    if len(name) < 3 or not 2 <= len(token) < len(name) or token[0] != name[0]:
        return False
    if name.startswith(token):
        return True
    rest = iter(name)
    return token[-1] == name[-1] and all(ch in rest for ch in token)


def _writer_named(fields, credits, title) -> str:
    """한 화자의 절 안에서 지금 이야기하는 작품의 작가라고 밝혀야 한다."""
    key = norm_compact(edition_text(title))
    excluded = GENERIC_2CHAR_WORDS | GENERIC_ENTITY_NAMES | GENERIC_STOP_ABBREV | {key, ""}
    names = set(credits) - excluded
    channels = [fields.get(ch) or "" for ch in FIELDS]
    for clause in re.split(r"[\n.!;。…]+", "\n".join(channels)):
        if _OTHER_CREDIT_RE.search(clause):
            continue
        for m in re.finditer(r"\w+", clause):
            token = norm_compact(m[0])
            bare = re.sub(r"(?:입니다|이다|예요)$", "", token)
            forms = {token, bare, PARTICLE_SUFFIX_RE.sub("", bare)} - excluded
            full_name = bool(forms & names)
            if not full_name and not any(_shortened_credit(form, name) for form in forms for name in names):
                continue
            before, after = clause[:m.start()].strip(), clause[m.end():]
            # 명시된 주어가 이 제목이나 지시어인지 확인한다. 같은 글에서 함께 이야기했다는 이유로
            # 다른 제목에 붙은 작가 표기를 빌려 올 수 없다.
            subject = re.sub(r"(?:의\s*)?(?:글)?작가(?:명|님)?(?:는|가|은)?\s*[:：]?\s*$", "", before).strip()
            subject_key = PARTICLE_SUFFIX_RE.sub("", norm_compact(subject))
            if subject and norm_compact(subject) != key and subject_key not in (key, "이작품", "이소설", "이글", "이거", "이건", "이책"):
                continue
            answer = before != subject and re.fullmatch(r"\s*(?:이다|맞다)?\s*", after)
            if answer or _CREDIT_PREDICATE_RE.fullmatch(after):
                return "author" if full_name else "author_shortened"
            recurrence = _CREDIT_RECURRENCE_RE.match(after)
            if recurrence and not re.search(r"(?:다|(?<!더)라)(?:는|고|던)", after[recurrence.end():]):
                return "author" if full_name else "author_shortened"
    return ""


def _spaced(name):
    """붙여 쓴 이름을 띄어 쓴 꼴까지 찾는다. 왼쪽으로 더 긴 단어에 이어지면 제외한다."""
    return re.compile(r"(?<![가-힣A-Za-z0-9])" + r"\s*".join(map(re.escape, name)), re.I)


def _compact_names(names, minimum=2):
    found = {norm_compact(n) for n in names if n}
    return {n for n in found if len(n) >= minimum} - GENERIC_ENTITY_NAMES - GENERIC_2CHAR_WORDS


def _listed_after_post(post_day, product) -> bool:
    written, registered = publication_day(post_day), product_publication_day(product)
    return bool(written and registered and (registered - written).days >= 1)


def _work_is_cue_subject(before, names) -> bool:
    """소식 앞의 텍스트가 작품명으로 끝나고, 그 사이에 표지가 붙은 다른 주어가 없다."""
    for name in names:
        hits = list(_spaced(name).finditer(before))
        if not hits:
            continue
        gap = re.sub(r"^(?:이|가|은|는|도|의)(?=\s|$)", "", before[hits[-1].end():])
        tokens = gap.split()
        if len(tokens) <= 4 and not any(_SUBJECT_TOKEN_RE.fullmatch(t) and not _WRITER_SUBJECT_TOKEN_RE.fullmatch(t)
                                        for t in tokens):
            return True
    return False


def _announces_upcoming_release(fields, names=(), *, earlier_edition=False) -> bool:
    """글쓴이가 선택한 작품 자체의 입점이 임박했다고 하거나, 알려진 이전 판본이 없을 때는
    재개한다고 말한다. 등장인물, 다른 작품, 부정, 회상, 댓글은 소식으로 보지 않는다."""
    names = _compact_names(names)
    header = fields.get("title") or ""
    header_named = any(_spaced(n).search(header) for n in names)
    for channel in ("title", "body"):
        for clause in _CLAUSE_SPLIT_RE.split(fields.get(channel) or ""):
            if not clause.strip() or _NOT_ANNOUNCED_RE.search(clause):
                continue
            for pattern, resumption in ((_NEW_LISTING_RE, False), (_RESUMPTION_RE, True)):
                cue = pattern.search(clause)
                # 재개하는 연재는 이미 존재하는 판본이지 나중에 생긴 상품이 아니다.
                if not cue or resumption and earlier_edition:
                    continue
                before = clause[:cue.start()]
                if _work_is_cue_subject(before, names):
                    return True
                # 제목이 작품을 밝히고, 다른 주어가 없는 본문 문장이 곧 나온다고 말한다.
                if (channel == "body" and not resumption and not earlier_edition and header_named
                        and not _SUBJECT_TOKEN_RE.search(before)):
                    return True
    return False


def _cited_instalments(fields, anchors=(), foreign=()) -> Tuple[int, int]:
    """선택한 작품에 대해 언급된 가장 큰 권수와 화수. 작품명이 나온 줄이나, 제목이 작품을 밝힌 글에서
    따로 화제를 세우지 않은 댓글에서 읽는다. 다른 작품을 언급한 줄은 세지 않는다."""
    anchors = _compact_names(anchors)
    foreign = _compact_names(foreign) - anchors
    headline_named = any(a in norm_compact(fields.get("title") or "") for a in anchors)
    volume = episode = 0
    for ch in FIELDS:
        for line in (fields.get(ch) or "").splitlines():
            compact = norm_compact(line)
            if any(f in compact for f in foreign):
                continue
            elliptical = (ch in {"body", "comments"} and headline_named
                          and not any(_SUBJECT_TOKEN_RE.fullmatch(token) for token in line.split()))
            if not (elliptical or any(a in compact for a in anchors)):
                continue
            for number, unit in _CITED_INSTALMENT_RE.findall(line):
                if unit == "권":
                    volume = max(volume, int(number))
                else:
                    episode = max(episode, int(number))
    return volume, episode


def _holds_instalments(product, volume: int, episode: int) -> Optional[bool]:
    """언급된 회차를 담을 만큼 상품이 긴지 본다. 길이나 단위를 모르면 None.
    한 권에는 적어도 한 화가 있으므로 회차 수가 권 번호보다 작을 때만 짧다고 본다.
    화수는 연재 상품끼리만 비교한다."""
    count = product.get("chapter_count")
    if type(count) is not int or count <= 0:
        return None
    if volume and count < volume:
        return False
    if episode:
        if VOLUME_MARKER.search(product.get("title") or ""):
            return None
        return count >= episode
    return True


def _predicate_only_abbreviation(fields, decision, title, url) -> bool:
    """등록되지 않은 제목 축약이 모든 채널에서 다른 주어의 동사로만 쓰였다."""
    if decision.get("surface_grounding_reason") not in _ABBREVIATION_GROUNDINGS:
        return False
    clue = norm_compact(decision.get("matched_surface"))
    registered = {norm_compact(a) for key in ("product_aliases", "aliases", "l1_observed_alias_forms")
                  for a in decision.get(key) or ()}
    if len(clue) < 2 or clue in registered or not _PREDICATE_ENDING_RE.search(clue):
        return False
    channels = [fields.get(ch) or "" for ch in FIELDS]
    people = {norm_compact(n) for key in ("official_product_authors", "l1_authors", "authors", "product_characters")
              for n in decision.get(key) or ()} - GENERIC_ENTITY_NAMES - GENERIC_2CHAR_WORDS
    anchors = registered | people | {norm_compact(edition_text(title))}
    anchors -= {clue, ""}
    if any(url in official_urls_in_text(ch) or surface_spans(ch, anchors) for ch in channels):
        return False
    pattern = re.compile(r"\s*".join(map(re.escape, clue)), re.I)
    uses = 0
    for ch in FIELDS:
        for line in (fields.get(ch) or "").splitlines():
            line = _DC_APP_FOOTER_RE.sub("", line)
            for hit in pattern.finditer(line):
                uses += 1
                subject = _MARKED_SUBJECT_TAIL_RE.search(line[:hit.start()])
                # 어느 채널에서든 한 번이라도 이름으로 쓰였으면 판단을 검증기에 맡긴다.
                if not (subject and _CLAUSE_TAIL_RE.match(line[hit.end():])) or _CHOICE_NOUN_RE.search(subject[1]):
                    return False
    return uses > 0


def _award_weighs_other_work(header, body, selected, others) -> bool:
    """수상 문장이 다른 작품을 후보로 들거나, 글이 두 작품 가운데 하나를 고른다."""
    sentences = [c for text in (header, body) for c in _CLAUSE_SPLIT_RE.split(text) if c.strip()]
    known = sorted(selected | others, key=len, reverse=True)
    def bare(text):
        for name in known:
            text = _spaced(name).sub(" ", text)
        text = _CONTEST_LINK_RE.sub(" ", text)
        return "".join(token for token in text.split() if not _CONTEST_FILLER_RE.fullmatch(token))
    for sentence in sentences:
        cue = _AWARD_CONTEST_RE.search(sentence)
        if cue:
            for name in others:
                for hit in _spaced(name).finditer(sentence[:cue.start()]):
                    if not bare(sentence[hit.end():cue.start()]):
                        return True
    if _AWARD_CONTEST_RE.search(header):
        for sentence in sentences:
            mine = [hit for name in selected for hit in _spaced(name).finditer(sentence)]
            theirs = [hit for name in others for hit in _spaced(name).finditer(sentence)]
            if mine and theirs and (_CONTEST_CHOICE_RE.search(sentence) or any(
                    not bare(sentence[min(a.end(), b.end()):max(a.start(), b.start())]) for a in mine for b in theirs)):
                return True
    return False


def _different_writer(authored, known_authors, work_names):
    """작품 자체와 일반적인 문법 주어를 빼고, 작가로 밝혀진 이름을 찾는다."""
    generic = GENERIC_ENTITY_NAMES | GENERIC_2CHAR_WORDS | {
        "작가님", "글쓴이", "선생님", "본인", "누군가", "누구", "그사람", "소설가", "주인공",
        "이거", "저거", "작품", "소설", "시리즈", "스토리", "연재분", "번역가", "출판사",
    }
    for pat in (*EXPLICIT_AUTHOR_PATTERNS, WRITER_SUBJECT):
        for m in pat.finditer(authored):
            actor = norm_compact(m[1])
            if actor not in generic and actor not in work_names and actor not in known_authors:
                return True
    return False


def _shared_product_binding(product, keys, selected_authors, *, row_label, major_selected):
    """이 상품 때문에 강제 보류해야 하는지와, L1이 독립적으로 별칭을 공유하는지를 반환한다."""
    name = product["title"]
    credits = _author_credits(product.get("authors"))
    if DERIVATIVE_RIVAL.search(name) or selected_authors.keys() & credits.keys():
        return False, False
    aliases = {norm_compact(a) for raw in product.get("aliases") or () for a in re.split(r"[,/]", raw)}
    shared = bool(keys & aliases)
    local = bool(row_label and shared and credits and selected_authors and product.get("binding_verified")
                 and product.get("source_partition") not in {"official_platform_snapshot", "hybrid_m3_live_t2_verified"})
    if local:
        return True, True
    if not major_selected or official_product_platform(product["url"]) not in MAJOR_NOVEL_STORES:
        return False, False
    if shared:
        return True, False
    # Wave 31B: 스냅샷 제목이 단서로 시작하기만 하면 검색 결과일 뿐 공유 별칭이 아니다. 행 자체가 그 별칭을
    # 등록했거나 단서가 그 제목의 단어 경계에서 끝날 때만("AB CD"의 "AB") 경쟁작으로 본다.
    # 다음 단어 중간까지 이어지면("AB:CD"의 "ABC") 경쟁작이 아니다.
    words = [norm_compact(w) for w in re.split(r"[^0-9A-Za-z가-힣]+", edition_text(name)) if norm_compact(w)]
    stems = [PARTICLE_SUFFIX_RE.sub("", w) or w for w in words]
    boundaries = {work_title_key(name)}
    for parts in (words, stems):
        boundaries.update("".join(parts[:n]) for n in range(1, len(parts) + 1))
    if not row_label:
        return bool(keys & boundaries), False
    forms = {work_title_key(name), "".join(stems)}
    return any(form.startswith(k) for form in forms for k in keys), False


def _uncorroborated_snapshot(fields, decision, title, url, page, products):
    if "l1_authors" in decision or not (products or decision.get("t2_product_verified")):
        return False
    if decision.get("zero_stub_alternative"):
        return False  # Wave 38A: 글의 작가 단서가 동명 작품 대신 이 상품을 고른 근거다.
    key = work_title_key(title)
    collision = decision.get("homonym_conflict")
    if not (collision or len(key) <= 5 or re.fullmatch(r"[a-z]+", key)):
        return False
    channels = [fields.get(ch) or "" for ch in FIELDS]
    authored = "\n".join(fields.get(ch) or "" for ch in ("title", "body"))
    genre_only = re.search(r"(?:^|[\s(\[])(?:ts|bl|gl|판타지|로판|무협)\s*[)\]]|(?:완결\s*난|연재\s*중인)\s*\w+물", authored, re.I)
    if not (genre_only or (collision and len(norm_compact(authored)) <= len(key) + 4)):
        return False
    if specific_story_context(authored) and not re.search(r"(?:완결\s*난|연재\s*중인)\s*\w+물", authored):
        return False
    authors = set(_author_credits(a for r in products for a in r.get("authors") or ()))
    if any(url in official_urls_in_text(ch) or surface_spans(ch, authors) for ch in channels):
        return False
    meta = (page or {}).get("metadata") or {}
    if ((page or {}).get("status") == "verified" and canonical_official_url(meta.get("official_url")) == url
            and snapshot_matches_live_title(title, meta.get("verified_display_title"), url)):
        if not authors and any(surface_spans(ch, set(_author_credits([meta.get("author")]))) for ch in channels):
            return False
        if _synopsis_in_post(meta.get("synopsis"), key, channels):
            return False
    return True


def _synopsis_in_post(synopsis, title, channels):
    words = re.findall(r"[가-힣A-Za-z0-9]+", synopsis or "")
    fragments = {norm_compact("".join(words[i:i+3])) for i in range(len(words)-2)
                 if len("".join(words[i:i+3])) >= 10 and not any(norm_compact(w) in title for w in words[i:i+3])}
    return any(surface_spans(ch, fragments) for ch in channels)


def _substituted_title(fields, title, decision):
    """스냅샷 결과가 더 긴 합성어나 바뀐 주어를 이 작품으로 만들면 안 된다."""
    header = fields.get("title") or ""
    words = re.findall(r"[가-힣a-z0-9]+", edition_text(title).lower())
    if len(words) < 2:
        return False
    if "official_snapshot_prefix" in (decision.get("snapshot_match_types") or ()):
        prefix = words[0]
        first = re.match(r"\s*([가-힣a-z0-9]+)", header.lower())
        if first and len(prefix) >= 2 and first[1].startswith(prefix) and not surface_spans(first[1], {prefix}, particles_only=True):
            # 남은 합성어 전체가 상품 제목에 있을 때만 문법 어미를 뗀다.
            residue = re.sub(r"(?:으로|에서|은|는|이|가|을|를|도)$", "", first[1][len(prefix):])
            if residue and prefix + residue not in norm_compact(title):
                return True
    # 문장 틀은 같고 문법적 주어가 다르면 인용이거나 바꿔 쓴 말이다.
    before = re.findall(r"[가-힣a-z0-9]+", header.lower())
    if len(words) >= 5 and len(before) >= 4 and words[0] == before[0]:
        for i, word in enumerate(words[1:-2], 1):
            if len(word) <= 1 or word[-1] not in "이가은는":
                continue
            tail = norm_compact("".join(words[i+1:i+3]))
            if any(w[-1] in "이가은는" and PARTICLE_SUFFIX_RE.sub("", w) not in norm_compact(title)
                   and norm_compact("".join(before[j+1:])).startswith(tail) for j,w in enumerate(before[1:],1)):
                return True
    return False


def _headline_equation_comparison(header, decision, title, authors, characters) -> bool:
    """'[N1] [N2] 아님?'에서 지시어가 아닌 N1을 후보 표기 N2와 같다고 하는 꼴을 찾는다."""
    stripped = _CAPTION_PREFIX.sub("", header or "").strip()
    match = _EQUATION_ENDING_RE.search(stripped)
    if not match:
        return False
    lead = stripped[:match.start()].strip()
    if not lead:
        return False
    tokens = [t.strip(".,!~\"'‘’“”「」『』()[]") for t in lead.split()]
    tokens = [t for t in tokens if t]
    while tokens and tokens[0].casefold() in _EQUATION_OPENERS:
        tokens.pop(0)
    if len(tokens) != 2:
        return False
    n1, n2 = tokens[0].casefold(), tokens[1].casefold()
    if len(n1) < 2 or not (re.fullmatch(r"[가-힣a-z0-9]+", n1) and re.fullmatch(r"[가-힣a-z0-9]+", n2)):
        return False
    if n1 in _DEICTIC_SUBJECTS or PARTICLE_SUFFIX_RE.search(n1):
        return False

    plain_title = re.sub(r"^(?:\s*\[[^\]]+\]\s*)+", "", edition_text(title)).strip()
    base_title = headline_title_base(edition_text(title))
    raw_surfaces = (
        decision.get("matched_surface"),
        decision.get("decoded_post_phrase"),
        title,
        edition_text(title),
        plain_title,
        base_title,
        decision.get("title"),
        *(decision.get("aliases") or ()),
        *(decision.get("product_aliases") or ()),
        *(decision.get("l1_observed_alias_forms") or ()),
        *(decision.get("l1_abbreviation_surfaces") or ()),
    )
    candidate_surfaces: set[str] = set()
    for raw in raw_surfaces:
        ns = norm_compact(raw)
        if len(ns) >= 2:
            candidate_surfaces.add(ns)
            stem = PARTICLE_SUFFIX_RE.sub("", ns)
            if len(stem) >= 2:
                candidate_surfaces.add(stem)
    n2_norm = norm_compact(n2)
    n2_stem = PARTICLE_SUFFIX_RE.sub("", n2_norm) or n2_norm
    if n2_norm not in candidate_surfaces and n2_stem not in candidate_surfaces:
        return False

    work_terms = set(candidate_surfaces)
    for raw in (
        *authors,
        *(decision.get("authors") or ()),
        *(decision.get("l1_authors") or ()),
        *(decision.get("official_product_authors") or ()),
        *(decision.get("verified_page_authors") or ()),
        *characters,
        *(decision.get("characters") or ()),
        *(decision.get("product_characters") or ()),
    ):
        if not raw:
            continue
        ns = norm_compact(raw)
        if len(ns) >= 2:
            work_terms.add(ns)
            if len(ns) >= 4 and ns.endswith("이") and "가" <= ns[-2] <= "힣" and (ord(ns[-2]) - ord("가")) % 28:
                work_terms.add(ns[:-1])
        for part in re.findall(r"[가-힣a-z0-9]+", str(raw).casefold()):
            if len(part) >= 2:
                work_terms.add(part)
    for word in re.findall(r"[가-힣a-z0-9]+", edition_text(title).casefold()):
        if len(word) >= 2:
            work_terms.add(word)
            stem = PARTICLE_SUFFIX_RE.sub("", word)
            if len(stem) >= 2:
                work_terms.add(stem)
    return norm_compact(n1) not in work_terms


def _authored_scope_issue(fields, decision, title, url, mentioned, *, official_catalog=None):
    header, body = fields.get("title") or "", fields.get("body") or ""
    text = header + "\n" + body
    key = norm_compact(edition_text(title))
    authors = set(_author_credits(decision.get("official_product_authors", decision.get("authors"))))
    authors -= GENERIC_2CHAR_WORDS | GENERIC_ENTITY_NAMES | {key}
    episode = re.search(r"\d+\s*화|이번\s*화|최신\s*화|에피소드|결말|줄거리|복선|전개", text)
    characters = set(decision.get("product_characters") or ()) - authors - GENERIC_ENTITY_NAMES - GENERIC_2CHAR_WORDS
    clue = norm_compact(decision.get("matched_surface"))
    if _headline_equation_comparison(header, decision, title, authors, characters):
        return "headline_equation_comparison"
    if (decision.get("surface_grounding_reason") == "multi_content_word_overlap"
            and re.search(r"(?:안\s*나오나|나왔으면|없나)[\s?？!.~…ㅋㅎ]*$", header)):
        words = re.findall(r"[가-힣a-z0-9]+", edition_text(title).casefold())
        compounds = re.findall(r"[가-힣a-z0-9]+", header.casefold())
        for left, right in zip(words, words[1:]):
            if any(word.startswith(left) and word.find(right, len(left) + 1) >= 0
                   and not word.startswith(left + right) for word in compounds):
                return "distorted_title_hypothetical_wish"
    if clue and _body_comparison_only(header, body, clue, decision, key, url, authors, characters):
        return "body_comparison_baseline_only"
    if not episode and not specific_story_context(body) and not surface_spans(text, characters):
        habits = re.search(r"작가\s*(?:거|꺼|작품들|글들|소설들).*?(?:때마다|항상|늘|전부|전반|공통)", header)
        wish = re.search(r"(?:행복|건강)했으면|오래\s*살았으면|응원함", header)
        names_writer = bool(surface_spans(header, authors) or "작가" in header)
        personal_habit = names_writer and re.search(r"(?:작품들|작가\s*꺼|작가\s*거|글들?)\s*(?:볼|읽을)\s*때마다", header)
        if habits or personal_habit or (wish and names_writer):
            return "author_general_or_multi_work_focus"
    if NUMERIC_UNIT_TITLE.fullmatch(key):
        outlets = {m.lastgroup for m in PLATFORM_MENTION_RE.finditer(text)}
        # '12화' 같은 제목은 스스로 읽기 문맥이 될 수 없다.
        independent = re.sub(r"\s*".join(map(re.escape, key)), "", text, flags=re.I)
        reading = re.search(r"웹소설|소설|연재|정주행|독서|읽[었는고기어음다]|최신화|독후감|\d+\s*화", independent)
        if not (any(surface_spans(t, authors) for t in (header, body)) or url in official_urls_in_text(text)
                or (official_product_platform(url) in outlets and reading)):
            return "numeric_unit_title_uncorroborated"
    if len(mentioned) >= 2 and MULTI_WORK_FRAME.search(text):
        return "multi_work_author_co_mention"
    if marker := SIDE_NOTE.search(body):
        names = {norm_compact(n) for n in (title, decision.get("title"), decision.get("matched_surface"), *(decision.get("aliases") or ()),
                                           *(decision.get("characters") or ())) if n}
        names -= GENERIC_2CHAR_WORDS | GENERIC_ENTITY_NAMES
        def mentions(fragment):
            return bool(surface_spans(fragment, names) or url in official_urls_in_text(fragment))
        if (mentions(body[marker.end():]) and not mentions(header) and not mentions(body[:marker.start()])
                and not mentions(fields.get("ocr") or "")):
            return "side_note_only_mention"
    if (set(decision.get("snapshot_match_types") or ()) == {"official_snapshot_fts"}
            and not decision.get("t2_product_verified") and not decision.get("l1_binding_grounded")
            and _weak_fts_identity(fields, title, url, authors, official_catalog=official_catalog)):
        return "weak_l2_fts_common_word"
    return ""


def _body_comparison_only(header, body, clue, decision, title_key, url, authors, characters):
    # 독립적으로 근거가 확인된 이름만 비교 기준이 될 수 있다.
    aliases = {norm_compact(n) for n in (decision.get("product_aliases", decision.get("aliases")) or ())}
    names = ({title_key} | aliases) - GENERIC_ENTITY_NAMES - GENERIC_2CHAR_WORDS - {""}
    if decision.get("surface_grounding_reason") in {"title_wordstart_abbrev", "title_intraword_abbrev",
                                                    "title_2char_wordstart_abbrev", "title_initial_abbrev"}:
        names.add(clue)
    if clue not in names:
        stem = PARTICLE_SUFFIX_RE.sub("", clue)
        if stem not in names:
            return False
        clue = stem
    pattern = r"(?<!\w)" + r"\s*".join(map(re.escape, clue))
    matches = list(re.finditer(pattern, body, re.I))
    if len(matches) != 1:
        return False
    hit = matches[0]
    if not re.match(r"\s*(?:이후로|마냥|처럼|보다|만큼|때처럼|때도)(?:는|도)?(?![가-힣a-z0-9])", body[hit.end():], re.I):
        return False
    remaining = body[:hit.start()] + " " + body[hit.end():]
    return not (surface_spans(header, names | characters)
                or surface_spans(remaining, names | characters | authors)
                or url in official_urls_in_text(header + "\n" + body))


def _unspecific_derivative(fields, decision, title, url):
    authored = "\n".join(fields.get(ch) or "" for ch in ("title", "body"))
    cue = PARODY_CUE.search(authored)
    bracket = re.match(r"^\s*\[([^]]+)\]\s*(.+)", title)
    if not cue or not (bracket or PARODY_CUE.search(title)):
        return False
    source, subtitle = (bracket[1], bracket[2]) if bracket else PARODY_CUE.split(title, maxsplit=1)
    # 장르 태그만으로는 원작을 특정하지 못한다.
    if bracket and norm_compact(source) in {"ts", "bl", "gl", "일상", "판타지", "무협", "로맨스", "현판", "로판"}:
        return False
    channels = [fields.get(ch) or "" for ch in FIELDS]
    people = {norm_compact(n) for key in ("official_product_authors", "l1_authors", "authors", "product_characters")
              for n in decision.get(key) or ()} - GENERIC_ENTITY_NAMES - GENERIC_2CHAR_WORDS
    if any(url in official_urls_in_text(ch) or surface_spans(ch, people) for ch in channels):
        return False
    words = {norm_compact(w) for w in re.findall(r"[가-힣A-Za-z0-9]+", subtitle)}
    words -= GENERIC_STOP_ABBREV | GENERIC_2CHAR_WORDS | {"패러디", "팬픽", "창작", "소설", "2차"}
    # '패러디' 바로 앞에서 꾸미는 원작 축약은 원작만 가리킨다.
    qualifier = re.search(r"([가-힣A-Za-z0-9]+)\s*$", authored[:cue.start()])
    source_key = norm_compact(source)
    abbreviation = norm_compact(qualifier[1]) if qualifier else ""
    letters = iter(source_key)
    abbreviates_source = (len(abbreviation) >= 2 and abbreviation[:1] == source_key[:1]
                          and all(c in letters for c in abbreviation))
    source_in_post = bool(surface_spans(authored, {source_key}))
    alias_only = not source_in_post and abbreviation in set(decision.get("l1_observed_alias_forms") or ())
    if not (abbreviates_source or source_in_post or alias_only):
        return False
    words = {w for w in words if len(w) >= 2 and w not in source_key
             and not ((abbreviates_source or alias_only) and w in abbreviation)}
    return not any(surface_spans(ch, words) or surface_spans(ch, {norm_compact(title)}) for ch in channels)


def _weak_fts_identity(fields, title, url, authors, *, official_catalog=None, title_token_df=None, title_count=None):
    plain = re.sub(r"^(?:\s*\[[^\]]+\]\s*)+", "", edition_text(title))
    words = re.findall(r"[가-힣a-z0-9]+", plain.casefold())
    if len(words) < 2:
        return False
    channels = [fields.get(ch) or "" for ch in FIELDS]
    if any(url in official_urls_in_text(ch) or surface_spans(ch, authors) for ch in channels):
        return False
    tokens = {w for w in words if len(w) >= 2 and w not in GENERIC_2CHAR_WORDS | GENERIC_STOP_ABBREV}
    # 홀로 쓰인 짧은 첫 단어는 제목을 특정하는 앞부분이 아니다.
    prefixes = {norm_compact(plain), "".join(words[:2])}
    if words[0] in tokens:
        prefixes.update(words[0][:end] for end in range(4, len(words[0]) + 1))
    if any(surface_spans(ch, prefixes) for ch in channels):
        return False
    matches = set()
    for word in tokens:
        stem = PARTICLE_SUFFIX_RE.sub("", word)
        stem = stem if len(stem) >= 2 else word
        if any(surface_spans(ch, {word, stem}) for ch in channels):
            matches.add(stem)
    if len(matches) < 2:
        return True
    if len(matches) == 2:
        df_fn = title_token_df if callable(title_token_df) else getattr(official_catalog, "title_token_df", None)
        count_src = title_count if title_count is not None else getattr(official_catalog, "title_count", None)
        if callable(df_fn) and count_src is not None:
            n = int(count_src()) if callable(count_src) else int(count_src)
            if n > 0:
                idf_bits = sum(math.log2(n / max(1, int(df_fn(m)))) for m in matches)
                if idf_bits < FTS_TWO_TOKEN_MIN_IDF_BITS:
                    return True
    return False


def _weak_prefix_identity(fields, title, decision) -> bool:
    """정규화한 제목에서 차지하는 비중이 너무 작고 뒷받침도 없는 앞부분 전용 L2 일치를 거절한다."""
    if decision.get("l1_binding_grounded") or decision.get("t2_product_verified"):
        return False
    match_types = set(decision.get("snapshot_match_types") or ())
    if match_types != {"official_snapshot_prefix"}:
        return False
    plain = edition_text(title)
    title_norm = norm_compact(plain)
    if not title_norm:
        return False
    key = norm_compact(decision.get("matched_surface") or "")
    if key and not title_norm.startswith(key):
        stem = PARTICLE_SUFFIX_RE.sub("", key)
        key = stem if stem and title_norm.startswith(stem) else ""
    if not key or len(key) / len(title_norm) >= WEAK_PREFIX_MIN_COVERAGE:
        return False
    channels = [fields.get(ch) or "" for ch in FIELDS]
    if any(surface_spans(ch, {title_norm}) for ch in channels):
        return False
    pos = 0
    remaining_tokens: set[str] = set()
    for word in re.findall(r"[가-힣ㄱ-ㅎㅏ-ㅣa-z0-9]+", plain.casefold()):
        w_norm = norm_compact(word)
        start = pos
        end = pos + len(w_norm)
        pos = end
        if end <= len(key):
            continue
        if start < len(key):
            stem = PARTICLE_SUFFIX_RE.sub("", w_norm)
            if stem and len(stem) <= len(key) - start:
                continue
        if len(w_norm) >= 2:
            remaining_tokens.add(w_norm)
            stem = PARTICLE_SUFFIX_RE.sub("", w_norm)
            if len(stem) >= 2:
                remaining_tokens.add(stem)
    if remaining_tokens and any(surface_spans(ch, remaining_tokens) for ch in channels):
        return False
    return True


def _strip_dc_app_footer(text: str) -> str:
    return _DC_APP_FOOTER_RE.sub("", (text or "").strip()).strip()


_AUTHOR_CHANNELS = ("title", "body", "ocr")
_EDITION_MENTION_RE = re.compile(r"웹\s*소설\s*버전|구판|초판|개정판|단행본")

# 판매처 이름 뒤에 방향 조사와 완료된 도착 동사가 온다. 작품이 이제 그곳에 있다는 뜻이다.
_STORE_ARRIVAL_RE = re.compile(
    r"^(?:에|로|으로)\s*(?:와서|왔(?:다|네|음|어|길래|구나|더라|는데|으니)|넘어(?:와서|왔|옴)|들어(?:와서|왔|옴)"
    r"|올라(?:와서|왔|옴)|풀(?:려서|렸|림)|떴(?:다|네|음|어|길래|구나|더라|는데|으니)|이적했|이전했|이관됐)"
)
# 같은 절 어디에든 이 말이 있으면 도착은 조건, 질문, 부정, 희망, 지난 일이거나
# 그 판매처를 떠난 것이다.
_STORE_UNREALIZED_RE = re.compile(
    r"으면|다면|라면|려나|을까|ㄹ까|겠|길\s*바|언제|[?？][!?！？.\s]*$|(?:냐|나요|는지|ㄴ가|인가)\s*$"
    r"|만약|혹시|예전|이전에는|그때|당시|아니|아님|않|예정|기원|바라|가정|비유|처럼"
    r"|철수|내려|삭제|중단|접었|떠나|나갔"
)
_AUTHORED_CLAUSE_RE = re.compile(r"[^.!?。！？;\n]+[.!?。！？;]*")
# 주격·보조사 '이/가/은/는/도'가 붙은 단어, 또는 이 작품을 제쳐 두고 다른 것을 드는 구절.
_CLAUSE_OTHER_SUBJECT_RE = re.compile(r"[가-힣A-Za-z0-9]{2,}[이가은는도](?=\s)|말고|대신|빼고|아니라")


_DISTRIBUTION_UNREALIZED = re.compile(
    r"말고|아니|아님|아닌|못\s*(?:샀|삼|하|했|함|사|구매|결제)|안\s*(?:뜨|뜸|떴|들어|나오|구매|결제|했|함|하|되|됨)"
    r"|예정|언제|아직|기다(?!무)|옛날|예전|과거|전에는|당시|시절|종료|철수|내려갔|내려가|내렸|중단"
    r"|했었|됐었|하면|되면|으면|다면|나오면|들어오면|뜨면|했음\s*좋|희망|좋겠|바란|싶|않|없|불가"
)
_DISTRIBUTION_EVENT = re.compile(r"구매|결제|소장|대여|입점|출시|출간|판매|떴|떳|뜸|나왔|올라왔|어디서|있[나요음]")
_SUBSTORE = r"(?:북스|전자책|이북|단행본)"


def _distribution_store(text):
    """실현된 판매처 사건을 자기 절 안에서 연결한다. 짧은 댓글은 제목에 나온 판매처를 한정할 수 있다."""
    text = re.sub(r"(?<!\w)노북스", "노벨피아 북스", text)
    text = re.sub(r"(노벨피아|노피아|카카오페이지|카카페|시리즈|문피아|조아라)(?=북스|전자책|이북)", r"\1 ", text)
    if len({m.lastgroup for m in PLATFORM_MENTION_RE.finditer(text)}) != 1:
        return ""
    headline, _, body = text.partition("\n")
    supplement = re.match(rf"\s*{_SUBSTORE}(?:긴|이긴|임|인데|판|로|[^\w]|$)", body)
    for clause in re.finditer(r"[^.!?。！？,，;\n]+", text):
        part = clause[0]
        if _DISTRIBUTION_UNREALIZED.search(part):
            continue
        for store in PLATFORM_MENTION_RE.finditer(part):
            tail = part[store.end():]
            brand = re.match(rf"\s*{_SUBSTORE}(?:에서?|엔|로|으로|판|용|독점|구매|결제|재입점|[^\w]|$)", tail)
            if (brand and _DISTRIBUTION_EVENT.search(tail)
                    or re.match(r"(?:에서(?:도|만)?|로)\s*(?:구매|결제|대여|소장)(?:했|함|중)", tail)
                    or re.match(r"(?:에서?|엔|로|으로|에도)?\s*(?:다시\s*)?(?:재입점|재출시|회차\s*(?:구매|결제)|편당\s*구매)", tail)
                    or supplement and clause.start() < len(headline)
                    and re.match(r"(?:에서?|엔|에도)\s+.{0,50}?(?:떴|떳|뜸|올라왔|재입점|다시\s*왔)", tail)):
                return store.lastgroup
    return ""


def _instalment_illustrator(fields, title, url, receipt):
    """본문 삽화의 담당자를 묻는 반복 질문. 작가와 제목이 검증돼 있어야 한다."""
    if not isinstance(receipt, dict) or _snapshot_page_issue(
            {"title": title}, url, {"status": "verified", "metadata": receipt}):
        return False
    header, body = fields.get("title") or "", fields.get("body") or ""
    if re.search(r"웹툰|만화|각색|애니|드라마|영화|표지|커미션|의뢰|팬아트|팬픽|외주|삽화집|다른\s*작품", header + "\n" + body):
        return False
    author = norm_compact(receipt.get("author") or "")
    words = {w for w in _synopsis_word_keys([title]) if len(w) >= 2 and w != author}
    return bool(len(author) >= 2 and surface_spans(header, {author}, particles_only=True)
                and (norm_compact(title) in norm_compact(header)
                     or sum(w in norm_compact(header) for w in words) >= 2)
                and re.search(r"(?:삽화|일러(?:스트)?|그림).{0,12}(?:누가|누구|담당|그린\s*사람)|(?:누가|누구).{0,8}(?:그림|일러|삽화)", body)
                and re.search(r"(?:매\s*(?:화|회차|에피)|(?:회차|화|에피(?:소드)?)[마별](?:다|디|로)?\s*(?:하나|한\s*장|한\s*컷|씩|나오|들어|실리))", body))


def _background_work_issue(fields, title, writers, decision):
    header = fields.get("title") or ""
    body = _strip_dc_app_footer(fields.get("body") or "")
    key = norm_compact(edition_text(title))
    if len(key) < 4 or key in norm_compact(header) or decision.get("product_characters") and any(
            surface_spans(ch, _compact_names(decision["product_characters"])) for ch in (header, body)):
        return ""
    # 글쓴이가 작가 이력 질문에 답할 수 없는 이유를 대는 대목에만 작품이 나온다.
    question = re.fullmatch(r"\s*([\w가-힣]{2,20})\s*(?:작가)?\s*(?:뭐|무슨|어떤)?\s*(?:논란|사건|문제|사고)\s*(?:이|가)?\s*(?:있었|있|터졌)[가-힣]*\s*[?？!]*", header)
    if question and any(_same_writer(question[1], a) for a in writers) and re.fullmatch(
            re.escape(key) + r"(?:을|를)?(?:안(?:봐|읽어)|못(?:봐|읽어))서(?:잘)?"
            r"(?:몰라(?:요)?|모름|모르겠(?:다|네|어요|음|는데)?)[ㅋㅎㅠㅜ]*", norm_compact(body)):
        return "unread_work_writer_background"
    # 게시판 화제를 바꾸자고 하면서 쓴 변신 비유. 읽었다는 말은 없다.
    if (re.search(r"(?:떡밥|갤플|도배글)\s*(?:을|를)?\s*(?:밀어|밀자|갈아|갈자|바꿔|바꾸자|돌려|돌리자)", body)
            and re.search(re.escape(key) + r"(?:이|가)(?:되어|돼서|되어서|되자)", norm_compact(body))
            and norm_compact(body).count(key) == 1
            and not re.search(r"소설|연재|작품|작가|읽|정주행|주인공|결말|장면|반전|전개|대사|서사|복선|\d+\s*화", header + body)):
        return "figurative_board_topic"
    return ""


def _realized_store_arrival(fields, decision, final_title: str) -> str:
    """글쓴이가 선택한 작품이 도착했다고 말한 유일한 판매처를 반환한다. 제목과 본문에서만 읽는다."""
    if any(official_urls_in_text(fields.get(ch) or "") for ch in _AUTHOR_CHANNELS):
        return ""  # 글쓴이가 준 링크가 이미 상품을 밝힌다
    own = _registered_non_person_work_surfaces(decision or {}, final_title)
    if not own:
        return ""
    own_pats = _surface_patterns(own)
    other_pats = _surface_patterns(_other_work_surfaces(decision or {}, final_title, own))
    headline = str(fields.get("title") or "")
    headline_is_own = (any(pat.search(headline) for pat in own_pats)
                       and not any(pat.search(headline) for pat in other_pats))
    stores, realized = set(), set()
    for channel in ("title", "body"):
        for index, clause in enumerate(_AUTHORED_CLAUSE_RE.finditer(str(fields.get(channel) or ""))):
            text = clause.group(0)
            blocked = bool(_STORE_UNREALIZED_RE.search(text)) or any(pat.search(text) for pat in other_pats)
            for store in PLATFORM_MENTION_RE.finditer(text):
                stores.add(store.lastgroup)
                if blocked or not _STORE_ARRIVAL_RE.match(text[store.end():]):
                    continue
                before = text[:store.start()]
                named = [m.end() for pat in own_pats for m in pat.finditer(before)]
                if named:
                    # 판매처보다 작품이 먼저 나오고, 그 사이에 다른 것이 주어를 넘겨받지 않는다.
                    subject_free = not _CLAUSE_OTHER_SUBJECT_RE.search(re.sub(r"^[은는이가도]", "", before[max(named):]))
                else:
                    # 제목이 이 작품만 언급했고, 본문 첫 절에는 자기 주어가 없다.
                    subject_free = (channel == "body" and index == 0 and headline_is_own
                                    and not _CLAUSE_OTHER_SUBJECT_RE.search(before))
                if subject_free:
                    realized.add(store.lastgroup)
    return next(iter(realized)) if len(realized) == 1 and len(stores) == 1 else ""


# --- Wave 40A: 작품이 아직 들어오지 않은 판매처와 글이 밝힌 작가 ---
_UEV_BOUND_DECISIONS = ("store_edition_rebound", "store_cue_listing", "store_not_launched_listing", "explicit_author_listing",
                        "uncatalogued_exact_headline", "verified_alias_listing", "instalment_illustrator")
# 판매처 이름 뒤에서 입점을 기다리거나, 요청하거나, 없다고 말한다. 완료된 도착("입점했다", "들어왔네")과
# 지난 도착에 대한 질문("언제 들어왔냐")은 여기에 해당하지 않는다.
_STORE_PENDING_TAIL_RE = re.compile(
    r"^(?:에는|에도|에|으로|로|엔|은|는|도|쪽에|쪽)?\s*(?:(?:좀|제발|빨리|얼른|대체|도대체|그래서|진짜)\s*)*"
    r"(?:(?:입점|런칭|론칭|출시|출간|발매|오픈)\s*(?:(?:을|를|은|는|이|가|도|좀|만)\s*)?"
    r"(?:기다(?!렸|리던|린\s*보람)|존버|대기|예정|언제|안\s*(?:하|했|함|됐|됨|되)|아직|하면|되면|해\s*(?:줘|주라|주세요|주길|라)|기원|전(?:이|임|인|에)|미정)"
    r"|언제\s*(?:쯤\s*)?(?:오|와|옴|들어오|들어와|들어옴|나오|나와|나옴|풀리|풀려|풀림|뜨|떠|뜸|입점|런칭|론칭|출시|출간|넘어오|넘어와|넘어옴)"
    r"|(?:오|들어오|나오|풀리|뜨|넘어오|입점하|입점되)면(?=\s|$)"
    r"|(?:아직|아직도)\s*(?:안|못)\s*(?:들어|나오|나왔|왔|옴|풀|떴|뜸|입점)|미\s*입점)")
# 판매처 이름 뒤에서 작품이 그곳에 있다고 말한다.
_STORE_PRESENT_TAIL_RE = re.compile(
    r"^(?:에는|에도|에서도|에서|에|으로|로|엔|은|는|도)?\s*(?:(?:드디어|이제|방금|오늘|어제|벌써|이미|지금)\s*)*"
    r"(?:(?:입점|런칭|론칭|출시|출간|오픈)\s*(?:했|함|됐|됨|완료|하네|했네|되어|돼)"
    r"|들어왔|들어옴(?!\?)|넘어왔|올라왔|풀렸|풀림(?!\?)|떴|왔(?:다|네|음|어|구나|더라)|있(?:다|네|음|어|더라|던데)"
    r"|(?:에서|로)\s*(?:보는|읽는|봤|읽었|달리는|따라가는|결제|구매|소장))")
_STORE_WAIT_ENDED_RE = re.compile(
    r"(?:입점|런칭|론칭|출시|출간|발매|오픈)\s*(?:은|는|을|를)?\s*(?:언제\s*)?"
    r"(?:했|됐|되었|하였|완료|끝|(?:한|된)\s*(?:거|것|건|걸|지))"
    r"|(?:대기|존버|기다림)(?:가|도|는|이)?\s*(?:끝|종료|완료)")
_STORE_TURN_RE = re.compile(r"더니|다가|(?:는|인|했|던|었)데|지만|고\s*보니|[,，]")
_ARRIVAL_AFTER_WAIT_RE = re.compile(
    r"(?:올라|들어|넘어|나)?왔(?:네|음|다|어|더라|구나|군|지|길래|습니다|어요|$)|풀렸|떴|"
    r"(?:입점|출시|론칭|런칭|오픈|발매)\s*(?:함|됨|했|됐|완료)")
_STORE_NEW_SUBJECT_RE = re.compile(
    r"(?<!\w)(?:[가-힣A-Za-z0-9]{2,}(?:은|는|이|가|도)(?=\s|[,，]|$)|다른\s*(?:작품|소설|책)|외전|차기작|후속작|웹툰)")
_TIME_TOPIC_RE = re.compile(r"(?:어제|오늘|지금|이제|방금|그제|요즘|\d+(?:일|월|시|분)|\w+(?:날|요일|주|달))[은는도]")
_UNCERTAIN_ARRIVAL_RE = re.compile(r"[?？]|아니|아님|않|아직|(?:^|\s)(?:안|못)\s*(?=\w)|인\s*줄|(?:다면|으면|을까)")
# "시리즈" 앞에 와서 그 말을 판매처가 아니라 작품군이나 연작으로 만드는 단어.
_SERIES_AS_FRANCHISE_RE = re.compile(r"(?:(?<![가-힣])(?:이|그|저|이번|다음|후속|전체|해당|같은|무슨|어떤|원작|본편)|영화|게임|애니|만화|소설|작품|의)\s*$")
# 판매처 이름 앞에서, 그 절이 다른 판본이나 작가의 다른 작품 이야기임을 나타낸다.
_OTHER_SUBJECT_LEAD_RE = re.compile(r"차기작|신작|전작|후속|다른|외전|단행본|웹툰|만화|코믹|애니|드라마|영화|게임")
_DEICTIC_LEAD_RE = re.compile(
    r"(?<!\w)(?:이거|이건|그거|그건|이\s*작품|이\s*소설|이\s*글|얘|걔|근데|그런데|그래서|그러니까|아니|아|와|ㄹㅇ|진짜|제발|혹시|작가님|작가)"
    r"(?:은|는|이|가|도)?(?!\w)")
# 밝혀진 이름 주변에서 작가임을 부정·의심하거나 비교하려고 끌어온 표현.
_CREDIT_HEDGE_RE = re.compile(
    r"아니|아님|말고|처럼|같은|같이|같음|같다|같네|보다|비슷|느낌|스타일|풍(?:의|으로|이)|인\s*줄|인가|였나|이었나|맞나|맞냐|일걸|일듯|"
    r"인\s*듯|인\s*것\s*같|아닐|모르|헷갈|착각|vs|대신|빼고|전작|신작|차기작|후속작|다른\s*작품|[?？]|"
    r"맞(?:아|죠|지|음|나요|을까|는지|을지|는가|(?:는|던|을)\s*(?:거|건|것|게)\s*(?:인|가|지|야|냐|일|맞))|"
    r"일까|혹시|아마|추정|확실하지|이냐|인가요|인지|궁금|의문|"
    r"(?:안|못)\s*(?:했|한|함|하|해|됐|된|됨|되|바꿨|바뀜|썼|씀)")
_CREDIT_NOT_A_WRITER = frozenset({
    "작가", "작가님", "글작가", "원작자", "주인공", "히로인", "남주", "여주", "악역", "작품", "소설", "웹소설", "원작",
    "오늘", "어제", "내일", "이번", "최근", "요즘", "예전", "옛날", "지금", "다음", "처음", "마지막", "최고", "최악",
    "우리", "나", "내", "너", "그", "이", "저", "누구", "모두", "전부", "한국", "일본", "중국", "장르", "판타지", "무협",
    "로판", "현판", "대역", "대체역사", "독자", "갤러", "갤러리", "커뮤", "플랫폼", "출판사", "번역", "번역가", "표지", "일러",
})


def _clauses(text):
    return re.findall(r"[^\n.!?。！？;]+[.!?。！？;]*", str(text or ""))


def _launch_mentions(text):
    """기다림과 그 해소는 판매처와 주어가 같아야 한다."""
    stores = list(PLATFORM_MENTION_RE.finditer(text))
    for i, store in enumerate(stores):
        last = i + 1 == len(stores)
        before = text[stores[i - 1].end() if i else 0:store.start()]
        if i:
            before = _STORE_TURN_RE.split(before)[-1]
        tail = text[store.end():None if last else stores[i + 1].start()]
        # 기다림 자체에 붙은 조사("입점은", "기다리는")에서 나누지 않는다.
        wait = _STORE_PENDING_TAIL_RE.match(tail.rstrip(" .!?。！？;,，"))
        subject = None
        if wait:
            subject = next((m for m in _STORE_NEW_SUBJECT_RE.finditer(tail, wait.end())
                            if not _TIME_TOPIC_RE.fullmatch(m[0])), None)
        if subject:
            tail = tail[:subject.start()]
        yield store, before, tail.strip(" ,，"), bool(wait), last and not subject


def _arrival_after_wait(tail):
    """중간에 시간 부사가 끼어도 대조 뒤의 상태 변화를 읽는다."""
    if _STORE_WAIT_ENDED_RE.search(tail):
        return True
    transition = _STORE_TURN_RE.search(tail)
    if transition:
        report = tail[transition.end():]
        return bool(_ARRIVAL_AFTER_WAIT_RE.search(report) and not _UNCERTAIN_ARRIVAL_RE.search(report))
    return False


def _stores_awaiting_launch(fields, names) -> set:
    """Wave 40A: 글이나 댓글이 선택한 작품이 아직 들어오지 않았다고 말한 판매처들.

    판매처 이름과 같은 절에서 입점을 기다리거나("시리즈 입점 기다린다"), 언제 오는지 묻거나
    ("시리즈 언제 오냐"), 없다고 말해야 한다. 그 절에서 판매처 앞에 이 작품이 아닌 주어가 나오면
    안 된다. 글이 어느 절에서든 이미 들어왔다고도 말한 판매처는 기다리는 곳으로 보지 않는다.
    `names`: 선택한 작품의 표기들."""
    own = [_spaced(n) for n in sorted(_compact_names(names), key=len, reverse=True)]
    pending, present = set(), set()
    for channel in ("title", "body", "comments"):
        # 생략된 주어는 문장 경계를 넘어 이어질 수 있지만 다른 댓글로는 이어지지 않는다.
        for line in str(fields.get(channel) or "").splitlines():
            clauses = _clauses(line)
            for i, clause in enumerate(clauses):
                text = re.sub(r"""[〈〉《》「」『』<>'"‘’“”\[\]]""", "", clause)
                text = re.sub(r"(?<=[은는이가도])\s*[,，]\s*", " ", text)
                for pattern in own:
                    text = pattern.sub(" 이거", text)
                for store, before, tail, wait, can_continue in _launch_mentions(text):
                    if store[0] == "시리즈" and _SERIES_AS_FRANCHISE_RE.search(before):
                        continue
                    lead = _DEICTIC_LEAD_RE.sub(" ", before)
                    if _CLAUSE_OTHER_SUBJECT_RE.search(lead + " ") or _OTHER_SUBJECT_LEAD_RE.search(before):
                        continue
                    if ((_STORE_PRESENT_TAIL_RE.match(tail) and not _UNCERTAIN_ARRIVAL_RE.search(tail))
                            or (wait and _arrival_after_wait(tail))):
                        present.add(store.lastgroup)
                        continue
                    if wait and len(norm_compact(lead)) <= 4:
                        following = clauses[i + 1].strip() if can_continue and i + 1 < len(clauses) else ""
                        if not (_STORE_PRESENT_TAIL_RE.match(following) and not _UNCERTAIN_ARRIVAL_RE.search(following)):
                            pending.add(store.lastgroup)
    return pending - present


_EDITION_REQUESTS = {
    "volume": re.compile(r"단행(?:본)?|전자책|[eE]\s*북"),
    "side_story": re.compile(r"외전"),
    "revised": re.compile(r"개정(?:판|본)"),
    "serial": re.compile(r"연재본|회차\s*구매"),
}
_READ_EDITION = re.compile(r"볼\s*만|어디(?=서|에|로|\s*(?:있|팔|보|구매|사|[?？]|$))|구매|살까|읽을|결제|보려|사려|수록|포함|찾는|찾아|보고\s*싶")
_OTHER_STORE_TOPIC = re.compile(r"비교|(?:^|\s)vs(?:\s|$)|둘\s*중|갈아타|다른\s*작품|여담|사족", re.I)


# --- Wave 45 (P0-1): 글쓴이가 쓰는 판매처와 결속된 상품 주소의 대조 ---
# 작품 판정은 유지한다. 상품 링크, 간소 검수 경로, 첫 회차 배지만 미룬다.
_NAME_MASK = "\u2592"
_STORE_USE_PARTICLE = re.compile(r"(?:에서(?:는|도|만)?|에선|으로|로)(?![가-힣])")
_STORE_OWN_USE = re.compile(r"무료분|결제|소장|대여|구매|정주행|다\s*읽|읽(?:었|고|는|음|다|던)|보는\s*(?:중|데)|보고\s*있")
_STORE_OWN_PAYMENT = re.compile(r"결제|구매|소장|대여")
# 글쓴이가 끝냈거나 계속 중이라고 말한 결제. 명사에 완료·진행 어미가 붙은 꼴이다.
_STORE_OWN_PAYMENT_DONE = re.compile(
    r"(?:결제|구매|소장|대여)(?:를|을|도|까지|는|은|만)?\s*"
    r"(?:했|함|해서|해버|해\s*(?:놓|놨|둔|뒀)|하고|하면서|한\s*(?:거|게|것|건|김에|뒤|후|다음|보람)|중|완료)")
# 서술어로 쓰인 읽기나 결제. 명사만 있으면("결제 오류", "무료분 풀림") 글쓴이의 이용이 아니다.
_STORE_USE_PREDICATE = re.compile(
    r"정주행|다\s*읽|읽(?:었|고|는|음|다|던)|보는\s*(?:중|데)|보고\s*있|" + _STORE_OWN_PAYMENT_DONE.pattern)
# 글쓴이가 선택한 작품을 지금 이용한다고 긍정한 것이 아닌 경우. 다른 시점, 계획, 조건, 희망, 부정,
# 비교, 판매처·매체 이동, 다른 읽을 곳, 두 번째 작품, 다른 사람의 이용이 해당한다.
# 한 문장 단위 안에서만 읽고 글 전체에 걸쳐 읽지 않는다.
_STORE_USE_SET_ASIDE = re.compile(
    r"비교|차이|말고|대신|이동|이전|옮기|옮겼|옮김|넘어[가갔와왔옴]|갈아[타탔]|전환|환승|둘\s*중|어느\s*(?:쪽|서점|플랫폼)"
    r"|(?:^|\s)vs(?:\s|$)|(?<!생각)(?<!기대)(?<!예상)(?<=[가-힣])보다(?![가-힣])|낫(?:다|네|냐|지|겠|더|고)|나음"
    r"|바꾸|바꿔|바꿨|바꿈|종이책|실물\s*책|도서관|대출|빌[려렸린림]"
    r"|다른\s*(?:작품|소설|책|글|거)|딴\s*(?:작품|소설|책|글|거)|전작|후속작|후속편|속편|차기작|이전\s*작|다음\s*작|같은\s*작가"
    r"|(?:친구|지인|동생|누나|언니|오빠|엄마|아빠|어머니|아버지|부모님|아내|와이프|남편|여친|남친|동료|선배|후배|조카|타인"
    r"|남들|다들|사람들|애들|독자들|갤러들|누군가)(?:이|가|은|는|도|께서)(?![가-힣])"
    r"|(?<![가-힣])(?:형(?:이|은|도)|남(?:이|도)|딸(?:이|은|도)|아들(?:이|은|도)|누가)(?![가-힣])"
    r"|예전|옛날|과거|당시|시절|했었|었었|전에는|(?<![가-힣])전에(?![가-힣])|작년|지난\s*(?:달|주|해|번)|저번\s*(?:달|주|에)"
    r"|\d+\s*년\s*전|몇\s*년\s*전|한때|하차|접었|접음|그만\s*(?:봄|뒀|둠|둔|읽|보)"
    r"|나중에|예정|언젠가|내일|모레|다음\s*(?:주|달)|조만간"
    r"|만약|만일|(?:있|나오|들어오|풀리|올라오|뜨|되|하|보|읽|사)면|다면|더라면|[았었였했]으면"
    r"|(?:읽고|보고|사고|하고)\s*싶|(?:해|봐|사|읽어)도\s*(?:됨|되|될|괜찮)"
    r"|(?:읽을|볼|살|지를|결제할|구매할|소장할|대여할|할)\s*(?:까|지|생각|예정|계획|듯|거|것|게|건|겁|꺼|껀)"
    r"|(?<![가-힣])(?:안|못)\s*(?:했|함|한(?![가-힣])|하(?:고|는|지|겠)|봄|봐|본(?![가-힣])|봤|보(?:고|는|게)"
    r"|읽(?:음|었|는|어|고|을)|샀|삼(?![가-힣])|사(?:고|서|는)|질렀|지름|결제|구매|소장|대여)"
    r"|적\s*(?:이|은|도)?\s*없|지는?\s*(?:않|못\s*[했함한하])"
    r"|아님|아닌|아닙|아니(?:라|다|고|야|었|지|냐|네|에요|예요)|(?:결제|구매|소장|대여)\s*(?:는|은|도|를|을)?\s*(?:없|말)"
    # 전해 들은 말, 의도, 다른 독자를 설명하는 이용.
    r"|[다라](?:던데|더라|길래)|(?:했|한)대(?![가-힣])|(?:하|보|읽으|사|지르)려(?:고|는|다)|해야(?:지|겠|함|됨|하)"
    r"|(?:인|는|한|던)\s*(?:사람|분|애|놈|갤러)(?:들)?(?![가-힣])", re.I)
# 이용을 묻거나 질문을 인용한 것. 아무것도 긍정하지 않는다.
_STORE_USE_ASKED = re.compile(
    r"[?？]|냐고|(?:했|였|었|았|봤|샀)(?:냐|나요?(?![가-힣])|니(?![가-힣])|는지|던가)|(?:하|한|했)는지")
# 제외된 문장은 이용이나 그 진술 자체를 말할 때만 글쓴이의 이용을 취소한다.
_STORE_USE_TOPIC = re.compile(
    r"결제|구매|소장|대여|대출|정주행|무료분|읽|봤|봄(?![가-힣])|보는|보고\s*있|본(?![가-힣])|샀|지름|질렀"
    r"|빌[려렸린림]|하차|얘기|이야기")
# 읽기 외의 행위로 끝나는 판매처 문장은 뒤 문장의 이용을 열어 주지 않는다.
_STORE_OTHER_ACT = re.compile(r"공지|이벤트|검색|랭킹|순위|배너|광고|홍보|알림|프로모션|확인(?:함|했|해)")
# 뒤 문장에 다른 장소·매체가 나오거나, 현재로 화제를 돌려 앞의 상태를 끝내는 경우.
_STORE_OTHER_VENUE = re.compile(
    r"도서관|종이책|단행본|이북|[eE]\s*북|전자책|웹툰|만화|코믹|실물|텍본|서점|대출|빌[려렸린림]"
    r"|(?:지금|현재|요즘|이제)[은는]")
# '시리즈' 앞에 작품, 매체, 창작자, 소유격, 관형사가 오거나 뒤에 몇 부인지나
# 형제 작품이 오면 그 작품의 연작이지 판매처가 아니다.
_SERIES_AS_WORK_SET = re.compile(
    r"(?:" + _NAME_MASK + r"|영화|게임|애니|만화|소설|작품|웹툰|작가(?:님)?|감독(?:님)?|[가-힣]의"
    r"|(?:작가|저자|감독|원작자)(?:님)?\s+[가-힣A-Za-z0-9_·-]{1,12}"
    r"|(?:^|\s)(?:이|그|저|본|이번|같은|해당|전체))\s*$")
_SERIES_PART_AHEAD = re.compile(
    r"(?:에서(?:는|도|만)?|에선|의|은|는|도|중|중에)?\s*"
    r"(?:제?\s*\d+\s*(?:부(?!터)|탄|기(?![가-힣]))|[일이삼사오]부(?!터)|전작|후속작|신작|스핀오프|첫\s*작|마지막\s*(?:편|권|작))")
# 한 판매처에서만 파는 단위. 완료된 결제 옆에 수량이 붙어야 한다.
_STORE_PAYMENT_UNITS = {"naver_series": "쿠키", "joara": "딱지", "munpia": "골드"}
_UNIT_PAID = r"(?:구웠|구워서|구움|질렀|지름|썼|씀|결제|샀|삼|태웠|태움|충전|박았)"
_UNIT_UNREALIZED = re.compile(r"\s*(?:으면|다면|더라면|을까|려고|예정|하(?:면|려|고\s*싶)|할(?:까|지|\s|$)|해야|지\s*(?:않|못|말))")
_UNIT_NEGATED = re.compile(r"(?:안|못)\s*(?:구[웠워움]|질렀|지름|썼|씀|결제|샀|삼|태[웠움]|충전|박았)")


def _mask_work_names(text, names):
    for name in sorted(names, key=len, reverse=True):
        text = _spaced(name).sub(lambda m: _NAME_MASK * len(m[0]), text)
    return text


def _stated_stores(masked):
    """텍스트에 나온 판매처. 작품의 연작을 뜻하는 '시리즈'는 뺀다."""
    return [m for m in PLATFORM_MENTION_RE.finditer(masked)
            if not (m[0] == "시리즈" and (_SERIES_AS_WORK_SET.search(masked[:m.start()])
                                        or _SERIES_PART_AHEAD.match(masked[m.end():])))]


def _comment_unit_stores(text):
    stores = set()
    for store, unit in _STORE_PAYMENT_UNITS.items():
        for m in re.finditer(rf"(?:{unit}\s*\d+\s*개?|\d+\s*{unit})[^.!?\n]{{0,10}}?{_UNIT_PAID}", text):
            if not (_UNIT_UNREALIZED.match(text[m.end():]) or _UNIT_NEGATED.search(m[0])):
                stores.add(store)
    return stores


def _statement_units(segment):
    """한 구간의 문장들과 그 위치. 끝 문장부호는 그 문장에 포함한다."""
    return [(m.start(), m.end(), m[0]) for m in re.finditer(r"[^\n.!?。！？]+[.!?。！？]*", segment) if m[0].strip()]


def _unit_affirms(text):
    return not (_STORE_USE_SET_ASIDE.search(text) or _STORE_USE_ASKED.search(text))


# 판본이나 구독은 이름을 가린 제목과 본문으로만 확정할 수 있다.
# 이용과 결제에는 기존 판매처 어휘를 그대로 쓴다.
_SERIES_PART_BEFORE = re.compile(r"(?:\d+|[일이삼사오])\s*(?:부|탄|기|권|편)\s*$")
_SERIES_RELEASE = re.compile(
    r"(?:에서|에|로)[^.!?。！？\n]{0,22}?(?:(?P<odds>(?:올라)?올[ \t]*확률)|[떴떳]다|올라왔|"
    r"업로드[ \t]*(?:됐|되었|(?:됨|했다|함|완료|중)(?![가-힣]))|풀렸|연재[ \t]*시작(?![가-힣]))")
_RELEASE_BLOCKED = re.compile(
    r"금지|불가|안\s*(?:됨|돼|되)|못\s*함|좀\s*해|미정|보류|중지"
    r"|(?:완료|시작|업로드|출시|공개|연재|런칭|오픈)\s*"
    r"(?:전(?![가-힣])|전(?:임|이|인|입|에|엔|까지|부터|날)|이전|직전|대기|예정)"
    r"|(?:됐|되었|왔|렸)(?:으면|을까|냐|나요|는지|대)|(?:완료|시작|중)(?:하면|되면)")
_NOVELPIA_ACTIVE = re.compile(
    r"(?<!\w)(?:노벨피아|노피아|놉피아)(?:를|에서|의)?\s*(?:플러스\s*)?"
    r"(?:해지(?:를)?\s*못(?:하|함|해|했|(?=\s|$))|(?:구독|정기\s*결제)(?:을|를)?\s*"
    r"(?:(?:중|중이라|유지|함|했음)(?![가-힣])|하고\s*있))")
_EXTRA_STORE = re.compile(
    r"(?<!\w)(?:(?P<toptoon>탑툰)|(?P<novelpia>노벨피아|노피아|놉피아)|"
    r"(?P<other_webtoon>네이버\s*웹툰|카카오\s*웹툰|레진코믹스|투믹스|봄툰))")
# 판본 이름만으로는 각색작이 존재한다고 주장한 것이 아니다.
_TOPTOON_EDITION = re.compile(
    r"(?<!\w)탑툰(?:(?:에서|에|으로)?[ \t]*(?:연재[ \t]*(?:(?:중|시작|함)(?![가-힣])|하고)|나왔|올라왔|보고\s*있)"
    r"|[ \t]*(?:판|버전)(?:은|이|을)?[ \t]+(?:\d+화[ \t]*)?"
    r"(?:보고[ \t]*있|봤|봄(?![가-힣])|읽었|나왔|올라왔|(?:작화|그림체|연출|스토리)(?:가|이|는|은)?[ \t]*"
    r"(?:아쉽|좋|별로|구리|예쁘)(?:다|네|음|군|습니다|아요|더라)?(?![가-힣]))"
    r"|만\s*(?:말아먹|망하|망했))")
_OTHER_SUBSCRIBER = re.compile(
    r"(?<![가-힣])(?:(?:내|우리|제)\s*)?"
    r"(?:형|누나|언니|오빠|동생|엄마|아빠|어머니|아버지|부모님|아내|와이프|남편|딸|아들|여친|남친|"
    r"사촌|친척|(?:외)?삼촌|이모|고모|형부|매형|제부|처남|올케|시누이|조카|룸메(?:이트)?|애인|"
    r"(?:남자|여자)?친구|지인|(?:직장\s*)?동료|회사\s*사람|주변|선배|후배|타인|남들|다들|"
    r"사람들|애들|독자들|갤러들|누군가)(?:들)?(?:이|가|은|는|도|께서|임|이다|이야|인데|만)?(?![가-힣])")
_SUBSCRIPTION_ENDED = re.compile(
    r"(?:해지|탈퇴|취소|만료|종료|중지|중단)(?:를|도)?\s*(?:됨|됐|되었|했|함|완료|중)|끊(?:음|었|기)|끝(?:남|났)")
_TOPTOON_EXCLUDED = re.compile(
    r"(?:다른|딴)\s*(?:작품|소설|책|글|거|만화|웹툰|애니|게임)"
    r"|사실\s*무근|루머|가짜|기획|준비|검토|논의|계획|가능성")
_CONFLICT_EXCLUDED = re.compile(
    r"""["'“”‘’「」『』《》]|[다라]고|[다라]던|[다라]더|[다라]며|[다라]는|[다라]네|듣기로|들었|들음|소문|카더라|피셜"""
    r"|(?:해|만들어|내|올려|풀어|제작해|연재해)\s*(?:줘요?|주세요|주라|주셈|주길|줬으면|주시길)|주세요|부탁|요청"
    r"|희망|기원|기대|바라|바래|원함|원해|원한|나오길|올라오길|뜨길|됐으면|나왔으면|좋겠|소원"
    r"|(?:제작|각색|웹툰화|만화화|단행본화)\s*(?:해|하|을|를|은|는|이|가|요청|희망|기원|기획|준비|검토|예정|확정|소식|발표|단계|중|가능성)"
    r"|실패|무산|하지\s*마|말아(?!먹)|된대|래요?(?![가-힣])|한단"
    r"|vs|보다|둘\s*다|다른\s*(?:작|웹툰)|타작|딴\s*작|친구|지인|동생|형이|누가|남이|너(?:가|는)|니가"
    r"|이미\s*해지|해지(?:를)?\s*(?:한|할)|구독\s*(?:취소|종료|했었)"
    r"|(?:안|못)\s*(?:올|뜨|[떳떴]|풀|보|봄|본|봤|봐|읽|구독|업로드|연재|해지|함|했)|않|없|아니|아님|아닌|말고"
    r"|왔대|렸대|[떳떴]대|대요|했대|한대|이래|말했|그랬"
    r"|이면|라면|다면|했으면|했을|중단|중이었|했더니|할까|하던데|한다던|인듯|듯하다"
    r"|[았었]던|했었다|했는데\s*지금|예전|어제|옛날|가정|거짓|구라|오보|취소|철회", re.I)


def _post_conflict(post, target, edition_format):
    stores = _stated_stores(post)
    named = {m.lastgroup for m in stores} | {m.lastgroup for m in _EXTRA_STORE.finditer(post)}
    if len(named) != 1 or target in named:
        return None
    stated = next(iter(named))
    # 시각 표현은 도착 확률을 말할 때 유효하다. 해지하지 못한다는 말은 유지한다는 뜻이다.
    context = re.sub(r"\d+\s*시\s*땡하면|해지(?:를)?\s*못(?=하|함|해|했)", " ", post)
    if _CONFLICT_EXCLUDED.search(context) or _STORE_USE_SET_ASIDE.search(context):
        return None
    if stated in ("naver_series", "toptoon") and _RELEASE_BLOCKED.search(context):
        return None
    if stated == "naver_series":
        for m in stores:
            if not m[0].endswith("시리즈") or (m[0] == "시리즈" and _SERIES_PART_BEFORE.search(post[:m.start()])):
                continue
            release = _SERIES_RELEASE.match(post, m.end())
            if not release or _SERIES_PART_AHEAD.match(re.sub(r"^(?:에|로)", "", post[m.end():])):
                continue
            if release["odds"] or not _STORE_USE_ASKED.search(post):
                return STORE_RELEASE_CONFLICT, stated, target
    elif not _STORE_USE_ASKED.search(post):
        if stated == "novelpia" and not _OTHER_SUBSCRIBER.search(post):
            # 이 문장이나 뒤 문장에서 해지를 끝냈으면 유지보다 우선한다.
            for start, _, unit in _statement_units(post):
                if _NOVELPIA_ACTIVE.search(unit) and not _SUBSCRIPTION_ENDED.search(post, start):
                    return STORE_RELEASE_CONFLICT, stated, target
        if (stated == "toptoon" and edition_format != "webtoon" and not _STORE_OTHER_ACT.search(post)
                and not _TOPTOON_EXCLUDED.search(post) and _TOPTOON_EDITION.search(post)):
            return EDITION_PLATFORM_CONFLICT, stated, target
    return None


def product_store_deferral(title, body, comment_records, url, names=(), *, other_works=False, edition_format=None):
    """상품 주소를 글별 검수까지 미뤄야 하면 (코드, 언급된 판매처, URL의 판매처)를 반환한다.

    누구의 말을 세는가(Wave 45 수선, 검토 A1):
    - 글쓴이의 진술은 제목과 본문, 그리고 `_comment_speaker_roles`가 `same_author_verified`로 표시한
      댓글이다. 닉네임만 같거나 익명, 타인, 미상인 화자는 글쓴이로 보지 않는다.
    - 글이 한 구간이고 확인된 댓글은 저마다 별개 구간이다. 서로 다른 구간의 판매처 단어와
      이용 단어를 합치지 않는다.

    진술 단위(검토 D1): 한 구간을 문장 단위로 읽는다. 서술어와 그 화자, 긍정·부정, 시점, 장소를
    모두 같은 문장 안에서 판단한다.
    - 과거, 계획, 조건, 희망, 부정, 비교, 이동, 다른 장소, 다른 작품, 다른 사람을 나타내는 표현이
      있거나 질문이거나 질문을 인용한 문장은 아무것도 긍정하지 않는다. 이중 부정도 부정처럼 제외한다.
    - 이런 문장이 이용("사실 구매 안 했음", "동생이 읽는 중")이나 진술 자체("작년 얘기임")를 말할 때만
      글 전체를 제외한다. 무관한 문장("전작도 좋았음")과 질문은 글 전체를 제외하지 않는다.
      근거가 확인된 두 번째 작품(`other_works`)이 있으면 항상 제외한다.
    - 경로 1(판매처 불일치): 긍정 문장에 장소 조사가 붙은 판매처가 있고 같은 문장에 이용 서술어가 있다.
      같은 구간의 뒤 문장이 이용을 이어받으려면 다음을 모두 만족해야 한다. 판매처 문장이 다른 행위(공지,
      이벤트, 검색)로 끝나지 않는다. 사이 문장이 다른 판매처·장소·매체로 넘어가지 않는다. 이용 서술어가
      처음 나온 뒤 문장이 그 이용을 긍정하고 다른 장소를 언급하지 않는다.
    - 경로 2(댓글 결제): 끝냈거나 진행 중인 결제는 제목이나 본문의 긍정 문장만 알릴 수 있다. 확인된
      댓글의 "구매함"만으로는 열리지 않는다. 다른 댓글러는 판매처를 지정하거나 다른 주소를 고르지
      못한다. 그 댓글에 나온 판매처 전용 결제 단위는 결속된 주소를 불확실하게 만들 뿐이다.
    """
    target = official_product_platform(url or "")
    if not target:
        return "", "", ""
    records = [r for r in comment_records or () if isinstance(r, dict) and r.get("text")]
    compact = _compact_names(names)
    post = _mask_work_names(str(title or "") + "\n" + str(body or ""), compact)
    verified = [str(r["text"]) for r in records if r.get("same_author_verified") is True]
    segments = [post, *(_mask_work_names(text, compact) for text in verified)]
    units = [_statement_units(segment) for segment in segments]
    if other_works or any(_STORE_USE_SET_ASIDE.search(text) and _STORE_USE_TOPIC.search(text)
                          for segment in units for _, _, text in segment):
        return "", "", target
    stores, used = set(), set()
    for segment, sentences in zip(segments, units):
        for m in _stated_stores(segment):
            stores.add(m.lastgroup)
            at = next((i for i, (start, end, _) in enumerate(sentences) if start <= m.start() < end), None)
            if at is None or not _STORE_USE_PARTICLE.match(segment[m.end():]) or not _unit_affirms(sentences[at][2]):
                continue
            if _STORE_USE_PREDICATE.search(sentences[at][2]):
                used.add(m.lastgroup)
            elif not _STORE_OTHER_ACT.search(sentences[at][2]):
                for _, _, later in sentences[at + 1:]:
                    elsewhere = (_STORE_OTHER_VENUE.search(later)
                                 or any(s.lastgroup != m.lastgroup for s in PLATFORM_MENTION_RE.finditer(later)))
                    if _STORE_USE_PREDICATE.search(later):
                        if not elsewhere and _unit_affirms(later):
                            used.add(m.lastgroup)
                        break
                    if elsewhere:
                        break
    own_units = {s for text in verified for s in _comment_unit_stores(text)}
    named = stores | own_units
    if len(named) == 1:
        stated = next(iter(named))
        if (own_units or used) and stated != target:
            return STORE_USE_MISMATCH, stated, target
    if not named and any(_STORE_OWN_PAYMENT_DONE.search(text) and _unit_affirms(text) for _, _, text in units[0]):
        comment_units = {s for r in records if r.get("same_author_verified") is not True
                         for s in _comment_unit_stores(r["text"])}
        if len(comment_units) == 1 and target not in comment_units:
            return COMMENT_PAYMENT_UNCERTAIN, next(iter(comment_units)), target
    return _post_conflict(post, target, edition_format) or ("", "", target)


def _product_defer_note(fields, post, title, url, decision, *, edition_format=None):
    """실시간 투영과, 저장된 행의 이후 리플레이가 함께 읽는 사유 줄."""
    names = [title, edition_text(title), decision.get("matched_surface"), *(decision.get("product_aliases") or ()),
             *(decision.get("aliases") or ()), *(decision.get("l1_observed_alias_forms") or ())]
    others = any(m.get("channel") in {"title", "body"} and m.get("title")
                 and work_title_key(m["title"]) != work_title_key(title)
                 for m in decision.get("other_grounded_work_mentions") or ())
    code, stated, target = product_store_deferral(fields.get("title"), fields.get("body"),
                                                  _comment_speaker_roles(post), url, names, other_works=others,
                                                  edition_format=edition_format or decision.get("edition_format"))
    return f"{PRODUCT_DEFER_PREFIX}{code};stated_store={stated};url_platform={target}" if code else ""


@dataclass(frozen=True)
class _ListingRequest:
    store: str
    source: str
    formats: tuple[str, ...]
    pending: frozenset[str]
    repeated: frozenset[str]
    cover: bool
    adaptation: bool
    # 추출한 채널 안의 반열린 구간 위치. 글의 임의 텍스트를 receipt에 복사하지 않는다.
    spans: tuple[tuple[str, str, int, int], ...]


@dataclass(frozen=True)
class _ProductBinding:
    request: _ListingRequest
    reason: str = ""
    alternative: Optional[dict] = None
    proof: str = ""
    linked_url: str = ""
    shared_authors: tuple[str, ...] = ()

    @property
    def action(self):
        if self.alternative:
            return "rebind_pending_UEV"
        return "hold" if self.reason else "keep"

    def receipt(self, url):
        return {"action": self.action, "reason": self.reason, "store": self.request.store,
                "source": self.request.source, "formats": list(self.request.formats),
                "pending": sorted(self.request.pending), "repeated": sorted(self.request.repeated),
                "spans": [list(s) for s in self.request.spans], "linked_url": self.linked_url,
                "url": url, "alternative": (self.alternative or {}).get("url"), "proof": self.proof}


_CREDIT_BREAK_RE = re.compile(r"[,，()（）\[\]【】{}—–]|(?<!\w)-+|-+(?!\w)")
_CREDIT_SUBJECT_RE = re.compile(
    r"(?:글\s*)?작가(?:명|님)?\s*[:：]|"
    r"(?<!\w)[가-힣A-Za-z0-9_]{2,16}(?:의\s+|\s*(?:작가|작품|글|소설|필명|공저|공동\s*집필)|"
    r"[이가은는]\s*(?:쓴|썼|집필|작가|저자|아니|아님))")


def _credit_clauses(text, known=None):
    # 부사가 끼어도 질문은 앞의 작가 표기를 한정할 수 있다.
    # 그러나 두 번째로 나온 작가에는 별도 범위를 적용한다.
    for clause in _clauses(text):
        current = ""
        for part in _CREDIT_BREAK_RE.split(clause):
            part = part.strip()
            if not part:
                continue
            if current and (_CREDIT_HEDGE_RE.search(part) or _OTHER_CREDIT_RE.search(part)):
                subject = re.sub(r"^(?:(?:진짜|정말|혹시|이거|그거|이게|이건|그건)\s+)+", "", part)
                bare = re.match(r"(\w{2,16})\s+(?:아님|아니|아닌|맞)", subject)
                if not _CREDIT_SUBJECT_RE.search(subject) and not (bare and known and known(bare[1])):
                    current += " " + part
                    continue
            if current:
                yield current
            current = part
        if current:
            yield current


def _explicitly_credited_writers(fields, names, *, known=None) -> list:
    """Wave 40A: 제목이나 본문에서 글쓴이가 직접 선택한 작품의 작가라고 밝힌 이름들.

    각 항목은 `(name, form)` 쌍이다. `title_genitive`는 이름이 작품 바로 앞에 주인으로 온 꼴("X의 W")이다.
    `writer_label`은 작품 옆에서 그 이름을 작가라고 부른 꼴("X 작가의 W", "W 작가 X", 작품을 언급한 글의
    "작가: X")이다. 작가 표기를 부정·의심·비교하거나 작가의 다른 작품을 말하는 절은
    누구도 작가로 인정하지 않는다."""
    surfaces = sorted(_compact_names(names), key=len, reverse=True)
    if not surfaces:
        return []
    work = r"(?:" + "|".join(_spaced(n).pattern for n in surfaces) + r")"
    name = r"([가-힣A-Za-z0-9_]{2,16})"
    quote = r"""\s*[〈《「『<'"‘“\[]?\s*"""
    forms = (
        ("writer_label", re.compile(name + r"\s*작가(?:님)?(?:의|가\s*쓴|이\s*쓴|님\s*의)?" + quote + work, re.I)),
        ("title_genitive", re.compile(r"(?<![가-힣A-Za-z0-9_])" + name + r"의" + quote + work, re.I)),
        ("writer_label", re.compile(work + r"""\s*[〉》」』>'"’”\]]?\s*(?:의\s*)?(?:글\s*)?작가(?:님)?(?:는|가|은|명)?\s*[:：]?\s*"""
                                    + name.replace("}", "}?") + r"(?=\s|$|[,.!~)\]]|(?:임|님|이다|이야|입니다|였|인데|이고|라고)(?![가-힣]))", re.I)),
    )
    found = []
    authored = [c for channel in ("title", "body") for c in _credit_clauses(fields.get(channel), known)]
    for index, clause in enumerate(authored):
        if _CREDIT_HEDGE_RE.search(clause) or _OTHER_CREDIT_RE.search(clause):
            continue
        for form, pattern in forms:
            for match in pattern.finditer(clause):
                if form == "title_genitive":
                    lead = clause[:match.start()].strip()
                    # 다른 작품의 인물이나 이름 있는 등장인물도 이야기 속 무언가의 주인일 수 있다.
                    if lead and not re.search(r"(?:하니|보니|보면|보니까|요즘|최근|예전에|문득|갑자기|다시|읽은|봤던|[,，])$", lead):
                        continue
                found.append((match[1], form))
        previous = authored[index - 1] if index else ""
        if (re.search(work, previous, re.I) and not _CREDIT_HEDGE_RE.search(previous)
                and not _OTHER_CREDIT_RE.search(previous)):
            label = re.match(r"(?:글\s*)?작가(?:명)?\s*[:：]\s*" + name, clause)
            author = re.match(name + r"\s*작가(?:님)?(?:의)?\s*(?:글|작품|소설)"
                              r"(?:임|이다|이네|(?:은|는|을|를)?\s*믿고\s*(?:본|보|읽))", clause)
            if label or author:
                found.append(((label or author)[1], "writer_label"))
    seen, unique = set(), []
    for credited, form in found:
        key = norm_compact(credited)
        if key and key not in seen and key not in _CREDIT_NOT_A_WRITER and key not in surfaces:
            seen.add(key)
            unique.append((credited, form))
    return unique


def _positive_credit_relation(fields, name, writers):
    """필명 변경이나 공동 집필을 긍정하는 표현이 있어야 한다. 단순 언급은 인정하지 않는다."""
    for channel in ("title", "body", "comments"):
        for clause in _credit_clauses(fields.get(channel)):
            if _CREDIT_HEDGE_RE.search(clause) or _OTHER_CREDIT_RE.search(clause):
                continue
            for writer in writers:
                alias = _spaced(writer).pattern
                if re.search(r"(?:필명|작가명)(?:은|는|이|가|을|를)?\s*" + alias
                             + r"(?:임|이다|이야|입니다|(?:으)?로\s*(?:바뀌|바뀜|바꿨|변경|개명))|"
                             + alias + r"(?:으)?로\s*(?:필명|작가명)(?:을)?\s*(?:바뀌|바뀜|바꿨|변경|개명)", clause, re.I):
                    return True
                if (re.search(r"공저|공동\s*(?:집필|저자)|같이\s*(?:씀|썼)", clause)
                        and surface_spans(clause, {writer}) and surface_spans(clause, {norm_compact(name)})):
                    return True
    return False


def _same_writer(credited, credit) -> bool:
    """`credited`와 등록된 `credit`이 같은 작가인지 본다. 같거나, 한쪽이 다른 쪽을 포함하거나, 줄인 꼴이면 같다."""
    a, b = norm_compact(credited), norm_compact(credit)
    if not a or not b:
        return False
    return (a == b or (len(a) >= 2 and a in b) or (len(b) >= 2 and b in a)
            or _shortened_credit(a, b) or _shortened_credit(b, a))


# catalog.py의 T2 메타데이터 연결과 함께 써서 두 곳이 작중작 단서를 똑같이 읽는다.
_NESTED_FICTION_RE = NESTED_FICTION_RE
_EVIDENCE_SENTENCE_RE = re.compile(r"[.!?。！？;\n]+")


def _nested_fiction_lead(lead) -> bool:
    """검색 발췌의 한 문장이 글쓴이의 단서 전체를 제안 작품 속 작중작으로 설명하면 True."""
    return nested_fiction_lead(lead)


def _title_in_author_channels(fields, title: str, url: str) -> bool:
    names = {norm_compact(title), norm_compact(headline_title_base(edition_text(title)))}
    names = {n for n in names if len(n) >= 2}
    texts = [fields.get(ch) or "" for ch in _AUTHOR_CHANNELS]
    return any((names and surface_spans(text, names)) or (url and url in official_urls_in_text(text)) for text in texts)


def _t2_decoded_store_conflict(fields, title: str, url: str, official_catalog, found_urls) -> frozenset:
    """글에 나왔지만 스냅샷에서도 검색에서도 이 작품을 찾지 못한 판매처. 감사용으로만 기록한다.
    판매처 단어는 등장인물 이름일 수도 있고, 글쓴이가 쓰지 않는다고 말한 판매처일 수도 있다."""
    lookup = getattr(official_catalog, "lookup_platform_title", None)
    named = {m.lastgroup for ch in FIELDS for m in PLATFORM_MENTION_RE.finditer(fields.get(ch) or "")}
    named.discard(official_product_platform(url))
    if not named or not lookup:
        return frozenset()
    known = {official_product_platform(canonical_official_url(found)) for found in found_urls or ()}
    key = work_title_key(title)
    return frozenset(store for store in named - known
                     if not any(work_title_key(row["title"]) == key for row in lookup(title, store)))


def _decode_is_sole_binding(fields, decision, title: str, url: str) -> bool:
    """글과 이 상품을 잇는 것이 검색 발췌뿐이면 True."""
    return bool(decision.get("t2_web_decode")
                and decision.get("surface_grounding_reason") == "t2_web_decoded_alias"
                and not decision.get("l1_binding_grounded")
                and not _title_in_author_channels(fields, title, url))


def _proposed_author_credits(decision, url, official_catalog, u1_receipt=None) -> set:
    """제안 상품의 저자 표기. 공식 행(없으면 L1 행)에 U1이 그 페이지에서 읽은 작가를 더한다."""
    products = official_catalog.lookup_by_url(url) if official_catalog is not None and url else []
    official = set(_author_credits([a for p in products for a in p.get("authors") or ()]))
    credits = official or set(_author_credits(decision.get("l1_authors") or decision.get("authors") or ()))
    receipt = u1_receipt if isinstance(u1_receipt, dict) else decision.get("u1_verified_receipt")
    canonical = canonical_official_url(url)
    if isinstance(receipt, dict) and canonical and canonical_official_url(receipt.get("official_url")) == canonical:
        credits |= set(_author_credits(re.split(r"[,/;&·]", str(receipt.get("author") or ""))))
    return credits


def _author_channel_support(fields, decision, title, url, official_catalog, u1_receipt=None) -> Tuple[bool, set]:
    """글쓴이가 도움 없이 상품을 언급했는지와, 등록된 등장인물 가운데 누가 나오는지."""
    # 채널마다 따로 찾는다. 한 채널의 끝이 다른 채널에서 시작한 이름을 완성하면 안 된다.
    texts = [fields.get(ch) or "" for ch in _AUTHOR_CHANNELS]

    def hit(keys) -> bool:
        keys = {k for k in keys if len(k) >= 2}
        return bool(keys) and any(surface_spans(text, keys, particles_only=True) for text in texts)

    people = {k for c in decision.get("product_characters") or () if hit({k := norm_compact(c)})}
    canonical = canonical_official_url(url)
    named = (hit({norm_compact(edition_text(title))})
             or bool(canonical and any(canonical in official_urls_in_text(text) for text in texts))
             or hit(_proposed_author_credits(decision, url, official_catalog, u1_receipt)))
    return named, people


def _reserved_alias_wordstart_conflict(fields, decision, title, url, official_catalog, l1_catalog,
                                       u1_receipt=None) -> bool:
    """어두 축약으로 만든 표기인데 공식 판매처에서는 이미 다른 제목군의 별칭이다."""
    reserved_families = getattr(l1_catalog, "reserved_alias_families", None)
    if decision.get("surface_grounding_reason") != "title_wordstart_abbrev" or not callable(reserved_families):
        return False
    key = norm_compact(decision.get("matched_surface") or "")
    if len(key) < 2 or key in {norm_compact(a) for a in decision.get("product_aliases") or ()}:
        return False
    families = set(reserved_families(key))
    if not families or work_title_key(title) in families:
        return False
    # 별칭 주인인 작품의 다른 판본은 제목 장식은 다르지만 자기 페이지 가운데 하나를 가진다.
    reserved_urls = getattr(l1_catalog, "reserved_alias_urls", None)
    if callable(reserved_urls) and canonical_official_url(url) in reserved_urls(key):
        return False
    named, people = _author_channel_support(fields, decision, title, url, official_catalog, u1_receipt)
    return not named and not people


def _non_collocated_weak_word_overlap(fields, decision, title, url, official_catalog, u1_receipt=None) -> bool:
    """U2가 확인한 본문 근거가 흩어진 제목 단어 2~3개뿐이고, 작품을 가리키는 다른 표현은 없다."""
    if not (decision.get("l1_binding_grounded") and decision.get("u2_confirmed")
            and decision.get("surface_grounding_reason") == "multi_content_word_overlap"):
        return False
    words = str(decision.get("matched_surface") or "").split()
    if not 2 <= len(words) <= 3 or _headline_work_surface(fields.get("title") or "", decision, title)[0]:
        return False
    named, people = _author_channel_support(fields, decision, title, url, official_catalog, u1_receipt)
    if named or len(people) >= 2:
        return False
    texts = [fields.get(ch) or "" for ch in _AUTHOR_CHANNELS]
    aliases = {k for a in decision.get("product_aliases") or () if len(k := norm_compact(a)) >= 2}
    if aliases and any(surface_spans(text, aliases, particles_only=True) for text in texts):
        return False
    compact = [norm_compact(text) for text in texts]
    # 독자는 제목을 줄이거나 인용할 때 순서와 상관없이 단어를 붙여 쓴다.
    return not any(norm_compact("".join(order)) in text for order in permutations(words) for text in compact)


def _edition_ambiguous(fields, title, url, official_catalog) -> bool:
    """관찰만 한다. 글이 판본을 언급하는데 한 작가가 이 제목을 여러 판본으로 판매한다."""
    lookup = getattr(official_catalog, "lookup_product_homonyms", None)
    if not callable(lookup) or not _EDITION_MENTION_RE.search("\n".join(fields.get(ch) or "" for ch in ("title", "body"))):
        return False
    products = lookup(title)
    canonical = canonical_official_url(url)
    own = set(_author_credits([a for p in products if p.get("url") == canonical for a in p.get("authors") or ()]))
    family = work_title_key(title)
    editions = {norm_compact(p.get("title") or "") for p in products
                if work_title_key(p.get("title") or "") == family and own & set(_author_credits(p.get("authors") or ()))}
    return len(editions) >= 2


OCR_ONLY_FLAG = "single_channel_ocr_only_grounding"


def _work_surfaces(decision, title, *, min_character=2) -> set[str]:
    """글에서 이 작품을 가리키는 표기. 흔한 호칭과 장르어는 정식 제목일 때만 인정한다."""
    generic = GENERIC_ENTITY_NAMES | GENERIC_2CHAR_WORDS | GENERIC_STOP_ABBREV
    clue = (decision.get("t2_web_decode") or {}).get("post_clue")
    named = {norm_compact(n) for n in (decision.get("matched_surface"), clue, *(decision.get("aliases") or ()),
                                       *(decision.get("product_aliases") or ()))}
    people = {norm_compact(n) for n in (*(decision.get("characters") or ()), *(decision.get("product_characters") or ()))}
    names = {n for n in named - people if len(n) >= 2} | {n for n in people if len(n) >= min_character}
    names -= {norm_compact(g) for g in generic}
    return names | {n for n in (norm_compact(title), norm_compact(edition_text(title or ""))) if n}


def _transcript_silent(fields, decision, title) -> bool:
    """인라인 전사가 있지만 이 작품에 대해서는 아무것도 말하지 않으면 True.

    여러 가드가 'OCR이 비어 있음'을 '이미지를 읽지 못함'으로 보고 글을 보류한다. 관계없는 글자가 읽혔다고
    그 가드가 풀리면 안 된다. 입력에 원래 들어 있던 OCR에는 적용하지 않는다.
    """
    ocr = str(fields.get("ocr") or "").strip()
    if not fields.get("ocr_inline") or not ocr or (decision.get("quote_span") or {}).get("source") == "ocr":
        return False
    url = canonical_official_url(decision.get("url"))
    return not (surface_spans(ocr, _work_surfaces(decision, title)) or (url and url in official_urls_in_text(ocr)))


def _image_aware_triggers(fields, decision, title, check) -> List[str]:
    """전사가 이 작품에 대해 침묵하면 OCR이 없을 때의 위험 단서까지 합친다. 단서를 빼지는 않는다."""
    found = check(fields)
    if _transcript_silent(fields, decision, title):
        return merge_risk_flags(found, check({**fields, "ocr": ""}))
    return found


def _ocr_only_grounding(fields, decision, title, url) -> bool:
    """작품을 가리키는 근거가 이미지 전사에만 있고 제목·본문·댓글에는 없으면 True.

    두 글자 인물명은 다른 작품에도 흔하므로 글 쪽의 교차 근거로 세지 않는다.
    """
    ocr = str(fields.get("ocr") or "").strip()
    if not ocr:
        return False
    comment_units = fields.get("comment_items")
    if comment_units is None:
        comment_units = [c for c in str(fields.get("comments") or "").splitlines() if c.strip()]
    written = [
        str(fields.get("title") or ""),
        str(fields.get("body") or ""),
        *[str(c or "") for c in comment_units],
    ]
    link = canonical_official_url(url)
    if link and link in official_urls_in_text("\n".join(written)):
        return False
    surfaces = _work_surfaces(decision, title, min_character=3)
    if any(surface_spans(text, surfaces) for text in written):
        return False
    return ((decision.get("quote_span") or {}).get("source") == "ocr"
            or bool(surface_spans(ocr, _work_surfaces(decision, title)))
            or bool(link and link in official_urls_in_text(ocr)))


def _hold_ocr_only_tier(reason_lines: List[str]) -> None:
    """두 등급을 모두 `tier2_review`에 묶는다.

    등급 계산과 저장 결과의 재계산이 똑같이 `uev_triggers=`를 읽으므로 표식을 그 줄에 남긴다.
    `single_`로 시작하는 플래그는 강한 단서를 부정하고 S 교차 승격도 막는다.
    """
    for index, line in enumerate(reason_lines):
        if line.startswith("uev_triggers="):
            flags = [f for f in line.partition("=")[2].split(",") if f]
            reason_lines[index] = "uev_triggers=" + ",".join(merge_risk_flags(flags, OCR_ONLY_FLAG))
            break
    else:
        reason_lines.append("uev_triggers=" + OCR_ONLY_FLAG)
    reason_lines.append("ocr_only_grounding=tier2_review")


def _single_entity_quote_mismatch(fields, decision, title, url, *, has_image: bool = False) -> bool:
    """뒷받침 없는 단일 등장인물 글에서, 짧은 본문의 T1 인용에 그 인물이 빠져 있으면 보류한다."""
    if has_image:
        return False
    ocr = (fields.get("ocr") or "").strip()
    if ocr:
        return False
    comments = fields.get("comments") or ""
    if any(_strip_dc_app_footer(line) for line in comments.splitlines()):
        return False
    clean_body = _strip_dc_app_footer(fields.get("body") or "")
    if not (1 <= len(clean_body.split()) <= 3):
        return False

    header = fields.get("title") or ""
    auth_ocr = header + "\n" + clean_body
    near = norm_compact(auth_ocr)
    canon_url = canonical_official_url(url or decision.get("url"))
    if canon_url and canon_url in official_urls_in_text(auth_ocr):
        return False

    identifiers: set[str] = set()
    for raw in (
        title,
        edition_text(title),
        decision.get("title"),
        *(decision.get("product_aliases") or ()),
        *(decision.get("aliases") or ()),
        *(decision.get("l1_observed_alias_forms") or ()),
    ):
        ns = norm_compact(raw)
        if len(ns) >= 2:
            identifiers.add(ns)
    verified_authors = (
        *(decision.get("official_product_authors") or ()),
        *(decision.get("verified_page_authors") or ()),
    )
    author_raw = verified_authors or (
        decision.get("l1_authors") or decision.get("authors") or ()
    )
    for name in _author_credits(author_raw):
        ns = norm_compact(name)
        if len(ns) >= 2:
            identifiers.add(ns)
    if any(ident in near for ident in identifiers):
        return False

    chars = {
        ns
        for raw in (decision.get("product_characters") or decision.get("characters") or ())
        if len(ns := norm_compact(raw)) >= 2
    }
    char_hits = {c for c in chars if c in near}
    if len(char_hits) != 1:
        return False
    only_char = next(iter(char_hits))
    if only_char not in norm_compact(header):
        return False

    qspan = decision.get("quote_span") or {}
    quote = str(qspan.get("raw_quote") or decision.get("evidence_quote") or "").strip()
    q_source = str(qspan.get("source") or decision.get("evidence_source") or "")
    if not quote or q_source != "body" or qspan.get("grounded") is False:
        return False
    raw_body = fields.get("body") or ""
    if not (quote in clean_body or quote in raw_body):
        return False
    return only_char not in norm_compact(quote)


def _u2_rejection_focus_override_reason(
    fields: Dict[str, str],
    decision: Dict[str, Any],
    final_title: str,
    triggers: List[str],
    adv_ans: Optional[Dict[str, Any]],
    groups: List[Any],
    *,
    u1_receipt: Optional[Dict[str, Any]] = None,
) -> str:
    """U2 거절을 필수 SF의 재판정으로 보낼 제한된 사유(Astra U1/U3)를 반환한다."""
    if confirms_publish(adv_ans):
        return ""
    cat = str((adv_ans or {}).get("mismatch_category") or "")
    if cat in {"official_product_unverified", "metadata_conflict", "unknown", ""}:
        return ""
    url = canonical_official_url(decision.get("url"))
    title_norm = norm_compact(final_title)
    if not url or not title_norm:
        return ""

    receipt = u1_receipt if u1_receipt is not None else decision.get("u1_verified_receipt")
    has_l1 = bool(decision.get("l1_binding_grounded"))
    has_receipt = isinstance(receipt, dict) and bool(receipt)
    if not (has_l1 or has_receipt):
        return ""
    if has_receipt:
        rc_url = canonical_official_url(receipt.get("official_url"))
        rc_title = str(receipt.get("verified_display_title") or "")
        rc_norm = norm_compact(rc_title)
        rc_clean_norm = norm_compact(clean_platform_title(rc_title, url)) if rc_title else ""
        if rc_url != url or (rc_norm != title_norm and rc_clean_norm != title_norm):
            return ""

    qspan = decision.get("quote_span") or {}
    quote = str(qspan.get("raw_quote") or decision.get("evidence_quote") or "").strip()
    q_source = str(qspan.get("source") or decision.get("evidence_source") or "")
    if q_source not in {"title", "body"} or qspan.get("grounded") is False:
        return ""
    quote_norm = norm_compact(quote)
    if not quote_norm:
        return ""
    header = fields.get("title") or ""
    raw_body = fields.get("body") or ""
    if not ((q_source == "title" and quote in header) or (q_source == "body" and quote in raw_body)):
        return ""

    text = header + "\n" + raw_body
    for cand in (groups or ()):
        if isinstance(cand, dict):
            cand_title = str(cand.get("official_title") or cand.get("title") or "")
            cand_urls = [
                canonical_official_url(u)
                for u in (
                    cand.get("heretic_url"),
                    cand.get("url"),
                    *(cand.get("verified_urls") or ()),
                    *(cand.get("unverified_urls") or ()),
                )
                if u
            ]
        else:
            cand_title = str(getattr(cand, "title", "") or "")
            cand_urls = [
                canonical_official_url(u)
                for u in (
                    *(getattr(cand, "verified_urls", ()) or ()),
                    *(getattr(cand, "unverified_urls", ()) or ()),
                )
                if u
            ]
        if url in {u for u in cand_urls if u}:
            continue
        ckey = norm_compact(cand_title)
        if len(ckey) >= 3 and ckey not in title_norm and surface_spans(text, {ckey}, particles_only=True):
            return ""

    if _U2_OVERRIDE_BLOCK_RE.search(text):
        return ""

    trig_set = set(triggers or ())
    header_norm = norm_compact(header)
    clean_body = _strip_dc_app_footer(raw_body)

    # Astra U1: 스냅샷 전용 트리거인데 여러 단어 공식 제목이 정확히 글 제목 첫머리에 온다.
    if (
        trig_set == {"official_platform_snapshot"}
        and len(title_norm) >= 6
        and len(final_title.split()) >= 2
        and header_norm.startswith(title_norm)
        and bool(surface_spans(header, {title_norm}, particles_only=True))
        and title_norm in quote_norm
        and has_receipt
        and len(norm_compact(clean_body)) >= 8
        and (
            cat == "ocr_or_comment_unrelated"
            or (cat == "character_or_term_not_title" and bool(_U2_OVERRIDE_U1_EVAL_RE.search(header)))
        )
    ):
        return "exact_official_title_snapshot"

    # Astra U3: 검증된 L1 출처 별칭 + 연재 질문이 other_medium_or_meta로 거절됐다.
    ms = norm_compact(decision.get("matched_surface") or "")
    if (
        trig_set == {"image_dependent_short_body"}
        and has_l1
        and decision.get("surface_grounding_reason") == "provenance_alias"
        and len(ms) >= 3
        and ms in quote_norm
        and bool(surface_spans(text, {ms}, particles_only=True))
        and bool(_U2_OVERRIDE_U3_SERIAL_RE.search(header))
        and cat == "other_medium_or_meta"
    ):
        return "verified_alias_serialization_query"

    return ""


def _verified_sf_official_metadata(
    page_entry: Optional[Dict[str, Any]], expected_url: str,
) -> Optional[Dict[str, Any]]:
    """이미 검증된 page_entry에서 SF v2에 쓸 소개글·태그를 길이를 제한해 추출한다."""
    if not isinstance(page_entry, dict):
        return None
    if not (page_entry.get("status") == "verified" or page_entry.get("verified") is True):
        return None
    meta = page_entry.get("metadata")
    if not isinstance(meta, dict):
        return None
    meta_url = canonical_official_url(meta.get("official_url"))
    canon_expected = canonical_official_url(expected_url)
    if not canon_expected or not meta_url or meta_url != canon_expected:
        return None
    synopsis = str(meta.get("synopsis") or "").strip()[:160]
    tags = [str(t).strip() for t in (meta.get("tags") or ()) if str(t).strip()][:6]
    out: Dict[str, Any] = {}
    if synopsis:
        out["synopsis"] = synopsis
    if tags:
        out["tags"] = tags
    return out or None


def _snapshot_page_issue(row: dict, url: str, entry: dict, *, expected_authors=()) -> str:
    meta = entry.get("metadata") or {}
    if entry.get("status") != "verified" or canonical_official_url(meta.get("official_url")) != url:
        return "page_unverified"
    if not snapshot_matches_live_title(row["title"], meta.get("verified_display_title"), url):
        return "title_mismatch"
    if expected_authors:
        expected = _author_credits(expected_authors)
        live = _author_credits(re.split(r"[,/;&·]", str(meta.get("author") or "")))
        if expected and live and expected.keys().isdisjoint(live):
            return "author_mismatch"
    return ""


def _post_extra(post, *keys):
    """crawler가 붙일 수 있는 선택적 신원 필드(모델 속성이나 추가 키). 없으면 None."""
    extra = getattr(post, "model_extra", None)
    for key in keys:
        value = getattr(post, key, None)
        if value in (None, "") and isinstance(extra, dict):
            value = extra.get(key)
        if value not in (None, ""):
            return value
    return None


_IMAGE_BLOCK_TYPES = frozenset({"image", "img", "photo", "gif"})
_THREAD_TAG_LOOKALIKE_RE = re.compile(r"\[(?=\s*C\d)")
_UID_KEYS = ("author_id", "user_id", "gallog_id", "gallog", "uid")
_POST_DATE_RE = re.compile(r"^\s*((?:19|20)\d{2})[-./]\s*(\d{1,2})(?!\d)")


_CID_IN_REASON_RE = re.compile(r"(?:후보\s*)?(?<![0-9A-Za-z_/])c([1-9]\d?)(?![0-9A-Za-z_/])(?:(과|와|이|가|은|는|을|를)(?![가-힣]))?")
# output_tiers가 reason_lines에서 찾는 기계 키. 작품명에 섞이면 등급 판정이 그 줄을 기록으로 잘못 읽을 수 있다.
_MACHINE_KEY_RE = re.compile(r"s_corroboration|uev_|u1_verified_receipt|product_defer|llm_product_align", re.I)
_JOSA_PAIRS = {j: pair for pair in ("과와", "이가", "은는", "을를") for j in pair}


def _public_reason(reason: str, titles: Dict[str, str]) -> str:
    """T1 reason 속 후보 번호(c1)를 그 후보의 작품명으로 바꾼다. 출력 전용이며 판정 dict에는 쓰지 않는다."""
    def named(match):
        title, josa = " ".join((titles.get("c" + match[1]) or "").split()), match[2] or ""
        if _MACHINE_KEY_RE.search(title):
            title = ""
        shown = f"「{title}」" if title else "후보 작품"
        last = re.sub(r"[^0-9A-Za-z가-힣]+$", "", title or shown)[-1:]
        if josa and "가" <= last <= "힣":
            josa = _JOSA_PAIRS[josa][0 if (ord(last) - 0xAC00) % 28 else 1]
        return shown + josa
    return _CID_IN_REASON_RE.sub(named, reason)


def _written_aliases(fields, decision, title) -> List[str]:
    """글·댓글·OCR에 실제로 적힌 별칭만 Stage 2에 넘긴다. 카탈로그에만 있는 별칭은 근거가 아니다."""
    written = norm_compact("\n".join(str(fields.get(k) or "") for k in ("title", "body", "comments", "ocr")))
    names = (decision.get("matched_surface"), *(decision.get("product_aliases") or ()), *(decision.get("aliases") or ()))
    return list(dict.fromkeys(n for n in names if n and len(norm_compact(n)) >= 2 and norm_compact(n) in written
                              and norm_compact(n) != norm_compact(title)))


_COMPARE_POST_RE = re.compile(r"(?:^|[|｜])\s*글\s*[:：]")
_COMPARE_OFFICIAL_RE = re.compile(r"[|｜]|공식[^:：|｜]{0,6}[:：]")


def _compare_post_side(memo: str) -> str:
    """UEV 대조 메모(`글:… | 공식:…`)에서 글 쪽만 남긴다. 공식 소개·태그는 글에 적힌 내용이 아니다."""
    label = _COMPARE_POST_RE.search(memo)
    side = _COMPARE_OFFICIAL_RE.split(memo[label.end() if label else 0:], maxsplit=1)[0].strip(" /,·(")
    return "" if side == "NO_META" else side


_HINT_CHANNELS = (("title", "제목"), ("body", "본문"), ("comments", "댓글"), ("ocr", "캡쳐"))


def _verified_channel_facts(fields: Mapping[str, Any], decision: Optional[Mapping[str, Any]], work_title: str) -> List[str]:
    """원문 채널(제목·본문·댓글·캡쳐)에서 코드가 직접 확인한 표기 위치만 힌트로 만든다.

    Stage 1의 자유 서술 `identity.reason`은 약칭을 인물로 오기하거나 채널을 혼동할 수 있으므로 그대로 주입하지 않는다.
    """
    facts: List[str] = []
    seen = set()
    ch_norms = [(label, norm_compact(str(fields.get(key) or ""))) for key, label in _HINT_CHANNELS]
    candidates = [
        *((decision or {}).get("matched_surface"),),
        work_title,
        *((decision or {}).get("product_aliases") or ()),
        *((decision or {}).get("aliases") or ()),
    ]
    for raw in candidates:
        surface = " ".join(str(raw or "").split()).strip()
        key = norm_compact(surface)
        if not surface or len(key) < 2 or key in seen:
            continue
        found_labels = [label for label, blob in ch_norms if blob and key in blob]
        if found_labels:
            seen.add(key)
            facts.append(f"{'·'.join(found_labels)}에 '{surface}' 표기 확인")
            if len(facts) >= 3:
                break
    answer = " / ".join(line.strip() for line in str(fields.get("author_title_answer") or "").splitlines() if line.strip())
    if answer:
        facts.append(f"댓글 글쓴이 답변: '{answer[:80]}'")
    return facts


def _identification_hint(
    identity,
    stage_notes,
    *,
    fields: Optional[Mapping[str, Any]] = None,
    decision: Optional[Mapping[str, Any]] = None,
    work_title: str = "",
) -> str:
    """Stage 2가 식별 이유를 풀어 쓸 재료: 코드가 검증한 채널 팩트와 원문에 실제로 있는 근거 인용.

    상류 UEV의 자유 서술(`uev_compare`, `uev_topic`)은 모델이 지어낸 요약이라 Stage 2가 원문처럼 옮겨 적는다.
    그래서 `stage_notes`는 호출 계약으로만 받고 읽지 않는다. `fields`가 있으면 원문 채널에 없는 인용도 버린다.
    """
    parts: List[str] = []
    if fields is not None:
        parts.extend(_verified_channel_facts(fields, decision, work_title))
    elif identity.reason:
        # 원문 채널이 없는 호환 경로. 판정 이유에 섞인 `공식:` 구간은 글에 적힌 내용이 아니므로 뗀다.
        parts.append(_compare_post_side(identity.reason))
    quote = (identity.evidence.source_text if identity.evidence else "") or ""
    if quote:
        q_label = "댓글" if identity.evidence.found_in_comment else "글"
        if fields is not None:
            q_key = norm_compact(quote)
            matched = [label for key, label in _HINT_CHANNELS if q_key and q_key in norm_compact(str(fields.get(key) or ""))]
            if not matched:
                quote = ""
            elif len(matched) == 1:
                q_label = matched[0]
        if quote:
            parts.append(f"{q_label} 인용: {quote[:80]}")
    return " / ".join(p for p in parts if p)


def _comment_speaker_roles(post: PostInput) -> List[Dict[str, Any]]:
    """댓글마다 레코드 하나. 글쓴이를 기준으로 말한 사람이 누구인지 담는다.

    `same_author_verified`: 계정 ID가 같거나, 식별 가능한 닉네임과 비어 있지 않은 IP가 모두 같다
    -> "글쓴이(확인)". 화면의 IP는 여러 사람이 공유하는 가려진 앞자리이므로 익명 닉네임을 확인해 주지
    못한다. 계정 ID가 다르면 닉네임이나 IP가 같아도 글쓴이로 보지 않는다.
    `same_author_nick`: 식별 가능한 닉네임이 같고 양쪽 모두 IP가 수집되지 않았다. 또 이 스레드에서 그
    닉네임이 IP와 함께 나온 적이 없고, 댓글들이 서로 다른 계정에서 나오지 않았다 -> "글쓴이(동일닉)".
    익명 닉네임은 계정이 일치하지 않으면 글쓴이로 보지 않는다 -> "댓글러(유동)".
    """
    meta = _post_extra(post, "comment_metadata")
    by_index = {m.get("index"): m for m in meta if isinstance(m, dict)} if isinstance(meta, list) else {}
    author = (post.author or "").strip()
    post_ip = str(post.post_ip or post.author_ip or post.ip or "").strip()
    post_uid = str(_post_extra(post, *_UID_KEYS) or "").strip()
    records: List[Dict[str, Any]] = []
    for index, c in enumerate(post.comments or []):
        if isinstance(c, dict):
            data = c
            txt = str(c.get("content") or c.get("text") or "").strip()
        elif hasattr(c, "content"):
            data = c.model_dump() if hasattr(c, "model_dump") else {}
            txt = str(getattr(c, "content") or "").strip()
        else:
            data = {}
            txt = str(c or "").strip()
        if data.get("author") is None and index in by_index:
            data = {**by_index[index], **{k: v for k, v in data.items() if v is not None}}
        name = data.get("author")
        records.append({
            "text": txt,
            "author": None if name is None else str(name).strip(),
            "ip": str(data.get("ip") or "").strip(),
            "uid": next((str(data[k]).strip() for k in _UID_KEYS if data.get(k)), ""),
            "comment_id": str(data.get("comment_id") or ""),
            "reply_to": str(data.get("reply_to_comment_id") or ""),
        })
    nick_with_ip = {r["author"] for r in records if r["ip"] and r["author"]}
    accounts: Dict[str, set] = {}
    for r in records:
        if r["author"] and r["uid"]:
            accounts.setdefault(r["author"], set()).add(r["uid"])
    split_nicks = {name for name, uids in accounts.items() if len(uids) > 1}
    letters: Dict[Tuple[str, str], int] = {}
    for r in records:
        name = r["author"]
        same_name = bool(author) and name == author
        other_account = bool(post_uid and r["uid"] and r["uid"] != post_uid)
        identifying = same_name and author not in ANON_NICKS and not other_account
        verified = bool((post_uid and r["uid"] == post_uid)
                        or (identifying and post_ip and r["ip"] == post_ip))
        nick = bool(not verified and identifying and not post_ip and not r["ip"]
                    and author not in nick_with_ip and author not in split_nicks)
        if verified:
            role = "글쓴이(확인)"
        elif nick:
            role = "글쓴이(동일닉)"
        elif name is None:
            role = ""  # 화자 메타데이터가 없는 예전 입력
        elif name in ANON_NICKS:
            role = "댓글러(유동)"
        else:
            order = letters.setdefault((name, r["ip"]), len(letters))
            role = "댓글러" + (chr(ord("A") + order) if order < 26 else str(order + 1))
        r.update(same_author_verified=verified, same_author_nick=nick, role=role)
    return records


def _extract_post_channels(post: PostInput) -> Tuple[Dict[str, Any], bool]:
    """PostInput에서 (제목, 본문, 댓글, OCR)과 has_image를 추출한다.

    Wave 31 (U2): `comments`는 모든 결정론적 규칙이 읽는 평문으로 유지한다. 입력에 화자 메타데이터가 있으면
    `comment_thread`에 같은 댓글을 프롬프트용 역할 태그와 함께 담는다. `post_date`(YYYY-MM)와
    `image_count`에는 작성 시기와 첨부 수를 담는다.
    """
    body_parts: list[str] = []
    ocr_parts: list[str] = []
    has_image = False
    image_count = 0

    for block in (post.content_blocks or []):
        btype = str(getattr(block, "type", "") or "").lower()
        btext = str(getattr(block, "text", "") or "").strip()
        burl = str(getattr(block, "url", "") or "").strip()
        if btype == "image" or burl:
            has_image = True
        # 이미지 블록만 첨부로 센다. 링크를 담은 텍스트 블록은 첨부가 아니다.
        if btype in _IMAGE_BLOCK_TYPES or btype.startswith("image/"):
            image_count += 1
        if btype in ("ocr", "image_ocr") and btext:
            ocr_parts.append(btext)
        elif btext:
            body_parts.append(btext)

    # source_evidence에 OCR 텍스트가 미리 들어 있으면 함께 쓴다.
    src_ev = getattr(post, "source_evidence", None)
    if isinstance(src_ev, dict):
        for k in ("ocr", "ocr_text", "image_ocr_text"):
            val = str(src_ev.get(k) or "").strip()
            if val and val not in ocr_parts:
                ocr_parts.append(val)

    comment_parts: list[str] = []
    thread_parts: list[str] = []
    numbers: Dict[str, int] = {}
    questions = set()
    previous_question = False
    author_answers = []
    records = _comment_speaker_roles(post)
    for r in records:
        txt = r["text"]
        reply_to = r["reply_to"]
        if txt:
            comment_parts.append(txt)
            number = len(comment_parts)
            if r["comment_id"]:
                numbers[r["comment_id"]] = number
            parent = numbers.get(reply_to)
            tag = f"C{number}" + (f"→C{parent}" if parent else "")
            # 댓글 하나는 한 줄이다. 화자 태그를 흉내 내거나 줄을 바꾼 텍스트도 그 댓글의
            # 내용으로 남으며 다른 화자로 읽히지 않는다.
            shown = _THREAD_TAG_LOOKALIKE_RE.sub("［", txt.replace("\r", "")).replace("\n", " / ")
            thread_parts.append(f"[{tag} · {r['role']}] {shown}" if r["role"] else shown)
        same_author = r["same_author_verified"] or r["same_author_nick"]
        answer = re.sub(r"\s*-\s*dc(?:\s+official)?\s+app\s*$", "", txt, flags=re.I).strip()
        answer_text = re.sub(r"https?://\S+", "", answer, flags=re.I)
        if same_author and answer and (reply_to in questions if reply_to else previous_question) and not re.search(r"[?？]", answer_text):
            author_answers.append(answer)
        # 댓글에서 어떤 작품인지 묻는다. 추천 요청은 제목 질문이 아니다.
        previous_question = bool(not same_author and not re.search(r"짤|사진|그림|영상|브금", answer)
                                 and comment_title_query(answer))
        if previous_question and r["comment_id"]:
            questions.add(r["comment_id"])

    fields: Dict[str, Any] = {
        "title": str(post.title or ""),
        "body": "\n".join(body_parts),
        "comments": "\n".join(comment_parts),
        "ocr": "\n".join(ocr_parts),
    }
    if comment_parts:
        fields["comment_items"] = tuple(comment_parts)
    if author_answers:
        fields["author_title_answer"] = "\n".join(author_answers)
    recommendations = {url for r in records if _ADDITIONAL_REC.search(r["text"])
                       for url in official_urls_in_text(r["text"])}
    if recommendations:
        fields["additional_recommendation_urls"] = tuple(sorted(recommendations))
    if any(r["role"] for r in records) and comment_parts:
        fields["comment_thread"] = "\n".join(thread_parts)
    # Wave 45 (검토 A2): 계정으로 확인된 글쓴이 댓글의 줄. 글쓴이가 작품을 어디서 이용하는지는 이 줄만
    # 말할 수 있다. `_listing_request`는 다른 화자의 댓글을 판매처 요청으로 읽지 않는다.
    own_lines = {" ".join(line.split()) for r in records if r["same_author_verified"] for line in r["text"].splitlines()}
    if own_lines - {""}:
        fields["author_verified_comment_lines"] = tuple(sorted(own_lines - {""}))
    dated = _POST_DATE_RE.match(str(getattr(post, "created_at", None) or ""))
    if dated and 1 <= int(dated[2]) <= 12:
        fields["post_date"] = f"{dated[1]}-{int(dated[2]):02d}"
    if day := publication_day(getattr(post, "created_at", None)):
        fields["post_day"] = day.isoformat()
    fields["image_count"] = image_count
    return fields, has_image


def _series_display_title(display, url, receipt, products, graph, *, decision=None, metadata=None):
    """이 상품에 대한 독립적이고 모호하지 않은 근거가 있어야 한다. 형제 상품의 근거는 쓰지 않는다."""
    base = series_badge_base(url, receipt, decision, metadata)
    if not base or display != receipt["verified_display_title"]:
        return display
    evidence = [row for row in products if row.get("url") == url]
    if graph is not None:
        try:
            work = graph.resolve_by_url(url)
            if work:
                evidence.extend({"canonical_url": url, "title": row.raw_title, "authors": row.authors,
                                 "product_id": getattr(row, "product_id", None),
                                 "edition_format": row.edition_format, "platform": row.platform,
                                 **graph_verification_flags(row)}
                                for row in graph.get_listings(work.canonical_work_id)
                                if row.canonical_url == url)
        except Exception:
            return display
    return corroborated_series_title(url, receipt, evidence, decision, metadata) or display


def _date_missing_diagnostics(tiers, receipt, page):
    product = tiers["product_tier"]
    url = product["official_url"]
    if not url or product["prior_date_verified"]:
        return None
    has_u1 = isinstance(receipt, dict) and receipt.get("official_url") == url
    page = page if isinstance(page, dict) else {}
    meta = page.get("metadata")
    if not isinstance(meta, dict) or meta.get("official_url") != url:
        page, meta = {}, {}
    reason = ("post_date_unknown" if not product["post_date"] else
              "not_before_post" if product["first_published_at"] else
              "modified_date_only" if product["modified_date_only"] else
              "no_publication_date" if has_u1 else "no_verified_receipt")
    return {"platform": product["platform"], "product_id": product["product_id"],
            "parser_version": meta.get("first_published_parser", PUBLICATION_PARSER_VERSION),
            "has_u1": has_u1, "u1_title_author_match": tiers["work_attribution"]["u1_title_author_match"],
            "date_source": product["date_evidence_source"], "missing_reason": reason,
            "from_cache": page.get("from_cache", meta.get("from_cache"))}


def _reproject_decision(
    post_id: int,
    fields: Dict[str, str],
    base_decision: Dict[str, Any],
    *,
    final_title: str,
    verified_url: str,
    blocked: bool,
    block_reason: str,
) -> Dict[str, Any]:
    """M3 최종 결정을 src/llm_batch/promotion_gate.py로 다시 투영한다."""
    observations = list(base_decision.get("observations") or [])
    support_ids = tuple(str(o.get("id") or f"obs-{i}") for i, o in enumerate(observations))

    if blocked:
        state = gate.GroundingState(
            post_id=post_id,
            candidate_title=final_title,
            candidate_url="",
            source=VERSION,
            official_title_exists=False,
            row_discusses_work_as_work=False,
            title_resolution_state="unresolved_matchable",
            work_resolution="unresolved",
            scope=gate.ScopeState(scope_kind="context_only", direct_bridge_sources=()),
            candidate_inventory_count=int(base_decision.get("canonical_group_count") or 0),
            edition_publication=None,
            semantic_publication=gate.SemanticPublicationState(
                evidence_status="conflict",
                media_domain_class="novel_work",
                primary_work_status="unresolved",
            ),
        )
        contract = gate.evaluate_publish_contract(state, [])
        identity_out = gate.apply_publish_contract({}, contract)
        decision = identity_out["promotion_decision"]
        out = dict(base_decision)
        out.update({
            "status": decision["status"],
            "title": None,
            "url": None,
            "role": "unknown",
            "role_reason": block_reason,
            "bypassed_gate": decision["bypassed_gate"],
            "binding_conflicts": 0,
            "fingerprint": identity_out["publish_contract_input_fingerprint"],
            "contract_identity": identity_out,
            "reasons": decision["reason_codes"],
        })
        return out

    evidence: list[gate.EvidenceRecord] = [
        gate.EvidenceRecord(
            kind="catalog_bound_detail",
            candidate_title=final_title,
            candidate_url=verified_url,
            source_path_or_snippet=verified_url,
            title_url_match=True,
            reason_code="official_detail_url",
        )
    ]
    for oid in support_ids:
        evidence.append(
            gate.EvidenceRecord(
                kind="post_role_span",
                candidate_title=final_title,
                source_path_or_snippet=oid,
                reason_code="post_role_bridge",
                supports_publish=True,
            )
        )

    edition_pub = None
    if gate.edition_markers_in_text(final_title):
        sources = (
            ("post_title", fields["title"]),
            ("post_body", fields["body"]),
            *(("comment", line) for line in fields["comments"].splitlines()),
        )
        relation = gate.edition_current_relation_from_sources(sources, final_title)
        edition_pub = gate.EditionPublicationState(
            source_checked=True,
            current_relation=relation,
            competing_variant_titles=(),
            explicit_edition_markers=relation.markers if relation.status == "affirmed" else (),
        )

    state = gate.GroundingState(
        post_id=post_id,
        candidate_title=final_title,
        candidate_url=verified_url,
        source=VERSION,
        official_title_exists=True,
        row_discusses_work_as_work=True,
        title_resolution_state="resolved",
        work_resolution="resolved",
        scope=gate.ScopeState(scope_kind="current_work", direct_bridge_sources=support_ids),
        candidate_inventory_count=max(1, int(base_decision.get("canonical_group_count") or 1)),
        edition_publication=edition_pub,
        semantic_publication=gate.SemanticPublicationState(
            evidence_status="sufficient",
            media_domain_class="novel_work",
            primary_work_status="unique",
        ),
    )
    contract = gate.evaluate_publish_contract(state, evidence)
    identity_out = gate.apply_publish_contract({}, contract)
    public = identity_out.get("novel_identity") or {}
    decision = identity_out["promotion_decision"]

    out = dict(base_decision)
    out.update({
        "status": decision["status"],
        "title": public.get("official_title"),
        "url": public.get("heretic_url"),
        "bypassed_gate": decision["bypassed_gate"],
        "binding_conflicts": 0,
        "fingerprint": identity_out["publish_contract_input_fingerprint"],
        "contract_identity": identity_out,
        "reasons": decision["reason_codes"],
    })
    return out


# --- Wave 33 (U6): 선택적으로 켜는 작품 엔터티 그래프 ---

WORK_ENTITY_GRAPH_ENV = "M3_WORK_ENTITY_GRAPH"
# 같은 작품의 다른 공식 상품으로 공개 대상을 옮길 수 있는 `WorkEntityGraph.select_best_listing` 사유.
# `default_serial`은 판본 교정(현재 상품이 연재본이 아님)일 때만 센다. 통계만 보고 고른 상품으로
# 연재본을 다른 판매처로 옮기지 않는다.
U6_SWITCH_REASONS = frozenset({"direct_url", "realized_platform", "current_platform_use", "explicit_edition", "default_serial"})
# Wave 34: 환경변수로 지정한 스냅샷은 SQL 조회로 읽는다(`preload=False`, 여는 데 약 1밀리초).
# `M3_WORK_ENTITY_GRAPH_PRELOAD=1`이면 색인을 한꺼번에 적재한다. 캐시 키에 경로와 방식을 모두 넣어
# 한 프로세스가 둘을 함께 갖고 있어도 서로 바뀌지 않는다.
WORK_ENTITY_GRAPH_PRELOAD_ENV = "M3_WORK_ENTITY_GRAPH_PRELOAD"


class _WorkEntityGraphCache(Dict[Tuple[str, bool], WorkEntityGraph]):
    """`(resolved_path, preload)`를 키로 쓰는 프로세스 전역 그래프. 경로만으로 꺼내면(Wave 33 키)
    두 방식의 스냅샷을 모두 버리고 닫아 파일을 놓아준다."""

    def pop(self, key, *default):  # type: ignore[override]
        if not isinstance(key, str):
            return super().pop(key, *default)
        dropped = [super(_WorkEntityGraphCache, self).pop((key, preload), None) for preload in (False, True)]
        dropped = [graph for graph in dropped if graph is not None]
        for graph in dropped:
            graph.close()
        if dropped:
            return dropped[0]
        if default:
            return default[0]
        raise KeyError(key)


_WORK_ENTITY_GRAPHS: Dict[Tuple[str, bool], WorkEntityGraph] = _WorkEntityGraphCache()
_WORK_ENTITY_GRAPHS_LOCK = threading.Lock()


def resolve_work_entity_graph(explicit: Optional[Any] = None) -> Optional[Any]:
    """파이프라인의 작품 엔터티 그래프. 명시한 객체, `M3_WORK_ENTITY_GRAPH`가 가리키는 스냅샷, None 순으로
    정한다. 스냅샷은 프로세스마다 한 번 적재해 모든 worker가 공유한다. 열리지 않는 경로는 예외를
    던지므로, 쓰라고 지정한 그래프 없이 조용히 실행되는 일은 없다."""
    if explicit is not None:
        return explicit
    raw = str(os.environ.get(WORK_ENTITY_GRAPH_ENV) or "").strip()
    if not raw:
        return None
    preload = str(os.environ.get(WORK_ENTITY_GRAPH_PRELOAD_ENV) or "").strip() == "1"
    key = (str(Path(raw).resolve(strict=True)), preload)
    with _WORK_ENTITY_GRAPHS_LOCK:
        graph = _WORK_ENTITY_GRAPHS.get(key)
        if graph is None:
            graph = _WORK_ENTITY_GRAPHS[key] = WorkEntityGraph(key[0], preload=preload)
        return graph


# --- Wave 34 (Policy B): `hybrid_routed`는 근거가 약한 두 경우에 통합 검증기보다 U2를 먼저 부른다 ---

VERIFIER_MODE_HYBRID_ROUTED = "hybrid_routed"
HYBRID_ROUTED_T2_FLAGS = frozenset({"t2_discovery", "t2_web_decoded_alias", "candidate_source_t2"})
HYBRID_ROUTED_U2_FLAGS = frozenset({"ocr_only_grounding", "official_snapshot_fts"})


def hybrid_routed_needs_u2(verifier_mode: str, risk_flags: Sequence[str]) -> bool:
    """Policy B: `hybrid_routed`에서 T2가 가져오지 않은 후보가 OCR이나 공식 스냅샷 전문 검색 결과에만
    기대면 U2에 먼저 묻는다. 플래그 목록을 자르기 전의 전체 목록에서 읽는다."""
    flags = set(risk_flags)
    has_t2 = bool(flags & HYBRID_ROUTED_T2_FLAGS)
    return verifier_mode == VERIFIER_MODE_HYBRID_ROUTED and not has_t2 and bool(flags & HYBRID_ROUTED_U2_FLAGS)


def pre_uev_focus_triggers(fields: Dict[str, Any], decision: Dict[str, Any], title: str, *,
                           u2_triggers: Sequence[str] = (), has_image: bool = False,
                           u2_bypass_hint: str = "") -> Tuple[List[str], List[str]]:
    """`unified_uev`가 읽는, 제안된 공개 하나의 SubjectFocus 트리거.

    `(all_triggers, legacy_triggers)`를 반환한다. `legacy_triggers`는 기존 SubjectFocus 단계가 쓰던 해석이다.
    제목 표기 때문에 U2를 건너뛰었으면(`u2_bypass_hint`가 "headline_surface_"로 시작) U2 트리거 없이,
    아니면 포함해서 계산한다. `all_triggers`는 그 경우 다른 쪽 해석까지 더한 것으로, 검증기가 위험
    플래그로 받는다.

    결정론적 보류는 기존 해석으로 결정한다.
        pre_uev_deterministic_block(pre_uev_focus_triggers(...)[1])
    `decision`은 파이프라인이 SubjectFocus에 넘기는 것과 같은 공개 결정이다. `author_named_works`를 담고,
    알 수 있으면 `official_metadata`, `rival_authors_map`, `series_subtitle_rivals`도 담는다.
    """
    with_u2 = _image_aware_triggers(
        fields, decision, title,
        lambda view: check_subject_focus_triggers(view, decision, title, u2_triggers=u2_triggers, has_image=has_image))
    if not str(u2_bypass_hint or "").startswith("headline_surface_"):
        return list(with_u2), list(with_u2)
    legacy = _image_aware_triggers(
        fields, decision, title,
        lambda view: check_subject_focus_triggers(view, decision, title, u2_triggers=(), has_image=has_image))
    return merge_risk_flags(with_u2, legacy), list(legacy)


# Wave 42B. 모든 공개 결정보다 뒤에서 읽기만 하는 관찰자.
_RECALL_WORD = re.compile(r"[a-z0-9가-힣ㄱ-ㅎ]+")
_RECALL_PARTICLE = re.compile(r"(?:이랑|이라|이나|에게|이라서|과|와|을|를|의|는|은|가|이|도|만|랑|로|에|한테|부터|처럼)$")
_RECALL_TAG = re.compile(r"^(?:\s*\[[^]]+\]\s*)+")
_RECALL_DIGITS = re.compile(r"(?<=[가-힣])[0-9]+(?=[가-힣])")
_RECALL_CROSS = re.compile(r"비교|추천\s*좀|비슷한|같은\s*(?:작품|소설)|(?:^|\s)vs(?:$|\s)|찾아줘|여러\s*작품|뭐\s*읽을까", re.I)
_RECALL_CONTEXT = re.compile(r"\d+\s*화|이번화|연재|연중|독자|완결|주인공|히로인|정실|재밌|재미|스포|읽|줄거리|회차|내용|작가|분량|연참")
_RECALL_IDLE = frozenset((
    "이거 요즘 요새 너무 이런 지금 오늘 진짜 솔직히 이제 어제 그냥 근데 다시 이번 제목 일단 작가 추천 이건 주인공 진심 소설 "
    "보는 있음 그거 개웃기 시발 버튜버 아니 저거 있는데 이게 주인 어떻게 작품 아직 지금까지 사람 개인적 공식 하는 그리고 보고 존나 읽고 이번화"
).split())
_RECALL_CAP = 1024
_RECALL_COLUMNS = ("id,title,normalized_title,platform,product_id,canonical_url,authors_json,"
                   "first_published_at,views,chapter_count")
_RECALL_INDEX_LOCK = threading.Lock()
_RECALL_INDEXES = WeakKeyDictionary()


def _merge_trace(groups):
    """자르기 전에 scalar 값을 복사한다. 진단용 식별자는 판정기의 작품 묶음에 넣지 않는다."""
    return [
        {"rank": position, "title": group.title, "score": group.top_score, "exposed": position <= MAX_T1_CANDIDATES,
         "products": [
             {"source": row.get("source_partition") or row.get("source_kind") or "",
              "match": row.get("match_type"), "score": row.get("score"),
              "product_key": (f"{row['platform']}:{row['product_id']}" if row.get("platform") and row.get("product_id")
                              else canonical_official_url(row.get("url")) or row.get("edition_id") or "")}
             for row in group.rows]}
        for position, group in enumerate(groups, 1)
    ]


def _record_merge_trace(diagnostics, stage, groups):
    """관찰에 실패해도 어느 판정기도 중단시키지 않고 예외 문구도 드러내지 않는다."""
    try:
        diagnostics[stage] = _merge_trace(groups)
    except Exception as exc:
        diagnostics.pop(stage, None)
        diagnostics.setdefault("merge_trace_errors", {})[stage] = type(exc).__name__


def _recall_forms(word):
    return sorted({v for v in (word, _RECALL_PARTICLE.sub("", word)) if 2 <= len(v) <= 28 and v not in _RECALL_IDLE})


def _recall_terms(text):
    return {v for word in re.findall(r"[가-힣]{2,}", text) for v in _recall_forms(word)
            if len(v) <= 6 and not v.endswith(("니다", "한다", "있다", "해서", "하는", "없는", "같은",
                                              "하는데", "했다", "된다", "인데", "하고", "하는거", "으로", "에서"))}


def _recall_answers(speakers):
    questions, previous = set(), False
    parents = {r["reply_to"] for r in speakers if r.get("reply_to")}
    for record in speakers:
        line = _strip_dc_app_footer(record["text"])
        parent = record.get("reply_to")
        if ((parent in questions if parent else previous) and 1 <= len(line) <= 100
                and not re.search(r"추천|차라리|비슷|더\s*(?:재밌|좋)|말고|아닌|아니|보다는|같은\s*작품|[?？]|웹툰|드라마", line)):
            stores = {m.lastgroup for m in PLATFORM_MENTION_RE.finditer(line)}
            urls = official_urls_in_text(line)
            name = norm_compact(PLATFORM_MENTION_RE.sub(" ", re.sub(r"https?://\S+", " ", line)))
            if len(stores) <= 1 and len(urls) <= 1 and (urls or 3 <= len(name) <= 35):
                yield (name, next(iter(stores), ""), next(iter(urls), ""),
                       bool(record.get("same_author_verified") or record.get("same_author_nick")))
        previous = ((re.search(r"제목|ㅈㅁ|뭐\s*봄|뭐\s*읽|무슨\s*소설", line) or comment_title_query(line))
                    and not re.search(r"사진|짤|그림|영상|음악|추천|다른|표지|노래", line))
        if previous and record.get("comment_id"):
            questions.add(record["comment_id"])
            # 실제 스레드 연결이 있으면, 무관할 수도 있는 바로 다음 댓글보다 우선한다.
            previous = record["comment_id"] not in parents


def _word_initials(title):
    return "".join(w[0] for w in _RECALL_WORD.findall(_RECALL_TAG.sub("", title).lower()))


def _recall_distance(left, right):
    if len(left) != len(right):
        return 99
    return sum(1 if _is_single_jamo_substitution(a, b) else 99 for a, b in zip(left, right) if a != b)


def _split_title(word, title):
    return (4 <= len(word) <= 9 and len(title) <= len(word) + 6 and
            any(title.startswith(word[:i]) and title.endswith(word[i:]) for i in range(2, len(word)-1)))


class _RecallIndex:
    """열린 스냅샷을 쓰는 worker들이 공유하는 불변 색인 하나. SQLite handle은 보관하지 않는다."""

    @classmethod
    def shared(cls, catalog, official, db):
        with _RECALL_INDEX_LOCK:
            cached = _RECALL_INDEXES.get(official)
            if cached is None or cached[0] is not catalog:
                # 비용이 큰 scan 전에 호환성을 확인한다(예전 L2 스냅샷에는 synopsis가 없다).
                required = set(_RECALL_COLUMNS.split(",")) | {"synopsis"}
                columns = {row[1] for row in db.execute("PRAGMA table_info(product)")}
                if not required.issubset(columns):
                    raise ValueError("incompatible recall snapshot")
                index = cls(catalog, db)
                index.has_date_source = "first_published_source" in columns
                cached = (catalog, index)
                _RECALL_INDEXES[official] = cached
            return cached[1]

    def __init__(self, catalog, db):
        self.aliases, self.initials, self.tails = defaultdict(set), defaultdict(set), defaultdict(set)
        self.l1 = {}
        for item in getattr(catalog, "items", {}).values():
            key = norm_compact(item["title"])
            self.l1[key] = item
            if 4 <= len(key) <= 12:
                self.tails[key[-3:]].add(key)
            for alias in item.get("aliases") or ():
                name = norm_compact(alias)
                if len(name) >= 2:
                    self.aliases[_RECALL_DIGITS.sub("", name)].add((name, key))
                if len(name) >= 3:
                    self.initials[_hangul_initials(name)].add((name, key))
        # posting 하나는 8바이트다. 아래의 정확한 비교가 CRC 충돌을 걸러낸다. 충돌까지 포함해
        # 넘친 bucket은 모호한 것으로 본다. 잘린 목록을 유일한 결과로 다루지 않는다.
        packed = []
        for pid, title, key in db.execute("SELECT id,title,normalized_title FROM product"):
            if not key or not 0 <= pid < 2**32:
                continue
            if len(key) >= 4:
                packed.append(self._start("j", _hangul_initials(key[:4])) + pid)
            initial = _word_initials(title)
            if len(initial) >= 3:
                packed.append(self._start("w", initial[:3]) + pid)
            if title.startswith("["):
                plain = norm_compact(_RECALL_TAG.sub("", title))
                if plain[:2] != key[:2]:
                    packed.append(self._start("t", plain[:2]) + pid)
        packed.sort()
        self.postings = array("Q", packed)
        del packed
        self.rare = self._rare_synopsis_terms(db)

    @staticmethod
    def _start(tag, key):
        return crc32((tag + key).encode("utf-8")) << 32

    def ids(self, tag, key):
        start = self._start(tag, key)
        lo, hi = bisect_left(self.postings, start), bisect_left(self.postings, start + 2**32)
        if hi - lo > _RECALL_CAP:
            return None
        return [p - start for p in self.postings[lo:hi]]

    def _rare_synopsis_terms(self, db):
        # 소개글 단어쌍만으로는 관찰을 정당화할 수 없다. 드문 단어 하나만으로 쓸 수 있는 것은
        # L1이 아는 제목 꼬리뿐이므로, 그 어휘에 대해서만 전체 문서 빈도를 센다.
        wanted = {}
        for key in self.l1:
            if not 4 <= len(key) <= 12:
                continue
            for pid, text in db.execute("SELECT id,synopsis FROM product WHERE normalized_title=?", (key,)):
                terms = {word for word in _recall_terms(text or "") if len(word) >= 3 and word not in key}
                if terms:
                    wanted[pid] = terms
        if not wanted:
            return {}
        counts = dict.fromkeys(set().union(*wanted.values()), 0)
        starts = defaultdict(int)
        for word in counts:
            starts[word[:3]] += 1
        words = re.compile(r"[가-힣]{3,}")
        for text, in db.execute("SELECT synopsis FROM product WHERE synopsis IS NOT NULL"):
            seen = set()
            for word in words.findall(text):
                if len(word) > 10 or word[:3] not in starts:
                    continue
                if word in counts:
                    seen.add(word)
                root = _RECALL_PARTICLE.sub("", word)
                if root in counts:
                    seen.add(root)
            for word in seen:
                counts[word] += 1
                if counts[word] > 8:
                    del counts[word]
                    prefix = word[:3]
                    starts[prefix] -= 1
                    if starts[prefix] == 0:
                        del starts[prefix]
        return {pid: terms.intersection(counts) for pid, terms in wanted.items() if terms.intersection(counts)}

class _RecallProbe:
    """글마다 따로 실행하는 조회 묶음. 어느 후보 병합에도 행을 넣지 않는다."""

    def __init__(self, index, db, fields):
        self.index, self.db, self.fields = index, db, fields
        self.day = publication_day(fields.get("post_day"))
        self.raw = defaultdict(dict)
        self.prefixes = {}
        self.ambiguous = 0

    def rows(self, where, args):
        source = ",first_published_source" if self.index.has_date_source else ""
        sql = f"SELECT {_RECALL_COLUMNS}{source} FROM product WHERE {where} LIMIT ?"
        rows = self.db.execute(sql, (*args, _RECALL_CAP+1)).fetchall()
        if len(rows) > _RECALL_CAP:
            self.ambiguous += 1
            return ()
        if source:
            rows = [dict(row, first_published_at=None) if is_series_modification_source(row["first_published_source"])
                    else row for row in rows]
        return sorted(rows, key=lambda row: row["id"])

    def postings(self, tag, key):
        ids = self.index.ids(tag, key)
        if ids is None:
            self.ambiguous += 1
            return ()
        if not ids:
            return ()
        return self.rows("id IN (" + ",".join("?" for _ in ids) + ")", ids)

    def prefix(self, key):
        prefix = key[:2]
        if prefix not in self.prefixes:
            before = self.ambiguous
            bounds = (prefix, prefix + "\U0010ffff")
            # 상품 데이터를 읽기 전에 covering index로 매우 흔한 키를 거른다.
            if self.db.execute("SELECT 1 FROM product WHERE normalized_title>=? AND normalized_title<? "
                               "LIMIT 1 OFFSET ?", (*bounds, _RECALL_CAP)).fetchone():
                self.ambiguous += 1
                self.prefixes[prefix] = ()
                return ()
            plain = self.rows("normalized_title>=? AND normalized_title<?", bounds)
            tagged = self.postings("t", prefix)
            if len(plain) + len(tagged) > _RECALL_CAP:
                self.ambiguous += 1
            self.prefixes[prefix] = [*plain, *tagged] if before == self.ambiguous else ()
        return self.prefixes[prefix]

    def writers(self, name):
        # query 조각은 _RECALL_WORD의 토큰이다. 사용자가 쓴 FTS 문법을 그대로 넣지 않는다.
        return self.rows("id IN (SELECT rowid FROM product_fts WHERE product_fts MATCH ? LIMIT ?)",
                         (f'authors:"{name}"*', _RECALL_CAP+1))

    def offer(self, method, row, score, signal, *, strong=True, strict=True):
        day = publication_day(row["first_published_at"])
        if day and self.day and day > self.day:
            return
        key = row["normalized_title"]
        item = {"title": row["title"], "method": method, "signal": list(signal),
                "product_key": f"{row['platform']}:{row['product_id']}", "score": score + int(bool(day and self.day)),
                "strong": bool(strong), "strict": bool(strict)}
        prior = self.raw[method].get(key)
        if not prior or (item["strong"], item["score"]) > (prior["strong"], prior["score"]):
            self.raw[method][key] = item

    def family(self, method, key, score, signal, strong=True):
        for row in self.rows("normalized_title=?", (key,)):
            self.offer(method, row, score, signal, strong=strong)

    def propose(self, catalog, speakers, t2):
        head, body, replies = (self.fields.get(k) or "" for k in ("title", "body", "comments"))
        authored = head + "\n" + body[:600]
        if _RECALL_CROSS.search(head + "\n" + body[:350]):
            return
        words = _RECALL_WORD.findall(re.sub(r"https?://\S+", " ", head).lower())[:14]
        context = bool(_RECALL_CONTEXT.search(authored))
        terms = _recall_terms(authored)
        people = defaultdict(set)
        for term in terms:
            for number, kind in getattr(catalog, "person_exact", {}).get(term, ()):
                if kind == "characters" and number in catalog.items:
                    people[number].add(term)
        for number, hits in people.items():
            distinct = sorted(w for w in hits if not any(w != v and w in v for v in hits))
            if len(distinct) >= 2:
                self.family("L1_people", norm_compact(catalog.items[number]["title"]), 98, distinct)
        for name, platform, url, author in _recall_answers(speakers):
            if url:
                for row in self.rows("canonical_url=?", (url,)):
                    self.offer("answer_url", row, 113, ["link", author])
            if not name:
                continue
            for _, key in sorted(self.index.aliases.get(name, ())):
                self.family("answer_alias", key, 99, [name, author], author)
            for row in self.prefix(name):
                if platform and row["platform"] != platform:
                    continue
                key = row["normalized_title"]
                if key == name:
                    self.offer("answer_title", row, 109, [name, author])
                elif len(name) >= 4 and key.startswith(name) and len(name)*2 >= len(key):
                    self.offer("answer_prefix", row, 93, [name, author], strong=platform or author or len(name) >= 6)

        for i, word in enumerate(words):
            if i < 6:
                for a in _recall_forms(word):
                    simple = _RECALL_DIGITS.sub("", a)
                    if simple != a:
                        for other, key in sorted(self.index.aliases.get(simple, ())):
                            if other != simple:
                                self.family("alias_digits", key, 93, [a, simple])
                    if len(a) >= 3:
                        for other, key in sorted(self.index.initials.get(_hangul_initials(a), ())):
                            if _recall_distance(a, other) == 1:
                                self.family("alias_jamo", key, 91, [a, other], context)
            if word.isnumeric() or word in _RECALL_IDLE or not 2 <= len(word) <= 28:
                continue
            for end in range(i+1, min(len(words), i+4)+1):
                long = "".join(words[i:end])
                if not re.fullmatch(r"[가-힣]{7,20}", long):
                    continue
                initial = _hangul_initials(long)
                for row in self.postings("j", initial[:4]):
                    key = row["normalized_title"]
                    if (len(long)*3 >= len(key)*2 and _hangul_initials(key).startswith(initial)
                            and 1 <= _recall_distance(long, key[:len(long)]) <= 2):
                        self.offer("title_typo", row, 88, [long])

            for a in _recall_forms(word):
                if len(a) == 3 and re.fullmatch(r"[가-힣]+", a):
                    for known in sorted(self.index.tails.get(a, ())):
                        for row in self.rows("normalized_title=?", (known,)):
                            hits = sorted(w for w in self.index.rare.get(row["id"], ()) if w in terms and w not in replies)
                            if hits:
                                self.offer("tail_name", row, 98, [a, *hits])
                if 3 <= len(a) <= 6 and a in words[:3]:
                    for row in self.postings("w", a[:3]):
                        if _word_initials(row["title"]).startswith(a):
                            day = publication_day(row["first_published_at"])
                            strong = ((row["views"] or 0) >= 100000 and (row["chapter_count"] or 0) >= 30
                                      and context and day and self.day and day <= self.day)
                            self.offer("word_initial", row, 69, [a], strong=strong)
                    if re.fullmatch(r"[ㄱ-ㅎ]{5,}", a):
                        for row in self.postings("j", a[:4]):
                            if _hangul_initials(row["normalized_title"]).startswith(a):
                                self.offer("choseong", row, 70, [a], strong=context)
                if len(a) >= 5 and context:
                    for n in range(3, min(len(a)-2, 6)+1):
                        for row in self.writers(a[:n]):
                            if (row["normalized_title"].startswith(a[n:]) and
                                    any(norm_compact(x).startswith(a[:n]) for x in json.loads(row["authors_json"]))):
                                self.offer("author_fragment", row, 89, [a[:n], a[n:]])
                pairs = [b for b in _recall_forms(words[i+1]) if len(a+b) >= 5] if i+1 < len(words) else []
                if len(a) < 4 and not pairs:
                    continue
                for row in self.prefix(a):
                    key, title = row["normalized_title"], row["title"]
                    plain = norm_compact(_RECALL_TAG.sub("", title)) if title.startswith("[") else key
                    for base in sorted({key, plain}):
                        if not base.startswith(a[:2]):
                            continue
                        if base.startswith(a):
                            for b in pairs:
                                offset = base.find(b, len(a))
                                if offset < 0 or len(base) > len(a+b)+11:
                                    continue
                                tagged = base != key
                                repeated = len(a) >= 3 and a in body and b in body
                                strong = (offset <= len(a)+1 and (len(a+b) >= 6 or context)) or repeated
                                self.offer("tag_pair" if tagged else "title_pair", row, 94 if tagged else 86,
                                           [a, b], strong=strong, strict=tagged or repeated or len(a+b)+2 >= len(key))
                            if len(a) >= 4 and len(base) <= len(a)*2+6:
                                tokens = _RECALL_WORD.findall(title.lower())
                                spaced = len(tokens) >= 2 and not any(t.startswith(a) for t in tokens)
                                lead = re.split(r"[:：|–\-〈《\[(]", title, maxsplit=1)[0]
                                exact = a == norm_compact(lead) and (len(a) >= 6 or (len(lead.split()) >= 2 and lead != title))
                                self.offer("title_prefix", row, 81, [a], strong=spaced or len(a) >= 6, strict=exact)
                        elif _split_title(a, base):
                            self.offer("split_title", row, 83, [a], strong=re.search(r"\d+\s*화", authored))
        if re.search(r"신작|새\s*작품", head) and self.day:
            for word in words[:3]:
                if not 3 <= len(word) <= 28 or word in _RECALL_IDLE:
                    continue
                for row in self.writers(word):
                    if word not in {norm_compact(a) for a in json.loads(row["authors_json"])}:
                        continue
                    day = publication_day(row["first_published_at"])
                    hits = sorted(t for t in terms if t != word and t in row["normalized_title"] and t in body and t in replies)
                    if day and hits and 0 <= (self.day-day).days <= 90:
                        self.offer("writer_recent", row, 78, [word, *hits])
        for url in t2.get("official_urls_found") or ():
            for row in self.rows("canonical_url=?", (canonical_official_url(url),)):
                key = row["normalized_title"]
                for a in words[:6]:
                    if len(a) >= 4 and (_split_title(a, key) or (key.startswith(a) and len(a)*2 >= len(key))):
                        self.offer("receipt_clue", row, 110, [a])

    def select(self, visible):
        def choose(strict):
            ranked = []
            for method, group in self.raw.items():
                if strict and method == "title_prefix" and len(group) != 1:
                    continue
                choices = [item for item in group.values() if item["strong"] and (not strict or item["strict"])]
                if len(choices) == 1:
                    ranked += choices
            ranked.sort(key=lambda r: (-r["score"], r["method"], r["title"]))
            if not ranked or any(r["score"] >= ranked[0]["score"]-5 and
                                 norm_compact(r["title"]) != norm_compact(ranked[0]["title"]) for r in ranked[1:]):
                return None
            return ranked[0]

        picked = choose(True)
        if (picked and picked == choose(False)
                and norm_compact(picked["title"]) not in {norm_compact(t) for t in visible}):
            return {k: picked[k] for k in ("method", "title", "product_key", "signal")}
        return None


def _observe_unresolved(catalog, official, fields, speakers, visible, t2):
    if not callable(getattr(official, "_reader", None)):
        return {}
    with official._reader() as db:
        index = _RecallIndex.shared(catalog, official, db)
        probe = _RecallProbe(index, db, fields)
        probe.propose(catalog, speakers, t2)
        choice = probe.select(visible)
        result = {"ambiguous_keys": probe.ambiguous}
        if choice:
            result["shadow_only"] = choice
        return result


class _TieredIdentity(PickvelIdentity):
    work_attribution: dict
    product_tier: dict
    review_queue: dict


class _TieredOutput(PickvelOutputItemV2):
    # Pydantic은 선언된 필드 타입에 따라 중첩 모델을 직렬화한다.
    identity: _TieredIdentity


# 결정론적 T1 코드만 관찰자 밖으로 내보낸다. 판정기는 임의의 문장도 넣을 수 있다.
_T1_CODES = frozenset("""
    no_candidates llm_assessment webtoon_ocr_platform_guard bait_troll_political_ocr_guard
    llm_other_media_or_adaptation llm_multi_work_or_comparison llm_author_new_or_other_work
    author_title_other_official_work question_conflicts_with_official_link conditional_comment_without_work_anchor
    comparison_simile_with_other_ocr author_new_work_surface_guard headline_episode_work_tag_mismatch
    fanfic_bracket_mismatch character_lookup_without_independent_surface active_binding_conflict existence_unverified
    comment_only_non_title_request recommendation_request_not_single_work ungrounded_candidate_surface
    snapshot_page_unverified snapshot_title_mismatch character_lookup_page_unverified character_lookup_title_mismatch
    quote_ungrounded:invalid_source quote_ungrounded:none_source quote_ungrounded:empty quote_ungrounded:too_short
    quote_ungrounded:ambiguous quote_ungrounded:not_found
""".split())


def _initial_t1_t2_branch(decision, answer, count, triggered, mode):
    reply = answer or {}
    reason = str(decision.get("role_reason") or "").strip()
    raw = str(reply.get("search_query_hint") or "").strip()
    hint = clean_search_hint(raw)
    state = ("no_answer" if answer is None else "empty" if not raw else
             "short_after_clean" if len(norm_compact(hint)) < 2 else
             "long_after_clean" if len(hint) > 50 else "valid")
    flags = ("is_other_media_or_adaptation", "is_multi_work_or_comparison", "is_author_new_or_other_work")
    return dict(t1_status=decision["status"], t1_role=decision.get("role"),
                t1_reason=reason if reason in _T1_CODES else ("free_text" if reason else "missing"),
                t1_selected_cid=reply.get("selected_cid"), t1_answer_role=reply.get("role"),
                t1_negative_flags=sum(1 << i for i, key in enumerate(flags) if reply.get(key)),
                hint_state=state, t2_triggered=triggered, t2_mode=mode, initial_candidate_count=count)


_RENDERED_EP1 = {"novelpia_rendered_ep1_v1", "novelpia_rendered_ep1_v2", "munpia_ep1_loop_title_v1"}
_EPISODE_LOCK = threading.Lock()
_EPISODE_READS = WeakKeyDictionary()


class _EpisodeEvidenceClient:
    """기존 fetch를 관찰한다. 고정된 페이지 parser는 날짜만 투영하고 브리지 출처는 버린다."""

    def __init__(self, client, cache):
        self._client = client
        # OfficialMetaCache를 공유하는 worker들은 진행 중인 fetch 하나를 함께 쓸 수 있다.
        with _EPISODE_LOCK:
            self._reads = _EPISODE_READS.setdefault(cache, {})

    def __getattr__(self, name):
        return getattr(self._client, name)

    def fetch(self, url, *args, **kwargs):
        response = self._client.fetch(url, *args, **kwargs)
        if isinstance(response, dict) and re.fullmatch(
                r"https://(?:novelpia\.com/novel|www\.munpia\.com/novel/detail)/[0-9]+", url or ""):
            info = response.get("structured_info")
            with _EPISODE_LOCK:
                self._reads.pop(url, None)
                tag = info.get("first_episode_evidence") if isinstance(info, dict) else None
                munpia = url.startswith("https://www.munpia.com/")
                if (isinstance(tag, str) and tag in _RENDERED_EP1
                        and munpia == (tag == "munpia_ep1_loop_title_v1")
                        and response.get("url") == url and response.get("final_url") == url
                        and (info.get("fetch_method") == "crawl4ai" or (munpia and info.get("fetch_method") == "httpx"))
                        and info.get("first_episode_published_source") == "owned_first_episode_row"
                        and isinstance(response.get("text"), str)):
                    self._reads[url] = (info.get("first_episode_published_at"),
                                        hashlib.sha256(response["text"].encode()).hexdigest(), tag)
        return response

    def corroborates(self, url, receipt, metadata):
        with _EPISODE_LOCK:
            read = self._reads.get(url)
            if (read and receipt.get("official_url") == metadata.get("official_url") == url
                    and receipt.get("first_episode_published_source") == "owned_first_episode_row"
                    and read[:2] == (receipt.get("first_episode_published_at"), metadata.get("source_sha256"))):
                return read[2]
            return None


_UNREAD_MENTION = re.compile(
    r"(?:안|못)\s*(?:읽|봤|봐|보|본|봄|볼|건드)|(?:읽|보)지(?:는|도)?\s*(?:않|못)"
    r"|(?:읽은|본)\s*적(?:은|이|도)?\s*없|(?:읽|보)다(?:가)?\s*말았|제목만\s*들어"
    r"|미독|하차|드랍|드롭|(?<!밑)거름(?!망|더미)")
_OP_STORE_LINK = re.compile(
    r"""(?ix)(?<![a-z0-9_.-])(?:https?://)?((?:(?:www|m|book|novel)\.)?"""
    r"""(?:novelpia|munpia|series\.naver|page\.kakao|ridibooks|joara)\.com/[^\s<>"'“”‘’「」『』\[\]]+)""")
_QUOTED_TEXT = re.compile(
    r"""(?is)<(?:blockquote|q)\b[^>]*>.*?(?:</(?:blockquote|q)>|$)|\[quote\b.*?(?:\[/quote\]|$)"""
    r"""|“[^”]*(?:”|$)|‘[^’]*(?:’|$)|"[^"]*(?:"|$)|'[^']*(?:'|$)|「[^」]*(?:」|$)|『[^』]*(?:』|$)""")


def _own_lines(text):
    text = _QUOTED_TEXT.sub("\n", html.unescape(text or ""))
    return [line for line in text.splitlines() if not re.match(r"^\s*(?:[>＞│┃]|(?:인용|댓글|답글)\s*[:：])", line)]


def _op_signal(post, decision, title, url):
    # 일반 본문 채널은 인용과 첨부까지 펼친다. 여기서는 원래 블록을 쓴다.
    header = post.title or ""
    authors = set(_author_credits(decision["u1_verified_receipt"]["author"]))
    for key in ("authors", "official_product_authors", "l1_authors", "verified_page_authors"):
        authors.update(_author_credits(decision.get(key)))
    if any(name and name in norm_compact(header) for name in authors):
        return ""
    body = "\n".join(block.text or "" for block in post.content_blocks or () if block.type == "text")
    # 인용된 링크는 경쟁작을 드러낼 수 있지만 선택한 작품을 뒷받침하지는 못한다.
    for match in _OP_STORE_LINK.finditer(html.unescape(header + "\n" + body)):
        link = "https://" + match[1].rstrip(".,!?)]")
        if canonical_official_url(link) != url:
            return ""
    lines = _own_lines(header) + _own_lines(body)
    text = "\n".join(lines)
    if _UNREAD_MENTION.search(text):
        return ""
    links = {raw.rstrip(".,!?)]") for raw in re.findall(r"https?://[^\s<>]+", text)}
    if url in links:
        return "url"
    full = norm_compact(title)
    prose = [re.sub(r"https?://\S+", "\n", line, flags=re.I) for line in lines]
    if len(full) >= 4 and any(surface_spans(part, {full}, particles_only=True)
                              for line in prose for part in line.splitlines()):
        return "title"
    return ""


def _live_corroboration(post, decision, catalog, rules):
    title, url = decision["title"], decision["url"]
    header = "\n".join(_own_lines(post.title))
    if "C1" in rules:
        base = headline_title_base(edition_text(title))
        if _headline_title_terms(header, base):
            return "C1", "terms", header
        # 등록된 합성어에는 단독으로는 거절되는 범용 명사가 들어 있을 수 있다.
        # 실제 등록 표기에 이웃한 두 제목 단어가 모두 있어야 한다.
        found, names = _headline_work_surface(header, decision, title)
        if found:
            words = re.findall(r"[가-힣a-z0-9]+", base.casefold())
            pairs = {left + right for a, b in zip(words, words[1:])
                     for left in (a, PARTICLE_SUFFIX_RE.sub("", a))
                     for right in (b, PARTICLE_SUFFIX_RE.sub("", b))
                     if left != right and min(len(left), len(right)) >= 2}
            if hits := surface_spans(header, names & pairs, particles_only=True):
                return "C1", "terms", hits[0][2]
    if "C3" in rules and any(decision.get(k) for k in (
            "t2_product_verified", "t2_web_decode", "pre_post_listing", "l1_product_rebound",
            "direct_url_preserved_from", "zero_stub_alternative", *_UEV_BOUND_DECISIONS)):
        return None
    lookup = getattr(catalog, "lookup_character", None)
    if ("C1" in rules or "C3" in rules) and decision.get("l1_binding_grounded") is True and lookup:
        names = {norm_compact(n) for n in _focus_characters(decision)}
        work = work_title_key(title)
        for _, _, name in surface_spans(header, names, particles_only=True):
            owners = lookup(name)
            # L1 결속은 위에서 확인했다. 형제 상품에는 검증된 판매처 URL이 없을 수 있다.
            if work and owners and all(isinstance(row, dict)
                                       and work_title_key(row.get("title") or "") == work
                                       for row in owners):
                return ("C3" if "C3" in rules else "C1"), "character", name
    if "C2" in rules and decision.get("u1_verified_receipt") and (signal := _op_signal(post, decision, title, url)):
        return "C2", signal, url if signal == "url" else title
    return None


class HybridM3Pipeline:
    """expert_main.py가 쓰는 Hybrid M3 조정자. AgenticPipeline 자리에 그대로 끼울 수 있다."""

    def __init__(
        self,
        *,
        llm: LLMClient,
        mcp: MCPClient,
        catalog: Optional[HybridCatalog] = None,
        meta_cache: Optional[OfficialMetaCache] = None,
        official_catalog: Optional[Any] = None,
        enable_adversarial: bool = True,
        enable_t2: bool = True,
        worker_id: int = 0,
        parallel_count: int = 1,
        output_dir: Optional[Path] = None,
        verifier_mode: Optional[str] = None,
        work_entity_graph: Optional[WorkEntityGraph] = None,
        enable_vlm: bool = False,
        enable_ocr: bool = False,
        enable_content_enrichment: bool = False,
        image_fetcher: Any = None,
    ) -> None:
        self.llm = llm
        self.enable_vlm = bool(enable_vlm)
        self.enable_ocr = bool(enable_ocr)
        self.enable_content_enrichment = bool(enable_content_enrichment)
        self.image_fetcher = image_fetcher
        self._content_enricher = CommunityContentEnricher(llm)
        self.product_alignment_mode = resolve_product_alignment_mode()
        self._product_alignment = ProductAlignmentVerifier(llm)
        self.catalog = catalog
        self.official_catalog = official_catalog
        self.meta_cache = meta_cache or OfficialMetaCache(None, writable=False)
        self.mcp = (_EpisodeEvidenceClient(mcp, self.meta_cache)
                    if mcp is not None and isinstance(self.meta_cache, OfficialMetaCache) else mcp)
        self.enable_adversarial = bool(enable_adversarial)
        self.enable_t2 = bool(enable_t2)
        self.worker_id = worker_id
        self.parallel_count = parallel_count
        self.output_dir = output_dir
        self.orchestrator = SimpleNamespace(run_id="", _last_ctx=None)
        self._use_session_knowledge = False
        self.enable_active_learning_queue = False
        self._t1_judge = HybridT1Judge(llm)
        self._adv_verifier = NarrowAdversarialVerifier(llm)
        self._subject_focus_verifier = SubjectFocusVerifier(llm)
        # Wave 32 (U4): `legacy`는 U2 -> SubjectFocus를 유지하고 `unified_uev`는 두 검사를 호출 한 번으로 합친다.
        self.verifier_mode = resolve_verifier_mode(verifier_mode)
        # Wave 34: `hybrid_routed`는 통합 경로에, 근거가 약한 두 경우의 U2 선행 호출을 더한 것이다.
        self._uev_enabled = self.verifier_mode in (VERIFIER_MODE_UNIFIED, VERIFIER_MODE_HYBRID_ROUTED)
        self._uev_verifier = UnifiedEvidenceVerifier(llm)
        # Wave 33 (U6): 객체를 넘기거나 `M3_WORK_ENTITY_GRAPH`가 스냅샷을 가리키지 않으면 None이다.
        self.work_entity_graph = resolve_work_entity_graph(work_entity_graph)
        self._sf_author_cache: Dict[str, List[str]] = {}
        self._sf_author_cache_lock = threading.Lock()
        prewarm = getattr(self.official_catalog, "title_count", None)
        if callable(prewarm):
            try:
                prewarm()
            except Exception:
                pass

    def verify_final_source_context_serialization(
        self,
        result: Any,
        result_dict: Dict[str, Any],
        *,
        stage: str = "model_dump",
    ) -> Dict[str, Any]:
        receipt = getattr(result, "__dict__", {}).get("_final_source_context_receipt")
        if not isinstance(receipt, dict) or id(result) != receipt.get("output_id"):
            raise ValueError(f"hybrid_m3 final source receipt missing or mismatched at {stage}")
        return {"engine": VERSION, "stage": stage, "ok": True, "post_id": result.post_id}

    def _trace_final_source_observation(self, observation: Dict[str, Any]) -> None:
        return None

    def process_post_with_recovery_context(self, post: PostInput) -> Tuple[PickvelOutputItemV2, None]:
        return self.process_post(post), None

    def _lookup_sf_rival_authors(self, title: str) -> List[str]:
        """SF에 보여 줄 경쟁작의 공식 작가를 크기가 제한된 캐시로 읽기 전용 조회한다."""
        if self.official_catalog is None:
            return []
        cache_key = norm_compact(edition_text(title))
        if not cache_key:
            return []
        with self._sf_author_cache_lock:
            cached = self._sf_author_cache.get(cache_key)
        if cached is not None:
            return list(cached)
        lookup_fn = (
            getattr(self.official_catalog, "lookup_product_homonyms", None)
            or getattr(self.official_catalog, "lookup_exact_title", None)
        )
        authors: List[str] = []
        if callable(lookup_fn):
            try:
                rows = lookup_fn(title) or ()
            except Exception:
                rows = ()
            seen: set[str] = set()
            for row in rows:
                for raw_a in (row.get("authors") or ()):
                    a = str(raw_a or "").strip()
                    if a and a not in seen:
                        seen.add(a)
                        authors.append(a)
                        if len(authors) >= 4:
                            break
                if len(authors) >= 4:
                    break
        with self._sf_author_cache_lock:
            if len(self._sf_author_cache) >= _SF_AUTHOR_CACHE_MAX and cache_key not in self._sf_author_cache:
                self._sf_author_cache.pop(next(iter(self._sf_author_cache)))
            self._sf_author_cache[cache_key] = list(authors)
        return authors

    def _find_series_subtitle_rivals(
        self, fields: Dict[str, str], decision: Dict[str, Any], title: str,
    ) -> List[Dict[str, Any]]:
        """작가가 겹치지 않는 '<series> - <title>' 동명 작품을 읽기 전용 FTS로 제한된 횟수만 찾는다."""
        if (
            self.official_catalog is None
            or decision.get("surface_grounding_reason") not in {"exact_base_title", "exact_2char_title_token"}
        ):
            return []
        reader_fn = getattr(self.official_catalog, "_reader", None)
        if not callable(reader_fn):
            return []
        plain = edition_text(title).strip()
        proposed_key = work_title_key(title)
        if len(proposed_key) < 2 or not plain:
            return []
        proposed_authors = (
            decision.get("official_product_authors")
            or decision.get("verified_page_authors")
            or decision.get("l1_authors")
            or decision.get("authors")
            or ()
        )
        prop_credits = set(_author_credits(proposed_authors))
        if not prop_credits:
            return []
        phrase = plain.replace('"', '""')
        rivals_by_key: Dict[Tuple[str, Tuple[str, ...]], Dict[str, Any]] = {}
        # v8 카탈로그에는 이 경쟁작이 이미 있으므로 아래 조회는 건너뛴다. 뒷받침 확인은 건너뛰지 않는다.
        for known in decision.get("l1_series_subtitle_rivals") or ():
            raw_t = str(known.get("title") or "")
            parts = _SERIES_SUBTITLE_SEP_RE.split(_SERIES_PARENS_EDITION_RE.sub(" ", edition_text(raw_t)).strip())
            cand_credits = set(_author_credits(known.get("authors") or ()))
            series_part = norm_compact(" ".join(parts[:-1]))
            if len(parts) < 2 or len(series_part) < 2 or not cand_credits or (prop_credits & cand_credits):
                continue
            rivals_by_key.setdefault((norm_compact(edition_text(raw_t)), tuple(sorted(cand_credits))), {
                "title": raw_t,
                "authors": [str(a).strip() for a in known.get("authors") or () if str(a).strip()][:4],
                "why": "series_subtitle_homonym",
                "_credits": cand_credits,
                "_series": series_part,
            })
        try:
            with reader_fn() as conn:
                # Query 1(최대 3개 중): 제안한 기본 제목과 일치하는 주요 판매처 제목.
                rows = [] if rivals_by_key else conn.execute(
                    """
                    SELECT p.title, p.edition_norm, p.authors_json
                    FROM product_fts
                    JOIN product p ON p.id = product_fts.rowid
                    WHERE product_fts MATCH ?
                      AND p.platform IN ('kakaopage', 'naver_series', 'munpia', 'ridibooks', 'novelpia')
                    ORDER BY rank
                    LIMIT 16
                    """,
                    (f'title : "{phrase}"',),
                ).fetchall()
                for r in rows:
                    raw_t = str(r["title"] or "")
                    if DERIVATIVE_RIVAL.search(raw_t) or _SERIES_OST_NOISE_RE.search(raw_t):
                        continue
                    cleaned = _SERIES_PARENS_EDITION_RE.sub(" ", edition_text(raw_t)).strip()
                    parts = _SERIES_SUBTITLE_SEP_RE.split(cleaned)
                    if len(parts) < 2:
                        continue
                    series_part = norm_compact(" ".join(parts[:-1]))
                    sub_part = parts[-1].strip()
                    if len(series_part) < 2 or work_title_key(sub_part) != proposed_key:
                        continue
                    raw_authors = json.loads(r["authors_json"] or "[]")
                    cand_credits = set(_author_credits(raw_authors))
                    if not cand_credits or (prop_credits & cand_credits):
                        continue
                    rkey = (str(r["edition_norm"] or ""), tuple(sorted(cand_credits)))
                    if rkey not in rivals_by_key:
                        rivals_by_key[rkey] = {
                            "title": raw_t,
                            "authors": [str(a).strip() for a in raw_authors if str(a).strip()][:4],
                            "why": "series_subtitle_homonym",
                            "_credits": cand_credits,
                            "_series": series_part,
                        }

                if rivals_by_key:
                    # Query 2-3(최대 2개, 각 8행 이하): 함께 나온 토큰으로 뒷받침을 확인한다. 제목을 먼저 본다.
                    excluded = GENERIC_2CHAR_WORDS | GENERIC_STOP_ABBREV | GENERIC_ENTITY_NAMES | {proposed_key}
                    df_fn = getattr(self.official_catalog, "title_token_df", None)
                    has_df = callable(df_fn)
                    comp_tokens: List[Tuple[int, int, str]] = []
                    seen_tok: set[str] = set()
                    for ch_rank, ch in enumerate(("title", "body")):
                        for w in re.findall(r"[가-힣a-z0-9]+", (fields.get(ch) or "").casefold()):
                            stem = PARTICLE_SUFFIX_RE.sub("", w)
                            tok = stem if len(stem) >= 2 else w
                            if len(tok) < 3 or tok in excluded or tok in proposed_key or tok in seen_tok:
                                continue
                            seen_tok.add(tok)
                            if has_df:
                                df = int(df_fn(tok))
                                if not (0 < df <= 80):
                                    continue
                                comp_tokens.append((ch_rank, df, tok))
                            else:
                                comp_tokens.append((ch_rank, len(comp_tokens), tok))
                    comp_tokens.sort()
                    for _, _, tok in comp_tokens[:2]:
                        q_tok = tok.replace('"', '""')
                        crows = conn.execute(
                            """
                            SELECT p.title, p.authors_json
                            FROM product_fts
                            JOIN product p ON p.id = product_fts.rowid
                            WHERE product_fts MATCH ?
                              AND p.platform IN ('kakaopage', 'naver_series', 'munpia', 'ridibooks', 'novelpia')
                            ORDER BY rank
                            LIMIT 8
                            """,
                            (f'title : "{q_tok}"',),
                        ).fetchall()
                        for cr in crows:
                            ct = str(cr["title"] or "")
                            if DERIVATIVE_RIVAL.search(ct) or _SERIES_OST_NOISE_RE.search(ct):
                                continue
                            c_credits = set(_author_credits(json.loads(cr["authors_json"] or "[]")))
                            if not c_credits or (prop_credits & c_credits):
                                continue
                            c_clean = _SERIES_PARENS_EDITION_RE.sub(" ", edition_text(ct)).strip()
                            c_parts = _SERIES_SUBTITLE_SEP_RE.split(c_clean)
                            if len(c_parts) < 2:
                                continue
                            c_series = norm_compact(" ".join(c_parts[:-1]))
                            c_sub_key = work_title_key(c_parts[-1].strip())
                            if len(c_series) < 2 or c_sub_key == proposed_key:
                                continue
                            ct_key = work_title_key(ct)
                            for rv in rivals_by_key.values():
                                if (
                                    rv["_credits"] & c_credits
                                    and c_series == rv["_series"]
                                    and ct_key != work_title_key(rv["title"])
                                ):
                                    rv.setdefault("sibling_surface", tok)
        except Exception:
            return []

        confirmed = [d for d in rivals_by_key.values() if d.get("sibling_surface")]
        ordered = sorted(confirmed, key=lambda d: d["title"])
        return [
            {
                "title": item["title"],
                "authors": item["authors"],
                "why": item["why"],
                "sibling_surface": item["sibling_surface"],
            }
            for item in ordered[:2]
        ]

    def _collect_sf_rival_context(
        self, fields: Dict[str, str], decision: Dict[str, Any], title: str,
    ) -> Tuple[Dict[str, List[str]], List[Dict[str, Any]]]:
        """읽기 전용으로 경쟁작 작가 표(제목 6개 이하)와 시리즈 부제 동명 경쟁작을 모은다."""
        rival_authors_map: Dict[str, List[str]] = {}
        proposed_key = work_title_key(title)
        if self.official_catalog is not None:
            raw_rivals: List[str] = []
            for key in (
                "competing_same_clue_titles",
                "homonym_author_works",
                "sequel_products",
                "author_headline_competitors",
            ):
                for item in (decision.get(key) or ()):
                    if isinstance(item, str) and item.strip():
                        raw_rivals.append(item.strip())
            for m in (decision.get("other_grounded_work_mentions") or ()):
                if isinstance(m, dict) and str(m.get("title") or "").strip():
                    raw_rivals.append(str(m["title"]).strip())
            seen_keys: set[str] = set()
            checked = 0
            for raw_title in raw_rivals:
                if checked >= 6:
                    break
                parsed = _RIVAL_DISPLAY_CREDIT_RE.fullmatch(raw_title)
                lookup_title = parsed[1].strip() if parsed else raw_title
                tkey = work_title_key(lookup_title)
                if not tkey or tkey == proposed_key or tkey in seen_keys:
                    continue
                seen_keys.add(tkey)
                checked += 1
                authors = self._lookup_sf_rival_authors(lookup_title)
                if not authors and parsed:
                    authors = [
                        a.strip()
                        for a in parsed[2].split(",")
                        if a.strip()
                        and norm_compact(a) not in _RIVAL_NON_AUTHOR_PARENS
                        and not EDITION_TAG_RE.fullmatch(a.strip())
                    ][:4]
                if authors:
                    rival_authors_map[raw_title] = authors
                    if lookup_title != raw_title:
                        rival_authors_map[lookup_title] = authors
        series_rivals = self._find_series_subtitle_rivals(fields, decision, title)
        return rival_authors_map, series_rivals

    def _emit_stage(self, event_type: str, expert: str, post_id: int, detail: str = "") -> None:
        if _monitor_bus is None:
            return
        try:
            _monitor_bus.emit(
                event_type,
                {
                    "worker_id": self.worker_id,
                    "post_id": post_id,
                    "expert": expert,
                    "detail": detail,
                    "engine": VERSION,
                },
            )
        except Exception:
            pass

    def _read_inline_images(self, post: PostInput, fields: Dict[str, Any], pid: int) -> Dict[str, Any]:
        """첨부 이미지를 옮겨 적어 OCR 채널을 채운다. 둘 중 하나라도 꺼졌거나 OCR이 이미 있으면 부르지 않는다."""
        if not (self.enable_vlm and self.enable_ocr) or str(fields.get("ocr") or "").strip():
            return {}

        def activity(name: str, state: str) -> None:
            if _monitor_bus is not None:
                _monitor_bus.emit("worker_activity", {"post_id": pid, "worker_id": self.worker_id, "activity": name,
                                                      "state": state, "at_epoch": time.time()})

        read = extract_inline_post_image_ocr(post, self.llm, image_fetcher=self.image_fetcher, on_activity=activity)
        if not read["images_found"]:
            return {}
        if read["ocr_text"]:
            fields["ocr"] = read["ocr_text"]
            fields["ocr_inline"] = True
        return read

    def _evaluate_with_transcript(self, pid, fields, rows, answer, has_image):
        """OCR이 있으면 후보 게이트가 댓글 표기까지 근거로 인정한다. 전사가 고른 작품과 무관하면 없는 셈 친다."""
        decision, groups = self._evaluate_candidates(pid, fields, rows, answer, has_image)
        if decision.get("status") == "publish" and _transcript_silent(fields, decision, decision.get("title") or ""):
            return self._evaluate_candidates(pid, {**fields, "ocr": ""}, rows, answer, has_image)
        return decision, groups

    def _enrich_published(self, output, fields, decision, stage_notes, image_catalog, pid) -> Dict[str, int]:
        """Stage 2. 판정이 끝난 공개 행에만 내용 필드를 더하며, 실패해도 판정 결과를 바꾸지 않는다."""
        usage = {"prompt_tokens": 0, "completion_tokens": 0}
        if output.identity.publication_status != "published":
            return usage
        title = output.identity.novel_identity.official_title
        try:
            if self.enable_content_enrichment:
                self._emit_stage("expert_start", "ContentEnricher", pid, "stage2 content enrichment")
                result, usage = self._content_enricher.enrich(
                    fields, work_title=title,
                    authors=(decision.get("official_product_authors") or decision.get("verified_page_authors")
                             or decision.get("authors") or ()),
                    stage_notes=stage_notes, image_catalog=image_catalog,
                    official_url=output.identity.novel_identity.heretic_url,
                    aliases=_written_aliases(fields, decision, title),
                    identification_hint=_identification_hint(
                        output.identity, stage_notes, fields=fields, decision=decision, work_title=title))
                self._emit_stage("expert_done", "ContentEnricher", pid, result.augmentation.enrichment_status)
            else:
                promoted = promote_uev_to_augmentation(
                    work_title=title, stage_notes=stage_notes, image_catalog=image_catalog, ocr=fields.get("ocr") or "")
                if promoted is None:
                    return usage
                result = EnrichmentResult(promoted)
            apply_enrichment(output, result)
        except Exception as exc:
            # 내용 증강은 검색 보조 자료다. 여기서 난 오류로 이미 끝난 판정을 잃지 않는다.
            logger.warning("content enrichment not applied: %s", type(exc).__name__)
            try:
                from llm_batch.domain.models import CommunityAugmentation
                err_msg = f"{type(exc).__name__}: {exc}"[:200]
                fallback_aug = promote_uev_to_augmentation(
                    work_title=title, stage_notes=stage_notes, image_catalog=image_catalog,
                    ocr=fields.get("ocr") or "")
                if fallback_aug is not None:
                    fallback_aug = fallback_aug.model_copy(update={
                        "enrichment_status": "failed_fallback",
                        "enrichment_error": err_msg,
                    })
                else:
                    fallback_aug = CommunityAugmentation(
                        augmentation_source="fallback",
                        enrichment_status="failed_fallback",
                        enrichment_error=err_msg,
                    )
                output.analysis.community_augmentation = fallback_aug
            except Exception:
                pass
        return usage

    def _product_title_evidence(self, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """경쟁 상품 URL에 대해서만 이미 가진 메타데이터와 로컬 스냅샷을 확인한다."""
        urls_by_title: dict[str, set[str]] = {}
        for row in rows:
            key = work_title_key(str(row.get("title") or ""))
            url = canonical_official_url(row.get("url"))
            if url:
                urls_by_title.setdefault(key, set()).add(url)
        titles_by_url: dict[str, list[str]] = {}
        for urls in urls_by_title.values():
            if len(urls) < 2:
                continue
            for url in urls - titles_by_url.keys():
                entry = self.meta_cache.get_or_fetch(url) or {}
                meta = entry.get("metadata") or {}
                if (entry.get("status") == "verified" and canonical_official_url(meta.get("official_url")) == url
                        and meta.get("verified_display_title")):
                    titles_by_url[url] = [clean_platform_title(meta["verified_display_title"], url)]
                elif self.official_catalog is not None:
                    titles_by_url[url] = [r["title"] for r in self.official_catalog.lookup_by_url(url)
                                          if canonical_official_url(r.get("url")) == url and r.get("title")]
        return [{**r, "official_product_titles": titles_by_url[url]}
                if (url := canonical_official_url(r.get("url"))) in titles_by_url else r for r in rows]

    def _exact_snapshot_products(self, title: str) -> list[dict]:
        limit = 16
        exact = self.official_catalog.lookup_exact_title(title, limit=limit)
        while len(exact) == limit:
            limit *= 2
            exact = self.official_catalog.lookup_exact_title(title, limit=limit)
        return exact

    def _offer_product(self, platform: str, title: str, source_url: str, source_authors, *,
                       require_author_match: bool = False) -> Optional[dict]:
        """다른 판매처에서 같은 작품을 찾는다. require_author_match이면 두 상품 모두 공식 저자 표기가 있고
        공통 작가가 있어야 하므로, 다른 사람이 쓴 동명 작품을 제안하지 않는다."""
        if not platform or self.official_catalog is None:
            return None
        already_on_platform = official_product_platform(source_url) == platform
        selected = self.official_catalog.lookup_by_url(source_url)
        authors = _author_credits(a for r in selected if canonical_official_url(r.get("url")) == source_url
                                  for a in r.get("authors") or ())
        if not authors:
            entry = self.meta_cache.get_or_fetch(source_url) or {}
            meta = entry.get("metadata") or {}
            if entry.get("status") == "verified" and canonical_official_url(meta.get("official_url")) == source_url:
                authors = _author_credits(re.split(r"[,/;&·]", str(meta.get("author") or "")))
        if not require_author_match:
            authors = authors or _author_credits(source_authors)
        title_key = work_title_key(title)
        matches = {}
        lookup = getattr(self.official_catalog, "lookup_platform_title", None)
        products = lookup(title, platform) if lookup else self._exact_snapshot_products(title)
        for row in products:
            url = canonical_official_url(row.get("url"))
            if official_product_platform(url) != platform or work_title_key(row["title"]) != title_key:
                continue
            # 단행본도 판본 표지를 뗀 제목과 작가가 연재본과 같을 수 있다.
            if not snapshot_matches_live_title(title, row["title"], url):
                continue
            if already_on_platform and url != source_url:
                continue
            names = _author_credits(row.get("authors"))
            if require_author_match and not (authors and names):
                continue
            if authors and names and authors.keys().isdisjoint(names):
                continue
            matches[url] = row
        return next(iter(matches.values())) if len(matches) == 1 else None

    def _cited_products(self, fields: Dict[str, str], proposed_url: str) -> list[dict]:
        """로컬 스냅샷에서 다른 공식 링크를 확인한다. host만 보고 제목을 추정하지 않는다."""
        if self.official_catalog is None:
            return []
        receipts = []
        seen = {proposed_url}
        for channel in ("title", "body", "comments"):
            for url in sorted(official_urls_in_text(fields.get(channel) or "") - seen):
                seen.add(url)
                products = [{"title": r["title"], "authors": r.get("authors") or []}
                            for r in self.official_catalog.lookup_by_url(url)
                            if canonical_official_url(r.get("url")) == url and r.get("title")]
                receipts.append({"channel": channel, "url": url, "snapshot_products": products})
                if len(receipts) == 4:
                    return receipts
        return receipts

    def _replacement_product(self, fields: dict, title: str, source_url: str, authors) -> Optional[dict]:
        """독립된 판본·작가 표기로 빠진 L1 상품을 복구한다."""
        local = _author_credits(authors)
        if not local:
            return None
        authored = "\n".join(fields.get(key) or "" for key in ("title", "body"))
        stores = {m.lastgroup for m in PLATFORM_MENTION_RE.finditer(authored)}
        cited = official_urls_in_text(authored)
        stores.update(official_product_platform(url) for url in cited)
        if outlet := named_offer_platform(fields):
            stores.add(outlet)
        if len(stores) > 1:
            return None
        matches = {}
        for row in self._exact_snapshot_products(title):
            url = canonical_official_url(row.get("url"))
            if (not url or url == source_url or work_title_key(row["title"]) != work_title_key(title)
                    or (stores and official_product_platform(url) not in stores)
                    or (cited and url not in cited) or not snapshot_matches_live_title(title, row["title"], url)):
                continue
            credits = _author_credits(row.get("authors"))
            if local.keys() & credits.keys():
                matches[url] = (row, set(credits))
        if not matches or not set.intersection(*(credits & local.keys() for _, credits in matches.values())):
            return None
        outlets = [official_product_platform(url) for url in matches]
        # 카탈로그의 플랫폼 우선순위를 지킨다. 한 판매처에 ID가 둘 이상이면 판본을 특정할 수 없다.
        return next((row for url, (row, _) in matches.items()
                     if outlets.count(official_product_platform(url)) == 1), None)

    def _fts_episode_context(self, fields: dict, decision: dict, title: str, url: str, groups) -> bool:
        if self.official_catalog is None or decision.get("competing_same_clue_titles") or decision.get("homonym_conflict"):
            return False
        plain = re.sub(r"^(?:\s*\[[^\]]+\]\s*)+", "", edition_text(title))
        words = re.findall(r"[가-힣a-z0-9]+", plain.casefold())
        words = [w for w in words if w not in GENERIC_2CHAR_WORDS | GENERIC_STOP_ABBREV]
        if len(words) < 2:
            return False
        # 두 음절 단어도 조사처럼 보이는 음절로 끝날 수 있다.
        clue = PARTICLE_SUFFIX_RE.sub("", words[0]) if len(words[0]) > 2 else words[0]
        header, body = fields.get("title") or "", fields.get("body") or ""
        if len(clue) != 2 or not any(surface_spans(ch, {clue}) for ch in (header, body)):
            return False
        episode = re.search(r"외전|본편|\d+\s*(?:화|권|회차)|(?:이번|지난|최신|오늘)\s*(?:화|회차|에피소드)", body)
        event = re.search(r"죽(?:여|었|는|임|음)|죽이|살아남|구해|배신|구출|탈출|돌아오|되살|희생"
                          r"|(?:원래|원작|본편)\s*(?:의\s*)?(?:스토리|전개|결말)|결말이\s*바뀌", body)
        if not episode or not event:
            return False
        if any(g.cid != decision.get("selected_cid") and work_title_key(g.title) != work_title_key(title)
               and (work_title_key(g.title) == clue or clue in {norm_compact(a) for a in g.aliases}) for g in groups):
            return False
        products = [row for row in self._exact_snapshot_products(title)
                    if snapshot_matches_live_title(title, row["title"], url)]
        selected = [row for row in products if canonical_official_url(row["url"]) == url]
        if not selected:
            return False
        authors = _author_credits(selected[0].get("authors"))
        # 저자 표기가 충돌하거나 없는 두 번째 상품이 있으면 동명 작품을 가릴 수 없다.
        return all(canonical_official_url(r["url"]) == url or authors.keys() & _author_credits(r.get("authors")).keys()
                   for r in products)

    def _shared_alias_competitors(self, fields, decision, title, products):
        """글에 실제로 나온 표기에 대해 행 내부 충돌과 카탈로그 전체 충돌을 합친다."""
        rivals = set(decision.get("competing_same_clue_titles") or ())
        lookup_shared = getattr(self.catalog, "shared_alias_products", None)
        runtime_clues = {}
        selected = work_title_key(title)
        selected_authors = _author_credits(a for r in products for a in r.get("authors", ()))
        if not selected_authors and not decision.get("l1_author_conflict"):
            selected_authors = _author_credits(decision.get("l1_authors"))
        row_labels = set(decision.get("shared_alias_labels", ()))
        for label in row_labels:
            name, _, credit = label.rpartition(" (")
            same_author = credit.endswith(")") and selected_authors.keys() & _author_credits(credit[:-1].split(",")).keys()
            if DERIVATIVE_RIVAL.search(name or label) or same_author or work_title_key(name or label) == selected:
                rivals.discard(label)
        if row_labels:
            decision["ambiguous_shared_alias"] = bool(row_labels & rivals)
            decision["competing_same_clue_titles"] = sorted(rivals)
        if lookup_shared and decision.get("l1_binding_grounded"):
            surfaces = decision.get("l1_observed_alias_forms", ())
            observed = {key for ch in FIELDS for _, _, key in surface_spans(fields.get(ch) or "", surfaces)}
            # 글자 그대로의 두 단어 머리 구절은 검수 단서이지 등록된 공유 별칭이 아니다.
            independent = set(selected_authors) | set(decision.get("product_characters") or ())
            prefix = headline_prefix_clue(title, fields, independent, {canonical_official_url(p["url"]) for p in products})
            if prefix and prefix not in observed:
                observed.add(prefix)
            else:
                prefix = ""
            for key in sorted(observed, key=lambda s: (-len(s), s)):
                family = {}
                for label in lookup_shared(key):
                    parsed = re.fullmatch(r"(.+) \(([^()]+)\)", label)
                    if not parsed or DERIVATIVE_RIVAL.search(parsed[1]):
                        continue
                    if key == prefix and not work_title_key(parsed[1]).startswith(key):
                        continue
                    family[label] = (work_title_key(parsed[1]), _author_credits(parsed[2].split(",")).keys())
                # 메타데이터에는 예시를 제한된 수만 담으므로 선택한 작품이 빠져 있을 수 있다.
                if selected_authors and not DERIVATIVE_RIVAL.search(title):
                    family.setdefault(title, (selected, selected_authors.keys()))
                same = set().union(*(credits for name, credits in family.values() if name == selected))
                distinct_pair = any(left != right and a and b and a.isdisjoint(b)
                                    for left, a in family.values() for right, b in family.values())
                if not distinct_pair:
                    continue
                same.update(selected_authors)
                others = [label for label, (name, credits) in family.items()
                          if name != selected and credits and same.isdisjoint(credits)]
                if key == prefix and len({family[label][0] for label in others}) < 2:
                    continue
                if others:
                    runtime_clues[key] = others
                    rivals.update(others)
                    if key == prefix:
                        decision["headline_prefix_clue"] = prefix
            if runtime_clues:
                decision["ambiguous_shared_alias"] = True
                decision["official_shared_aliases"] = runtime_clues
                decision["competing_same_clue_titles"] = sorted(rivals)
        return rivals

    def _homonym_review_supported(self, fields, decision, title, url, products, reference):
        """제목이 정확히 일치하고 독립된 상품 기록이 둘 있으면 필수 U2로 보낼 수 있다."""
        if not decision.get("homonym_conflict") or not reference:
            return False
        words = title.split()
        if len(words) < 3 or len(norm_compact(title)) <= 3:
            return False
        phrase = r"(?<!\w)" + r"\s+".join(re.escape(w) for w in words) + r"(?!\w)"
        if not re.search(phrase, fields.get("title") or "", re.I):
            return False
        cached_title = reference.get("verified_display_title") or ""
        if (canonical_official_url(reference.get("official_url")) != url or len(cached_title.split()) < 3
                or not exact_title_integrity_match(title, cached_title)):
            return False
        authors = set(_author_credits(re.split(r"[,/;&·]", reference.get("author") or "")))
        if not authors or not any(
            r.get("binding_verified") and canonical_official_url(r.get("url")) == url
            and len((r.get("title") or "").split()) >= 3 and exact_title_integrity_match(title, r["title"])
            and authors == _author_credits(r.get("authors")).keys()
            for r in products
        ):
            return False

        channels = [fields.get(ch) or "" for ch in FIELDS]
        if any(official_urls_in_text(ch) - {url} for ch in channels):
            return False
        rivals = [r for r in decision.get("homonym_authors") or ()
                  if set(_author_credits(r.get("authors"))) - authors]
        if not rivals:
            return False
        stores = {m.lastgroup for m in PLATFORM_MENTION_RE.finditer(fields.get("body") or "")}
        other_stores = stores - {official_product_platform(url)}
        for rival in rivals:
            other_authors = set(_author_credits(rival.get("authors"))) - authors
            if (official_product_platform(rival["official_url"]) in other_stores
                    or any(surface_spans(ch, other_authors) for ch in channels)):
                return False
            other = self.meta_cache.reference_metadata(rival["official_url"], title)
            if _synopsis_in_post(other.get("synopsis"), work_title_key(title), channels):
                return False
        if any(work_title_key(t) != work_title_key(title) for t in decision.get("author_named_works") or ()):
            return False
        lookup = getattr(self.official_catalog, "author_title_surfaces", None)
        body_titles = lookup({"body": fields["body"]}) if lookup and fields.get("body") else {}
        return all(work_title_key(t) == work_title_key(title) for names in body_titles.values() for t in names)

    def _new_work_author_conflict(self, fields, title, writers):
        header = fields.get("title") or ""
        body = fields.get("body") or ""
        if not writers or "신작" in title or ("신작" not in header and "신작" not in body):
            return False
        key = work_title_key(title)
        names_work = len(key) >= 4 and bool(surface_spans(header, {key}))
        excluded = GENERIC_ENTITY_NAMES | GENERIC_2CHAR_WORDS | GENERIC_STOP_ABBREV | {
            "이번", "어떤", "무슨", "다른", "이런", "그런", "저런", "작가님", "오늘", "요즘"}
        for channel in ("title", "body"):
            for match in re.finditer(r"(?<!\S)(\S+?)[^\S\n]*(?:작가(?:님)?(?:의)?[^\S\n]*)?신작", fields.get(channel) or ""):
                raw = next(iter(_author_credits([match[1]])), "")
                forms = (raw, PARTICLE_SUFFIX_RE.sub("", raw))
                if any(form in writers for form in forms):
                    continue
                for form in dict.fromkeys(forms):
                    if len(form) < 2 or form.isdecimal() or form in excluded:
                        continue
                    # 언급된 작가 이름이 다른 책 제목과 같을 수 있다.
                    # 그 책을 따로 언급했을 때만 신작이 무엇인지 특정할 수 있다.
                    if names_work:
                        if form != key or channel == "body":
                            continue
                        outside_credit = (header[:match.start(1)], header[match.end(1):])
                        if any(surface_spans(part, {key}) for part in outside_credit):
                            continue
                    for catalog in (self.catalog, self.official_catalog):
                        lookup = getattr(catalog, "has_registered_author", None)
                        if lookup and lookup(form):
                            return True
        return False

    def _unsupported_product(self, fields, decision, title, url, page, products, t2):
        """작가나 같은 제목 말고 무엇이 약한 선택을 이 작품에 연결하는지 확인한다."""
        if not self.official_catalog or not (decision.get("t2_product_verified") or decision.get("t2_web_decode")
                                             or decision.get("snapshot_match_types")):
            return ""
        channels = [fields.get(ch) or "" for ch in ("title", "body", "ocr")]
        _, people = _author_channel_support(fields, decision, title, url, self.official_catalog)
        if (people or _title_in_author_channels(fields, title, url) or _title_core_in_post(title, channels)
                or decision.get("l1_binding_grounded")):
            return ""
        authors = _proposed_author_credits(decision, url, self.official_catalog)
        aliases = _compact_names([*(decision.get("aliases") or ()), *(decision.get("product_aliases") or ()),
                                  *(decision.get("l1_observed_alias_forms") or ())]) - authors
        if aliases and any(surface_spans(ch, aliases, particles_only=True) for ch in channels):
            return ""
        lead = decision.get("t2_web_decode") or {}
        clue = norm_compact(lead.get("post_clue") or "")
        matched = norm_compact(decision.get("matched_surface") or "")
        if not clue and matched in authors:
            clue = matched
        other_leads = [norm_compact(item.get("post_clue") or "") for item in decision.get("t2_bridge_leads") or ()
                       if isinstance(item, dict)]
        if any(len(k) >= 2 and k not in authors and any(k in norm_compact(ch) for ch in channels)
               for k in [clue, *other_leads]):
            return ""
        detail = (t2.get("fetched_meta") or {}).get(url) or {}
        meta = (page or {}).get("metadata") or {}
        clues = _synopsis_word_keys(channels)
        facts = _synopsis_word_keys([detail.get("fetched_synopsis"), *(detail.get("fetched_tags") or ()),
                                    meta.get("synopsis"), *(meta.get("tags") or ()),
                                    *(r.get("synopsis") for r in products),
                                    *(tag for r in products for tag in r.get("tags") or ())])
        if any(len(k) >= 2 and not k.isdigit() and k not in authors and k not in norm_compact(title)
               for k in (clues & facts) - _NON_IDENTIFYING_CLUES):
            return ""
        if clue and clue in authors and any(surface_spans(ch, {clue}) for ch in channels):
            lookup = getattr(self.official_catalog, "works_by_homonymous_author", None)
            titles = {work_title_key(t) for t in lookup(clue)} if lookup else set()
            if titles - {work_title_key(title), ""}:
                return "multi_work_author_only"
        written = publication_day(fields.get("post_day"))
        if not written or not (detail.get("fetched_synopsis") or meta.get("synopsis")
                               or any(r.get("synopsis") for r in products)):
            return ""
        day, _ = self._first_existence(url, products, page, written=written)
        if day and day <= written:
            return ""
        # 글쓴이가 본문에서 제목이 아닌 이름을 반복하면 아직 풀리지 않은 구별 단서다.
        body = norm_compact(channels[1])
        if not any(len(k) >= 3 and k not in norm_compact(title) and body.count(k) >= 2 for k in clues):
            return ""
        key = work_title_key(title)
        # 검색 단계와 같은 L2 색인을 쓰되 이번에는 가져온 제목으로 조회한다.
        rivals = self.official_catalog.search(dict.fromkeys(FIELDS, "") | {"title": title}, limit=12)
        for rival in rivals:
            other = canonical_official_url(rival.get("url"))
            registered = product_publication_day(rival)
            if not other or other == url or not registered or registered > written:
                continue
            rival_authors = _author_credits(rival.get("authors") or ())
            if not rival_authors or not authors or any(_same_writer(a, b) for a in authors for b in rival_authors):
                continue
            candidate = work_title_key(rival["title"])
            if key == candidate:
                return "undated_competing_product"
            tokens = [w for w in re.findall(r"[가-힣A-Za-z0-9]+", title) if len(w) >= 3]
            shared = [w for w in tokens if w[:3] in candidate and w[:3] in norm_compact(channels[0])]
            if key[:3] == candidate[:3] and any(
                    w[:3] != key[:3] and key[:2] + w[:3] in norm_compact(channels[0]) for w in shared):
                return "undated_competing_product"
        return ""

    def _publication_path_issue(self, fields, decision, title, url, page, products):
        header, body = fields.get("title") or "", fields.get("body") or ""
        channels = [fields.get(ch) or "" for ch in FIELDS]
        key = work_title_key(title)
        selected = [r for r in products if canonical_official_url(r.get("url")) == url]
        reference = self.meta_cache.reference_metadata(url, title)
        credits = _author_credits(a for r in selected for a in r.get("authors") or ())
        if not credits and reference.get("author"):
            credits = _author_credits(re.split(r"[,/;&·]", reference["author"]))
        if credits:
            decision["official_product_authors"] = sorted(credits.values())
        live = (page or {}).get("metadata") or {}
        if (page or {}).get("status") != "verified" or not (
            canonical_official_url(live.get("official_url")) == url
            and snapshot_matches_live_title(title, live.get("verified_display_title"), url)
        ):
            live = {}
        # 노벨피아 문서의 author는 사이트 개발자일 수 있다. 작가를 나타내는 것은
        # byline뿐이다(스크립트 추정값, 일반 meta 필드, 출처 없는 예전 receipt는 제외).
        # L2 행만으로는 충돌을 확정할 수 없다.
        byline = (official_product_platform(url) != "novelpia"
                  or live.get("author_source") in {"official_card", "text_label"})
        if byline and credits and live.get("author") and any(r.get("authors") for r in selected):
            detail_authors = _author_credits(re.split(r"[,/;&·]", live["author"]))
            if detail_authors and not any(_same_writer(a, b) for a in credits for b in detail_authors):
                return "detail_listing_author_mismatch"
        background = _background_work_issue(fields, title, credits, decision)
        if background:
            return background
        detail_count = verified_episode_count(live)
        if detail_count is None:
            detail_count = verified_episode_count(reference)
        if self._weak_short_derivative(fields, decision, title, url, selected, detail_count):
            return "weak_l2_fts_short_derivative"
        writers = credits or _author_credits([live.get("author")])
        if writers and not credits:
            decision["verified_page_authors"] = sorted(writers.values())
        product_writers = writers or _author_credits(decision.get("l1_authors") if decision.get("l1_binding_grounded") else ())
        if self._new_work_author_conflict(fields, title, product_writers):
            return "author_new_work_surface_guard"
        # Wave 38A: 빈 껍데기 상품을 대신하는 상품은 글의 작가 단서로 골랐다.
        credited = any(surface_spans(ch, writers) for ch in channels) or bool(decision.get("zero_stub_alternative"))
        linked = any(url in official_urls_in_text(ch) for ch in channels)
        named = any(surface_spans(ch, {norm_compact(edition_text(title))}, particles_only=True) for ch in channels)
        platforms = {m.lastgroup for ch in channels for m in PLATFORM_MENTION_RE.finditer(ch)}
        platform = official_product_platform(url)
        if (platform == "novelpia" and "편결" in header + body and "novelpia" in platforms
                and platforms & {"munpia", "naver_series", "kakaopage"} and credits and self.official_catalog):
            if any(official_product_platform(r["url"]) in {"munpia", "naver_series", "kakaopage"}
                   and work_title_key(r["title"]) == key and credits.keys() == _author_credits(r.get("authors")).keys()
                   for r in self._exact_snapshot_products(title)):
                return "per_episode_subscription_mismatch"
        if surface_spans(header, credits) and self.official_catalog:
            new_work = re.search(r"신작\s*(?:안\s*쓰|언제|없|나오|어떰|뭐)|차기작", header)
            finished = live.get("serialization_status") == "완결" or re.search(
                r"(?:완결|[엔앤]딩)\s*(?:냈|냄|났|내|본|봤|했|된)|다\s*(?:읽었|봤)", body)
            if new_work and finished and not surface_spans(header, {key}):
                return "author_new_work_surface_guard"
            lookup = getattr(self.official_catalog, "authored_abbreviation_products", None)
            if lookup and re.search(r"재밌|어떰|어때|볼\s*만|[?？]", header) and re.search(r"보고|봤|읽|하차", body):
                hits = [r for r in lookup(fields) if credits.keys() & _author_credits(r.get("authors")).keys()]
                named_here = {work_title_key(r["title"]) for r in hits if surface_spans(header, {norm_compact(r["matched_surface"])})}
                if (named_here and key not in named_here and not surface_spans(header, {key, *(decision.get("product_aliases") or ())})
                        and any(work_title_key(r["title"]) == key and surface_spans(body, {norm_compact(r["matched_surface"])})
                                for r in hits)):
                    return "author_other_work_same_author"
        if decision.get("l1_binding_grounded") or not (decision.get("snapshot_match_types") or decision.get("t2_product_verified")):
            return ""
        prefix_lookup = getattr(self.official_catalog, "ambiguous_title_prefix", None)
        if prefix_lookup and not (credited or linked or named):
            # 판매처를 밝힌 것은 그 판매처에 경쟁작이 없을 때만 구분 근거가 된다.
            outlet = platform if platforms == {platform} else ""
            prefix = prefix_lookup(title, writers, fields, platform=outlet)
            if prefix and not self._web_decode_settles_prefix(decision, title, prefix):
                return "ambiguous_l2_shared_title_prefix"
        if not (credited or linked or named) and _weak_prefix_identity(fields, title, decision):
            return "weak_l2_prefix_identity"
        words = re.match(r"^\s*((?:\[[^\]]+\]\s*)+)(.+)", title)
        tag_identity = False
        if words:
            tags = [t for t in re.findall(r"\[([^]]+)\]", words[1]) if not EDITION_TAG_RE.fullmatch(t)
                    or norm_compact(t) in {"ts", "bl", "gl", "무협", "판타지", "현판", "로판", "성인", "19금"}]
            bare = words[2].strip()
            if tags:
                tags_present = all(any(surface_spans(ch, {norm_compact(tag)}) for ch in channels) for tag in tags)
                plain_lookup = getattr(self.official_catalog, "lookup_product_homonyms", None)
                original = (plain_lookup(bare) if plain_lookup else self._exact_snapshot_products(bare)) if self.official_catalog else []
                plain = any(not r["title"].lstrip().startswith("[")
                            and work_title_key(r["title"]) == work_title_key(bare) for r in original)
                # 글쓴이가 제목 질문에 부제 전체로 답했고 태그 없는 동명작이 없으면 원작 태그를 요구하지 않는다.
                # 단, 원작 태그가 생략된 우회 건은 UEV에서 공식 소개·원작 일치를 반드시 검증하도록 표시한다.
                answered = len(norm_compact(bare)) >= 5 and not plain and norm_compact(bare) in {
                    norm_compact(a) for a in (fields.get("author_title_answer") or "").splitlines()}
                if not (tags_present or answered) or (not credited and not linked and plain):
                    return "derivative_bracket_over_original"
                if answered and not tags_present:
                    decision["answered_bracket_subtitle_no_tag"] = True
                tokens = {PARTICLE_SUFFIX_RE.sub("", w) or w for w in re.findall(r"[가-힣a-z0-9]+", bare.lower())}
                distinct = {w for w in tokens if len(w) >= 2 and w not in GENERIC_2CHAR_WORDS | GENERIC_STOP_ABBREV}
                subtitle = any(surface_spans(ch, {norm_compact(bare)}) for ch in channels)
                joined = norm_compact(header)
                tag_identity = subtitle or len([w for w in distinct if w in joined]) >= 2
                if not (tag_identity or credited or linked or decision.get("fts_episode_context")):
                    lookup = getattr(self.official_catalog, "lookup_product_homonyms", self._exact_snapshot_products)
                    if any(lookup(w) for w in distinct if self.official_catalog and any(surface_spans(ch, {w}) for ch in channels)):
                        return "derivative_bracket_over_original"
        if not (selected or reference or live or linked or named or credited):
            return "official_product_unverified"
        if not (credited or linked or named) and _substituted_title(fields, title, decision):
            return "partial_title_word_mismatch"
        homonym = self._viable_homonym_conflict(fields, decision, credits)
        if (len(key) <= 3 or homonym) and "l1_authors" not in decision:
            if platforms and platform not in platforms:
                return "short_title_platform_mismatch"
            synopsis = reference.get("synopsis") or live.get("synopsis")
            if not credits or not (credited or linked or tag_identity or _synopsis_in_post(synopsis, key, channels)):
                fetched = (not homonym and credits and decision.get("t2_product_verified")
                           and self._headline_names_title_with_synopsis_term(
                               header, key, [synopsis, *(r.get("synopsis") for r in selected)]))
                if fetched:
                    decision["short_title_synopsis_corroborated"] = True
                elif not self._homonym_review_supported(fields, decision, title, url, selected, reference):
                    return "uncorroborated_homonym_product"
        return ""

    @staticmethod
    def _web_decode_settles_prefix(decision, title, prefix) -> bool:
        """웹 검색이 글의 단서를 선택한 제목으로만 해석했고, 같은 앞부분의 다른 제목으로는 해석하지 않았다."""
        decoded = [t for t in decision.get("t2_decoded_titles") or () if t]
        if not any(exact_title_integrity_match(title, t) for t in decoded):
            return False
        return not any(norm_compact(edition_text(t)).startswith(prefix) and not exact_title_integrity_match(title, t)
                       for t in decoded)

    @staticmethod
    def _headline_names_title_with_synopsis_term(header, key, synopses) -> bool:
        """글 제목에 정확한 작품명과 그 상품 소개글의 용어가 함께 있다."""
        if not surface_spans(header, {key}, particles_only=True):
            return False
        terms = set()
        for synopsis in synopses:
            for word in re.findall(r"[가-힣A-Za-z0-9]+", re.sub(r"<[^>]{1,80}>", " ", synopsis or "")):
                for form in (norm_compact(word), norm_compact(PARTICLE_SUFFIX_RE.sub("", word))):
                    if len(form) >= 3 and form not in key and key not in form:
                        terms.add(form)
        terms -= GENERIC_STOP_ABBREV | GENERIC_ENTITY_NAMES | GENERIC_2CHAR_WORDS
        return bool(surface_spans(header, terms))

    @staticmethod
    def _weak_short_derivative(fields, decision, title, url, products, detail_count=None):
        if (decision.get("l1_binding_grounded") or decision.get("t2_product_verified")
                or set(decision.get("snapshot_match_types") or ()) != {"official_snapshot_fts"}):
            return False
        for row in products:
            if canonical_official_url(row.get("url")) != url:
                continue
            count = row.get("chapter_count") if detail_count is None else detail_count
            if type(count) is not int or not 1 <= count <= 5:
                continue
            labels = " ".join([row.get("title") or "", row.get("category") or "", *(row.get("tags") or ())])
            if not re.search(r"패러디|팬\s*픽|팬\s*소설|[2이]차\s*창작", labels):
                continue
            authored = "\n".join(fields.get(k) or "" for k in ("title", "body", "ocr", "author_title_answer"))
            # 앞의 원작 배지를 떼면 IP 이름이 아니라 개별 이야기의 부제가 남는다.
            bare = re.sub(r"^(?:\s*\[[^]]+\])+\s*", "", title)
            anchors = {norm_compact(title), *_author_credits(row.get("authors"))}
            if norm_compact(bare) not in {norm_compact(tag) for tag in row.get("tags") or ()}:
                anchors.add(norm_compact(bare))
            if _single_title_request(authored) and url not in fields.get("additional_recommendation_urls", ()):
                comments = fields.get("comments") or ""
                if url == direct_comment_answer_url(fields) or surface_spans(comments, {norm_compact(title)}):
                    return False
            return not (url in official_urls_in_text(authored) or surface_spans(authored, anchors))
        return False

    def _older_listings(self, product):
        if self.work_entity_graph:
            try:
                urls = self.work_entity_graph.cross_platform_urls(product["url"])
            except (RuntimeError, sqlite3.Error):
                urls = ()
            for url in urls:
                if url != product["url"]:
                    yield from self.official_catalog.lookup_by_url(url)
        credits = _author_credits(product.get("authors"))
        if credits:
            lookup = getattr(self.official_catalog, "lookup_product_homonyms", self._exact_snapshot_products)
            for row in lookup(product["title"]):
                if (row["url"] != product["url"] and work_title_key(row["title"]) == work_title_key(product["title"])
                        and credits.keys() & _author_credits(row.get("authors")).keys()):
                    yield row

    def _out_of_reach(self, fields, product, cited=(0, 0)) -> bool:
        """경쟁작의 알려진 판본(상품 자체, 연결된 판본, 같은 작가의 같은 제목 상품)이 모두 글보다 한참 뒤에
        등록됐거나, 이 작품에 대해 언급된 회차보다 짧을 때만 그 경쟁작은 글이 가리킨 대상이 될 수 없다.
        날짜나 길이를 모르는 판본이 하나라도 있으면 경쟁작으로 남긴다."""
        post_day = fields.get("post_day") or fields.get("post_date")
        editions = {}
        for row in (product, *self._older_listings(product)):
            editions.setdefault(canonical_official_url(row.get("url")) or id(row), row)
        return all(predates_product(post_day, row, tuple) or any(cited) and _holds_instalments(row, *cited) is False
                   for row in editions.values())

    def _viable_homonym_conflict(self, fields, decision, credits) -> bool:
        """글을 쓴 때에 다른 작가의 같은 제목 상품을 가리켰을 가능성이 있는지 본다."""
        if not decision.get("homonym_conflict"):
            return False
        others = [entry for entry in decision.get("homonym_authors") or ()
                  if (theirs := _author_credits(entry.get("authors"))) and credits.keys().isdisjoint(theirs)]
        if not credits or not others or self.official_catalog is None:
            return True
        for entry in others:
            rows = [r for r in self.official_catalog.lookup_by_url(entry.get("official_url") or "")
                    if canonical_official_url(r.get("url")) == canonical_official_url(entry.get("official_url"))]
            if not rows or not all(self._out_of_reach(fields, row) for row in rows):
                return True
        decision["homonym_rivals_out_of_reach"] = sorted(str(e.get("official_url")) for e in others)
        return False

    def _weak_grounding_issue(self, fields, decision, title, url, products):
        """Wave 37A: 흔한 단어, 동사, 끝에 덧붙인 말 하나로만 상품에 연결된 단일 표기 결속.
        상품을 공개하려면 저마다 독립된 연결 근거가 필요하다."""
        header, body = fields.get("title") or "", fields.get("body") or ""
        channels = [fields.get(ch) or "" for ch in FIELDS]
        key = norm_compact(edition_text(title))
        linked = any(url in official_urls_in_text(ch) for ch in channels)
        credits = _author_credits(a for r in products for a in r.get("authors") or ()) or _author_credits(decision.get("authors"))
        writers = set(credits) - GENERIC_2CHAR_WORDS - GENERIC_ENTITY_NAMES - {key}
        credited = any(surface_spans(ch, writers) for ch in channels)
        if _predicate_only_abbreviation(fields, decision, title, url):
            return "weak_abbrev_predicate_no_anchor"
        if (set(decision.get("snapshot_match_types") or ()) == {"official_snapshot_fts"}
                and not decision.get("l1_binding_grounded") and not decision.get("t2_product_verified")
                and not (linked or credited)):
            plain = re.sub(r"^(?:\s*\[[^\]]+\]\s*)+", "", edition_text(title))
            words = re.findall(r"[가-힣a-z0-9]+", plain.casefold())
            df = getattr(self.official_catalog, "title_token_df", None)
            if len(words) == 1 and df and df(words[0]) >= SINGLE_WORD_COMMON_TITLE_MIN_DF:
                # 제목·본문·댓글에서 같은 근거를 센다. 단어를 작품명으로 인용했거나,
                # 더 긴 단어의 일부가 아닌 그 단어 자체를 연재물로 언급한 경우다.
                word = r"(?<![가-힣A-Za-z0-9])" + re.escape(words[0])
                designated = re.search(
                    r"""[〈《「『<'"‘“]\s*""" + re.escape(words[0]) + r"""\s*[〉》」』>'"’”]|"""
                    + word + r"\s*(?:은|는|이|가|도|에서|에선|의|을|를|이거|이건)?\s*(?:\d+\s*화|작가|연재|완결|정주행|하차|읽)|"
                    + word + r"\s*(?:이)?라는\s*(?:웹\s*소설|소설|작품|글)|"
                    + word + r"\s*(?:은|는|도|을|를)?\s*추천(?:함|해|해요|한다|합니다|드림|좀|요)?[ \t.!?~ㅋㅎ]*$",
                    "\n".join((header, body, fields.get("comments") or "")), re.I | re.M)
                if not (surface_spans(header, {key}) or designated):
                    return "weak_l2_single_word_no_anchor"
        # 이 작품과 무관한 감상 끝에 '차라리 X나 다시 봐야지'라고 하면 X는 예시로 든 것이다.
        # 한 작품을 리뷰하고 다시 읽겠다고 끝맺은 글은 검증기에 맡긴다.
        names = {norm_compact(n) for n in (title, decision.get("title"), *(decision.get("product_aliases") or ()),
                                           *(decision.get("aliases") or ()), *(decision.get("l1_observed_alias_forms") or ()))
                 if n} | {key}
        names -= GENERIC_2CHAR_WORDS | GENERIC_ENTITY_NAMES | {""}
        people = {norm_compact(c) for c in decision.get("product_characters") or ()} | writers
        people -= names | GENERIC_2CHAR_WORDS | GENERIC_ENTITY_NAMES
        lines = [line for line in (_DC_APP_FOOTER_RE.sub("", raw).strip() for raw in body.splitlines()) if norm_compact(line)]
        def cites(text, surfaces):
            # '(이)나' 같은 어미는 이름에 붙으므로 공백을 없앤 텍스트로 비교한다.
            compact = norm_compact(text)
            return any(surface in compact for surface in surfaces if len(surface) >= 2)

        def offered_as_example(line):
            compact = norm_compact(line)
            return any(_REREAD_AS_EXAMPLE_RE.match(compact, at + len(surface))
                       for surface in names if len(surface) >= 2
                       for at in (m.start() for m in re.finditer(re.escape(surface), compact)))

        if (len(lines) >= 2 and not linked and offered_as_example(lines[-1])
                and not cites(header, names | people)
                and not any(cites(line, names | people) for line in lines[:-1])
                and not any(cites(fields.get(ch) or "", names | people) for ch in ("comments", "ocr"))
                and not _SINGLE_WORK_REVIEW_RE.search("\n".join((header, *lines[:-1], fields.get("comments") or "")))
                and not re.search(r"\d+\s*(?:화|권)|이번\s*화|최신\s*화", lines[-1])):
            return "trailing_reread_example_only"
        return ""

    def _unanchored_minor_product(self, fields, decision, title, url, products) -> str:
        """Wave 38A: 글과 이어 주는 것이 상품 이름뿐인 상품. 공식 스냅샷에만 있는 3회 이하 연재이거나
        어느 로컬 카탈로그에도 없는 상품이다. 일치한 것이 이름뿐이므로, 검증기로 가려면 상품 자체의 연결
        근거가 하나 있어야 한다. 앞선 동일성 규칙을 모두 적용한 뒤 마지막에 읽는다."""
        credits = _author_credits(a for r in products for a in r.get("authors") or ()) or _author_credits(decision.get("authors"))
        receipt = decision.get("u1_verified_receipt") or {}
        writers = {**credits, **_author_credits(re.split(r"[,/;&·]", str(receipt.get("author") or "")))}
        channels = [fields.get(ch) or "" for ch in FIELDS]
        key = norm_compact(edition_text(title))
        names = set(writers) - GENERIC_2CHAR_WORDS - GENERIC_ENTITY_NAMES - {key}
        if _linked_in_post(fields, url) or any(surface_spans(ch, names) for ch in channels):
            return ""
        selected = [r for r in products if canonical_official_url(r.get("url")) == url]
        entry = self.meta_cache.get_or_fetch(url) or {}
        meta = entry.get("metadata") or {}
        if entry.get("status") != "verified" or canonical_official_url(meta.get("official_url")) != url:
            meta = {}
        people = {norm_compact(c) for c in decision.get("product_characters") or ()}
        people -= GENERIC_2CHAR_WORDS | GENERIC_ENTITY_NAMES | {key, ""}
        if any(surface_spans(ch, people) for ch in channels):
            return ""
        terms = _synopsis_word_keys([meta.get("synopsis"), *(r.get("synopsis") for r in selected)])
        shared = {term for term in terms & _synopsis_word_keys(channels)
                  if len(term) >= 2 and term not in key and key not in term}
        if len(shared) >= 2 and any(len(term) >= 3 for term in shared):
            return ""
        if decision.get("official_product_unverified") and not selected:
            if not decision.get("product_corroborated"):
                return ""  # 입증하는 페이지가 전혀 없으면 미검증 상품 보류가 이 행을 맡는다
            listed = False
            if self.work_entity_graph:
                try:
                    listed = self.work_entity_graph.resolve_by_url(url) is not None
                except (RuntimeError, sqlite3.Error):
                    listed = False
            aliases = {norm_compact(a) for k in ("product_aliases", "aliases", "l1_observed_alias_forms")
                       for a in decision.get(k) or ()}
            aliases -= GENERIC_2CHAR_WORDS | GENERIC_ENTITY_NAMES | GENERIC_STOP_ABBREV | {""}
            if not (listed or any(surface_spans(ch, aliases | {key}) for ch in channels)
                    or _title_core_in_post(title, channels)):
                return "weak_uncatalogued_no_anchor"
            return ""
        if decision.get("l1_binding_grounded") or not selected:
            return ""
        count = verified_episode_count(meta)
        if count is None:
            counts = [r["chapter_count"] for r in selected if type(r.get("chapter_count")) is int]
            count = max(counts) if counts else None
        if count is None or not 1 <= count <= ULTRA_SHORT_MAX_EPISODES:
            return ""
        text = "\n".join(channels)
        cited = {n.replace(",", "").lstrip("0") or "0" for n in _EPISODE_NUMBER_RE.findall(text)}
        fits = not _OUTGROWN_SERIAL_RE.search(text) and cited.issubset({str(i) for i in range(count + 1)})
        short_work = re.search(r"단편|엽편", text)
        if "에필로그" in text:
            # 회차 수가 명시된 짧은 작품은 마지막 회차 안에서 에필로그로 끝날 수 있다.
            separate = any(_SEPARATE_INSTALLMENT_RE.search(clause) for clause in re.split(r"[\n.!?;。]", text)
                           if "에필로그" in clause)
            fits = fits and bool(short_work and str(count) in cited and not separate)
        if re.search(r"완결|완독", text) and not (cited or short_work):
            return "weak_l2_ultra_short_no_anchor"
        if fits and (cited or _SHORT_WORK_CUE_RE.search(text)):
            return ""
        return "weak_l2_ultra_short_no_anchor"

    def _authored_direct_listing(self, fields, title, url, decision):
        """Wave 38A: 글쓴이가 붙인 유일한 공식 상품 주소. 선택한 작품의 상품일 때만 쓴다.

        `(listing_url, row, page, note)`를 반환한다. `listing_url`은 제목과 본문에 공식 주소가 정확히 하나
        있고, 그것이 선택한 주소이거나 로컬 스냅샷이 같은 작품의 상품으로 아는 주소일 때만 채운다. 같은
        작품이란 그래프의 같은 엔터티이거나, 제목 키가 같고 공통 저자 표기가 있는 경우다. 이번 실행에서
        가져온 페이지가 스냅샷 행과 모순되면 안 된다. 페이지를 가져올 수 없으면 스냅샷 행을 근거로 쓴다.
        댓글의 링크는 세지 않는다."""
        urls = _authored_official_urls(fields)
        if len(urls) != 1 or self.official_catalog is None:
            return "", None, None, ""
        direct = next(iter(urls))
        if direct == url:
            return url, None, None, ""
        rows = [r for r in self.official_catalog.lookup_by_url(direct)
                if canonical_official_url(r.get("url")) == direct and r.get("source_partition") == "official_platform_snapshot"]
        if len(rows) != 1:
            return "", None, None, "direct_url_not_preserved:snapshot_listing"
        row = rows[0]
        own = _author_credits(a for r in self.official_catalog.lookup_by_url(url)
                              if canonical_official_url(r.get("url")) == url for a in r.get("authors") or ())
        own = own or _author_credits(decision.get("l1_authors") or decision.get("authors"))
        theirs = _author_credits(row.get("authors"))
        if own and theirs and own.keys().isdisjoint(theirs):
            return "", None, None, "direct_url_not_preserved:author"
        same_entity = False
        if self.work_entity_graph:
            try:
                mine, linked = self.work_entity_graph.resolve_by_url(url), self.work_entity_graph.resolve_by_url(direct)
                same_entity = bool(mine and linked and mine.canonical_work_id == linked.canonical_work_id)
            except (RuntimeError, sqlite3.Error):
                same_entity = False
        same_title = work_title_key(row["title"]) == work_title_key(title) and bool(own.keys() & theirs.keys())
        if not (same_entity or same_title):
            return "", None, None, "direct_url_not_preserved:other_work"
        page = self.meta_cache.get_or_fetch(direct, self.mcp, current_run=True) or {}
        status = page.get("status")
        if status == "verified":
            issue = _snapshot_page_issue(row, direct, page, expected_authors=row.get("authors"))
            if issue:
                return "", None, None, f"direct_url_not_preserved:{issue}"
        elif status and status != "fetch_error":
            return "", None, None, f"direct_url_not_preserved:page_{status}"
        return direct, row, page if status == "verified" else None, f"direct_url_preserved:{url}->{direct}"

    def _zero_stub_alternative(self, fields, title, url, decision):
        """Wave 38A: 선택한 상품이 빈 껍데기일 때, 글의 작가 단서가 가리키는 같은 제목의 회차 있는 상품을
        찾는다. `(row, clue)` 또는 `(None, "")`를 반환한다.

        후보는 빈 상품과 제목 키가 같고 회차가 하나 이상이며 글보다 늦게 등록되지 않은 스냅샷 상품이다.
        작가별로 묶었을 때 글에서 정확히 한 묶음만 언급돼야 한다. 필명 전체이거나, 사람을 부르듯 쓴 줄인
        필명이어야 한다. 판매처 단어, 같은 제목, 장르로는 작가를 가릴 수 없으므로 그런 글은 계속 보류한다."""
        if self.official_catalog is None or not getattr(self.official_catalog, "lookup_exact_title", None):
            return None, ""
        key = work_title_key(title)
        post_day = fields.get("post_day") or fields.get("post_date")
        stub = _author_credits(a for r in self.official_catalog.lookup_by_url(url)
                               if canonical_official_url(r.get("url")) == url for a in r.get("authors") or ())
        groups = {}
        for row in self._exact_snapshot_products(title):
            other = canonical_official_url(row.get("url"))
            credits = _author_credits(row.get("authors"))
            if (not other or other == url or work_title_key(row["title"]) != key or not credits
                    or row.get("source_partition") != "official_platform_snapshot"
                    or type(row.get("chapter_count")) is not int or row["chapter_count"] <= 0
                    or credits.keys() & stub.keys() or _listed_after_post(post_day, row)):
                continue
            groups.setdefault(frozenset(credits), {})[other] = row
        named = [(writers, _writer_named(fields, writers, title)) for writers in groups]
        named = [(writers, clue) for writers, clue in named if clue]
        if len(named) != 1:
            return None, ""
        writers, clue = named[0]
        listings = groups[writers]
        store = official_product_platform(url)
        here = [row for other, row in listings.items() if official_product_platform(other) == store]
        pool = here or list(listings.values())
        if len(pool) != 1:
            return None, ""
        return pool[0], clue

    def _id_order_day(self, rows):
        """이웃 상품의 등록일을 감사 기록용으로 요약한다."""
        lookup = getattr(self.official_catalog, "registration_order", None)
        days = []
        for row in rows if lookup else ():
            number = str(row.get("product_id") or "")
            if not (row.get("platform") and number.isascii() and number.isdigit()):
                continue
            try:
                ids, registered = lookup(row["platform"])
            except (RuntimeError, sqlite3.Error):
                continue
            day = id_order_existence_day(ids, registered, int(number)) if ids else None
            if day:
                days.append(day)
        return min(days) if days else None

    def _existence_evidence(self, url, rows, page=None, *, title="", written=None, probe_late=False,
                            require_episode=False) -> Dict[str, Any]:
        """선택한 상품의 늦은 등록일은 날짜가 있는 첫 회차만 대신할 수 있다."""
        evidence: Dict[str, Any] = {}
        registered = [day for row in rows if (day := product_publication_day(row))]
        if registered:
            evidence["registered"] = min(registered)
        late = bool(written and registered and min(registered) > written)
        meta = (page or {}).get("metadata") or {}
        dates = []
        title = title or next((r["title"] for r in rows if r.get("title")), "")
        if ((page or {}).get("status") == "verified" and canonical_official_url(meta.get("official_url")) == url
                and title and snapshot_matches_live_title(title, meta.get("verified_display_title"), url)):
            dates.extend(verified_publication_dates(meta))
        receipt = self._first_publication_receipt(url, title, fetch=probe_late and late)
        dates.extend(verified_publication_dates(receipt))
        days = [publication_day(day) for day, source in dates
                if not is_series_modification_source(source)
                and (not (late or require_episode) or episode_publication_source(source))]
        if days:
            evidence["page"] = min(days)
        return evidence

    def _first_existence(self, url, rows, page=None, *, written=None, require_episode=False):
        """상품이 존재했다는 가장 이른 근거의 (날짜, 출처). 없으면 (None, "")."""
        evidence = self._existence_evidence(url, rows, page, written=written, require_episode=require_episode)
        if not evidence:
            return None, ""
        source = min(evidence, key=evidence.get)
        return evidence[source], source

    @classmethod
    def _listing_request(cls, fields, title, decision) -> _ListingRequest:
        """대안 순위, 교체 검사, 최종 게이트가 함께 쓰는 단일 해석."""
        head, body, replies = (str(fields.get(k) or "") for k in ("title", "body", "comments"))
        authored = head + "\n" + body
        names = _compact_names([title, edition_text(title), decision.get("matched_surface"),
                                *(decision.get("product_aliases") or ()), *(decision.get("aliases") or ()),
                                *(decision.get("l1_observed_alias_forms") or ())])
        # 제목 안의 플랫폼 단어는 판매처 단서가 아니다. 진단을 위해 위치는 보존한다.
        masked = authored
        for name in sorted(names, key=len, reverse=True):
            masked = _spaced(name).sub(lambda m: " " * len(m[0]), masked)
        mentions = list(PLATFORM_MENTION_RE.finditer(masked))
        stores = {m.lastgroup for m in mentions}
        competing = _OTHER_STORE_TOPIC.search(authored) or any(
            m.get("channel") in {"title", "body"} and m.get("title")
            and work_title_key(m["title"]) != work_title_key(title)
            for m in decision.get("other_grounded_work_mentions") or ())
        store = cls._used_store(fields, title, decision)
        source = "current_use" if store else ""
        spans = []
        pending = _stores_awaiting_launch(fields, names) if mentions or PLATFORM_MENTION_RE.search(replies) else set()
        if not store and not competing and len(stores) == 1:
            single = next(iter(stores))
            # 판매처 지정은 실제 거래, 전해진 성적, 상품과 판매처를 함께 언급한 제목으로 제한한다.
            # 막연히 입점을 바라는 말은 세지 않는다.
            for m in mentions:
                start = max(masked.rfind(c, 0, m.start()) for c in "\n.!?。！？,，;") + 1
                clause = re.split(r"[\n.!?。！？,，;]", masked[start:], 1)[0]
                if single in pending or _DISTRIBUTION_UNREALIZED.search(clause):
                    continue
                exact = norm_compact(edition_text(title))
                if (m.start() < len(head) and exact and exact in norm_compact(head)
                        and re.search(r"재밌|어떰|볼\s*만|추천|재미|연재분\s*감상", clause)):
                    store, source = single, "named_product"
                elif m.start() < len(head) and re.search(
                        r"잘됐(?:네|음|구나|다\s*$)|선독점|재연재|재입점|런칭했|입점했(?:다|음|네)", clause):
                    store, source = single, "distribution"
                elif re.search(r"(?:구매|결제|소장|대여)(?:했|함|중)|쿠키\s*(?:쓰|쓸|썼)", clause):
                    store, source = single, "purchase"
                if store:
                    break
        # 그래프는 원인을 나타내는 어미가 붙은 판매처나 하위 판매처 이름도 인식한다.
        # 이용으로 인정하는 기준을 낮추거나 위치를 바꾸지 않고 같은 단서를 찾는다.
        if store and not any(m.lastgroup == store for m in mentions):
            surface = re.sub(r"이어서|라서|여서|니까|북스|전자책|이북", lambda m: " " * len(m[0]), masked)
            mentions = list(PLATFORM_MENTION_RE.finditer(surface))
        for m in mentions:
            if m.lastgroup == store:
                offset = 0 if m.start() < len(head) else len(head) + 1
                spans.append((source, "title" if not offset else "body", m.start()-offset, m.end()-offset))

        wait_counts = {}
        reply_stores = set()
        # Wave 45 (검토 A2): 댓글은 글쓴이 자신의 계정으로 썼을 때만 이용 중인 판매처를 나타낸다.
        # 닉네임만 같거나 익명, 타인, 미상인 화자(화자 기록이 없는 필드)는 해당하지 않는다.
        own_lines = fields.get("author_verified_comment_lines")
        own_lines = frozenset(own_lines) if isinstance(own_lines, (tuple, list, set, frozenset)) else frozenset()
        for line in re.finditer(r"[^\n]+", replies):
            if not PLATFORM_MENTION_RE.search(line[0]):
                continue
            for awaited in pending & _stores_awaiting_launch({"comments": line[0]}, names):
                wait_counts[awaited] = wait_counts.get(awaited, 0) + 1
                spans.append(("awaited", "comments", *line.span()))
            if (" ".join(line[0].split()) in own_lines
                    and not stores and not competing and any(n in norm_compact(line[0]) for n in names)
                    and not _DISTRIBUTION_UNREALIZED.search(line[0]) and not _OTHER_STORE_TOPIC.search(line[0])
                    and re.search(r"에(?:만|도)?\s*있음|(?:구매|결제|소장|대여)(?:했|함|중)|에서\s*(?:읽는|보는)\s*중", line[0])):
                reply_stores.update(m.lastgroup for m in PLATFORM_MENTION_RE.finditer(line[0]))
                spans.append(("reply_use", "comments", *line.span()))
        if not store and len(reply_stores) == 1 and not pending.intersection(reply_stores):
            store, source = next(iter(reply_stores)), "reply_use"
        repeated = frozenset(s for s, n in wait_counts.items() if n >= 2)

        formats = set()
        if not competing:
            for channel, text in (("title", head), ("body", body), ("comments", replies)):
                for line in re.finditer(r"[^\n]+", text):
                    if channel == "comments" and not any(n in norm_compact(line[0]) for n in names):
                        continue
                    if re.search(r"비교|차이|둘\s*중|말고|안\s*(?:볼|사|읽|보|봤)|(?:읽|보)지\s*않|못\s*읽|"
                                 r"아닌|아니라|다른\s*작품|나오면|나왔으면", line[0]):
                        continue
                    asked = _READ_EDITION.search(line[0])
                    if not asked and channel == "title":
                        asked = _READ_EDITION.match(body.lstrip())
                    reading = re.search(r"(?:읽|보)(?:는\s*중|고\s*있)|샀(?:다|음|어)", line[0])
                    if not asked and not reading:
                        continue
                    if cover_match := re.search(r"표지\s*(?:판본|버전)", line[0]):
                        formats.add("cover")
                        spans.append(("cover", channel, line.start()+cover_match.start(), line.start()+cover_match.end()))
                    for kind, pattern in _EDITION_REQUESTS.items():
                        match = pattern.search(line[0])
                        if not match:
                            continue
                        # 외전을 읽는 것도 같은 연재의 일부일 수 있다. 따로 표시된 판본이나
                        # 외전을 명시한 질문에는 독립된 근거가 필요하다.
                        marked = kind != "side_story" or re.search(r"[\[【(]\s*외전\s*[\]】)]", line[0])
                        if asked or (reading and marked):
                            formats.add(kind)
                            spans.append((kind, channel, line.start()+match.start(), line.start()+match.end()))
        cover = bool(fields.get("image_count") and re.search(r"표지.{0,10}(?:보|판본|버전)", head))
        if cover:
            spans.append(("cover", "title", head.index("표지"), head.index("표지")+2))
        media = re.search(r"원작|각색|드라마|웹툰", replies)
        if media:
            spans.append(("media", "comments", *media.span()))
        return _ListingRequest(store, source, tuple(sorted(formats)), frozenset(pending), repeated,
                               cover, bool(media), tuple(spans))

    @classmethod
    def _current_target_store(cls, fields, title, decision):
        return cls._listing_request(fields, title, decision).store

    _designated_store = _current_target_store

    def _product_binding(self, fields, title, url, decision, page=None) -> _ProductBinding:
        """U6 형제 상품을 최대 하나 제안한다. 제안은 페이지 receipt도 승인도 아니다."""
        request = self._listing_request(fields, title, decision)
        here = official_product_platform(url)
        written = publication_day(fields.get("post_day") or fields.get("post_date"))
        graph = getattr(self, "work_entity_graph", None)
        record, siblings = None, ()
        if graph is not None:
            try:
                record = graph.resolve_by_url(url)
                if record:
                    siblings = graph.get_listings(record.canonical_work_id)
            except Exception:
                record = None  # 그래프 데이터가 없으면 교체를 승인할 수 없다.
        own = next((r for r in siblings if r.canonical_url == url), None)
        links = _authored_official_urls(fields)
        answer = direct_comment_answer_url(fields)
        link_spans = []
        for channel in ("title", "body", "comments"):
            for m in re.finditer(r"https?://[^\s<>]+", fields.get(channel) or "", re.I):
                if channel == "comments":
                    found = official_urls_in_text(m[0]).intersection({answer}) if not links else set()
                else:
                    found = _authored_official_urls({"body": m[0]}).intersection(links)
                if found:
                    links.update(found)
                    link_spans.append(("direct_link", channel, *m.span()))
        explicit = next(iter(links)) if len(links) == 1 else ""
        # 그래프를 켜지 않았으면 제목이 같은 링크라도 다른 작품 엔터티로 넘어갈 근거가 되지 않는다.
        same_title = (graph is not None and explicit and explicit != url and self.official_catalog
                      and any(work_title_key(r.get("title") or "") == work_title_key(title)
                              for r in self.official_catalog.lookup_by_url(explicit)))
        if explicit and (explicit == url or same_title or any(r.canonical_url == explicit for r in siblings)):
            request = _ListingRequest(official_product_platform(explicit), "direct_link", request.formats,
                                      request.pending, request.repeated, request.cover, request.adaptation,
                                      request.spans + tuple(link_spans))
        else:
            explicit = ""

        rows = [r for r in (self.official_catalog.lookup_by_url(url) if self.official_catalog else ())
                if canonical_official_url(r.get("url")) == url]
        meta = (page or {}).get("metadata") or {}
        if (page or {}).get("status") != "verified" or canonical_official_url(meta.get("official_url")) != url:
            meta = {}
        selected_authors = _author_credits(a for r in rows for a in r.get("authors") or ())
        authors = _author_credits(own.authors) if own else selected_authors
        live = _author_credits(re.split(r"[,/;&·]", str(meta.get("author") or "")))
        registered = [d for r in rows if (d := product_publication_day(r))]
        reason = ""
        if (request.adaptation and authors and live and not registered and
                not any(a in b or b in a for a in authors for b in live)):
            reason = "media_credit_conflict"
        elif "cover" in request.formats or (request.cover and len({r.edition_format for r in siblings}) > 1):
            reason = "cover_unproven"
        elif len(request.formats) > 1:
            reason = "edition_content_unproven"
        elif request.store and request.store != here:
            reason = "requested_store"
        elif explicit and explicit != url:
            reason = "requested_product"
        elif here in request.repeated and request.store != here:
            evidence = self._existence_evidence(url, rows, page, title=title, written=written, require_episode=True)
            if not written or not any(day <= written for day in evidence.values()):
                reason = "awaited_store"
        current_format = (own.edition_format if own else
                          edition_and_title(next((r["title"] for r in rows if r.get("title")), title))[0])
        if not reason and request.formats and current_format not in request.formats:
            reason = "edition_content_unproven"
        if not reason or reason in {"cover_unproven", "media_credit_conflict"}:
            return _ProductBinding(request, reason, linked_url=explicit)
        if not (record and authors and written and self.official_catalog) or len(request.formats) > 1:
            return _ProductBinding(request, reason, linked_url=explicit)

        # 그래프 reader는 형제 목록 없이 URL-작품 조회만 제공할 수 있다. 유일한 현재 이용 상품은
        # 판매처 전수 조회와 U6 역방향 일치로 확인한다.
        if not siblings and request.source == "current_use" and not request.formats:
            lookup = getattr(self.official_catalog, "lookup_platform_title", None)
            matches = lookup(title, request.store) if lookup else []
            if len(matches) == 1:
                row = matches[0]
                target = canonical_official_url(row.get("url"))
                day = product_publication_day(row)
                try:
                    other = graph.resolve_by_url(target)
                except (RuntimeError, sqlite3.Error, OSError, AttributeError):
                    other = None
                shared = authors.keys() & _author_credits(row.get("authors")).keys()
                if (other and other.canonical_work_id == record.canonical_work_id
                        and target != url and official_product_platform(target) == request.store
                        and row.get("source_partition") == "official_platform_snapshot" and shared
                        and edition_and_title(row["title"])[:2] == edition_and_title(title)[:2]
                        and (row.get("chapter_count") or 0) > 0 and day and day <= written):
                    return _ProductBinding(request, reason, row, "registered:" + day.isoformat(),
                                           shared_authors=tuple(sorted(shared)))
        if not own or own.canonical_work_id != record.canonical_work_id:
            return _ProductBinding(request, reason, linked_url=explicit)
        if selected_authors:
            authors = {key: value for key, value in authors.items() if key in selected_authors}

        # 무관한 판매처의 재고로 형식을 추정하거나 조회수·행 순서로 동점을 가르지 않는다.
        # 날짜 없는 경쟁 형식은 유일성을 깨지만, 그것만으로 이른 상품임을 증명하지는 못한다.
        options = {}
        for other in siblings:
            target = canonical_official_url(other.canonical_url)
            if (not target or target == url or other.canonical_work_id != record.canonical_work_id
                    or other.platform != official_product_platform(target)
                    or (request.store and other.platform != request.store)
                    or (explicit and target != explicit) or (not explicit and other.platform in request.pending)
                    or (request.formats and other.edition_format not in request.formats)
                    or not authors.keys() & _author_credits(other.authors).keys()):
                continue
            options[target] = other
        candidates = []
        for target, other in options.items():
            matches = [r for r in self.official_catalog.lookup_by_url(target)
                       if canonical_official_url(r.get("url")) == target
                       and r.get("source_partition") == "official_platform_snapshot"]
            if len(matches) != 1:
                continue
            row = matches[0]
            shared = authors.keys() & _author_credits(other.authors).keys() & _author_credits(row.get("authors")).keys()
            if (not shared or (row.get("chapter_count") or 0) <= 0
                    or work_title_key(other.raw_title) != work_title_key(row.get("title") or "")
                    or edition_and_title(row["title"])[0] != other.edition_format):
                continue
            try:
                linked = graph.resolve_by_url(target)
            except Exception:
                return _ProductBinding(request, reason, linked_url=explicit)
            if not linked or linked.canonical_work_id != record.canonical_work_id:
                return _ProductBinding(request, reason, linked_url=explicit)
            day, proof = self._first_existence(target, matches, written=written, require_episode=True)
            if day and day > written:
                continue
            if not day and explicit == target and any(s[1] != "comments" for s in link_spans):
                # 글쓴이가 붙인 원래 상품 링크는 글을 쓴 때에 그 주소가 있었다는 증거다.
                # 공식 등록일은 아니다. 새 U1 페이지에 더 늦은 날짜가 있으면 여전히 거부한다.
                day, proof = written, "post_link"
            candidates.append((row, proof + ":" + day.isoformat() if day else "", other.edition_format, shared))
        if len(candidates) == 1:
            row, proof, kind, shared = candidates[0]
            if proof and (request.formats or explicit or kind == current_format):
                return _ProductBinding(request, reason, row, proof, explicit, tuple(sorted(shared)))
        return _ProductBinding(request, reason, linked_url=explicit)

    @staticmethod
    def _discard_product_evidence(decision):
        for key in ("first_existence", "u1_verified_receipt", "official_metadata", "product_corroborated",
                    "official_product_unverified", "official_product_authors", "t2_product_verified",
                    "verified_page_authors", "uev_confirmed", "uev_approved_url", "u2_confirmed"):
            decision.pop(key, None)

    @staticmethod
    def _binding_hold(reason):
        return {"requested_store": "explicit_store_mismatch_hold",
                "awaited_store": "explicit_store_not_yet_launched",
                "media_credit_conflict": "detail_listing_author_mismatch"}.get(reason, reason)

    @staticmethod
    def _rebound_page_issue(fields, target, row, shared_authors, page):
        issue = _snapshot_page_issue(row, target, page, expected_authors=shared_authors)
        if issue:
            return issue
        meta = page.get("metadata") or {}
        if not _author_credits(re.split(r"[,/;&·]", str(meta.get("author") or ""))):
            return "author_unverified"
        dates = verified_publication_dates(meta)
        written = publication_day(fields.get("post_day") or fields.get("post_date"))
        if dates and written and min(publication_day(d) for d, _ in dates) > written:
            return "post_predates_product"
        return ""

    @staticmethod
    def _receipt_matches_page(target, receipt, page):
        meta = (page or {}).get("metadata") or {}
        return bool(isinstance(receipt, dict) and (page or {}).get("status") == "verified"
                    and receipt.get("official_url") == target == canonical_official_url(meta.get("official_url"))
                    and receipt.get("verified_display_title") and receipt.get("author")
                    and all(receipt.get(k) == meta.get(k) for k in ("verified_display_title", "author"))
                    and set(verified_publication_dates(receipt)) == set(verified_publication_dates(meta)))

    def _current_listing_page(self, target):
        """이번 실행에서 읽기에 실패했다고 해서 예전 상품의 페이지를 다시 쓰지 않는다."""
        try:
            return self.meta_cache.get_or_fetch(target, self.mcp, current_run=True) or {}
        except Exception as exc:
            return {"status": "fetch_error", "error": type(exc).__name__}

    def _later_listing_issue(self, fields, origin, title, target, reason, request, page, decision):
        """resolver의 순위나 선호 URL과 무관하게 실제 목적지를 검증한다."""
        written = publication_day(fields.get("post_day") or fields.get("post_date"))
        if not origin or not target or not self.official_catalog:
            return "unverified_product"

        def product(url):
            rows = [r for r in self.official_catalog.lookup_by_url(url)
                    if canonical_official_url(r.get("url")) == url]
            return rows[0] if len(rows) == 1 else None

        source, row = product(origin), product(target)
        if (not source and reason == "l1_replacement" and not self.work_entity_graph
                and decision.get("l1_binding_grounded") and decision.get("l1_authors")):
            # L1 복구 경로는 원본 스냅샷이 없을 때만 쓴다. 결속된 L1 상품의
            # 저자 표기만 쓸 수 있고, 병합된 묶음의 표기는 쓰지 않는다.
            source = {"title": title, "authors": decision["l1_authors"]}
        if not source or not row or row.get("source_partition") != "official_platform_snapshot":
            return "unverified_product"
        source_kind, source_key, _ = edition_and_title(source["title"])
        kind, key, _ = edition_and_title(row["title"])
        if not key or key != source_key or key != edition_and_title(title)[1]:
            return "work_mismatch"
        source_authors = set(_author_credits(source.get("authors")))
        shared = source_authors & _author_credits(row.get("authors")).keys()
        store = official_product_platform(target)
        direct = _authored_official_urls(fields) == {target}
        if request.store and request.store != store:
            return "store_mismatch"
        formats = set(request.formats)
        if not formats and reason == "explicit_edition":
            authored = "\n".join(fields.get(k) or "" for k in ("title", "body"))
            formats = {label for label, pattern in _EDITION_REQUESTS.items() if pattern.search(authored)}
        if reason in {"serial_edition", "default_serial"}:
            if kind != "serial" or source_kind == "serial":
                return "format_mismatch"
        elif (formats and formats != {kind}) or (not formats and not direct and kind != source_kind):
            return "format_mismatch"

        # 글이 판매처를 밝히면 후보를 좁힌다. 판본 선호만으로는 좁히지 않는다.
        scope = request.store
        if reason in {"platform_offer", "realized_platform", "current_platform_use", "serial_edition"}:
            scope = store
        graph = self.work_entity_graph
        if graph:
            left, right = graph.resolve_by_url(origin), graph.resolve_by_url(target)
            if not left or not right or left.canonical_work_id != right.canonical_work_id:
                return "work_mismatch"
            family = graph.get_listings(left.canonical_work_id)
            current = next((r for r in family if r.canonical_url == origin), None)
            dest = next((r for r in family if r.canonical_url == target), None)
            if (not current or not dest or current.canonical_work_id != left.canonical_work_id
                    or dest.canonical_work_id != left.canonical_work_id or current.platform != official_product_platform(origin)
                    or current.edition_format != source_kind or dest.edition_format != kind
                    or dest.platform != store or edition_and_title(dest.raw_title)[:2] != (kind, key)
                    or edition_and_title(current.raw_title)[:2] != (source_kind, key)):
                return "format_mismatch"
            source_authors.intersection_update(_author_credits(current.authors))
            shared &= source_authors & _author_credits(dest.authors).keys()
            urls = {r.canonical_url for r in family if r.edition_format == kind and
                    (not scope or r.platform == scope) and source_authors & _author_credits(r.authors).keys()}
        else:
            lookup = getattr(self.official_catalog, "lookup_product_homonyms", self._exact_snapshot_products)
            urls = {canonical_official_url(r.get("url")) for r in lookup(row["title"])
                    if edition_and_title(r["title"])[:2] == (kind, key)
                    and (not scope or official_product_platform(r["url"]) == scope)
                    and source_authors & _author_credits(r.get("authors")).keys()}
        if not shared:
            return "author_mismatch"
        if (issue := self._rebound_page_issue(fields, target, row, shared, page or {})):
            return issue
        if not written or (row.get("chapter_count") or 0) <= 0:
            return "existence_unverified"
        if direct:
            urls.intersection_update({target})
        candidates = set()
        for url in urls - {origin}:
            other = row if url == target else product(url)
            if not other:
                return "ambiguous"
            day = product_publication_day(other)
            if url == target:
                if not day and not direct and not verified_publication_dates(page["metadata"]):
                    return "existence_unverified"
            if (not day or day <= written) and other.get("chapter_count") != 0:
                candidates.add(url)
        return "" if candidates == {target} else "ambiguous"

    def _bind_selected_product(self, pid, fields, decision, notes, diagnostics):
        """형제 상품은 이 첫 검사에서만 고를 수 있다. 이후 충돌이 연쇄 전환을 일으키면 안 된다."""
        url = canonical_official_url(decision.get("url"))
        title = clean_platform_title(decision["title"], url)
        origin = canonical_official_url(decision.get("offer_source_url") or url)
        binding = self._product_binding(fields, title, origin, decision)
        if binding.reason or binding.request.store or binding.request.formats:
            diagnostics["product_binding"] = binding.receipt(origin)
        if not binding.reason:
            return decision, None
        # U6를 꺼도 기존 L2·T2 검사가 현재 이용 상품을 독립적으로 확인할 수 있다.
        # 이 검사들은 자체 UEV 게이트를 유지한다. 새 형식이나 판매처 단서를 추정하는 데는 쓰지 않는다.
        if (binding.reason == "requested_store" and binding.request.source in {"current_use", "reply_use"}
                and (not self.work_entity_graph or not fields.get("post_day"))):
            return decision, None
        if binding.reason == "awaited_store" and not self.work_entity_graph:
            return decision, None

        def hold(code):
            notes.append("u1_blocked:" + code)
            return _reproject_decision(pid, fields, decision, final_title=title, verified_url=url,
                                       blocked=True, block_reason=code), None

        alternative = binding.alternative
        if alternative is None:
            return hold(self._binding_hold(binding.reason))
        target = canonical_official_url(alternative["url"])
        if binding.request.source == "current_use":
            notes.append("u6_url_resolved:current_platform_use")
        if (not self._uev_enabled or not callable(getattr(self._uev_verifier, "verify", None))
                or (origin != url and target != url)):
            if binding.request.source == "current_use":
                return hold("store_cue_listing_requires_uev")
            return hold("store_edition_rebound_requires_uev")
        if decision.get("verified_alias_listing") and decision["verified_alias_listing"] != target:
            return hold("verified_alias_listing_changed")
        self._discard_product_evidence(decision)
        try:
            page = self.meta_cache.get_or_fetch(target, self.mcp, current_run=True) or {}
            issue = self._rebound_page_issue(fields, target, alternative, binding.shared_authors, page)
        except Exception as exc:
            notes.append(f"store_edition_rebound_held:{type(exc).__name__}")
            return hold("store_edition_rebound_page_unverified")
        if issue:
            return hold("store_edition_rebound_" + issue)
        new_title = clean_platform_title(alternative["title"], target)
        again = self._product_binding(fields, new_title, target, decision, page)
        if again.reason:
            return hold(self._binding_hold(again.reason))
        notes.append(f"store_edition_rebound:{binding.reason}:{binding.proof}:{origin}->{target}")
        decision.update(store_edition_rebound={"from_url": origin, "url": target},
                        title=new_title, url=target, authors=list(alternative["authors"]),
                        official_product_authors=list(alternative["authors"]))
        return decision, page

    def _pre_post_listing(self, fields, title, url, decision, *, replacing_awaited=False):
        """Wave 39A: 선택한 상품이 아직 없던 때라면, 같은 작가의 같은 작품 가운데 당시 존재한 공식 상품을
        찾는다. `(row, proof)`를 반환한다. 글이 작품을 늦게 생긴 상품의 판매처와 연결하면 `(None, note)`,
        글보다 앞선다고 입증된 상품이 없으면 `(None, "")`다.

        입점을 기다린다는 말은 판매처 지정이 아니다. 대안의 존재를 입증하는 날짜 근거는 그 상품을
        기다린다는 말도 반박한다. 똑같이 이른 판매처가 여럿이면 모호한 것으로 본다.

        후보는 형식과 선택한 제목 키가 같고, 공통 저자 표기와 회차가 있는 스냅샷 상품이다. 엔터티 그래프로
        연결되거나 같은 제목으로 등록돼 있어야 한다. 글이 판매처를 밝히면 그 판매처의 상품만 받으므로
        글이 쓰지 않은 판매처로 공개 대상을 옮기지 않는다."""
        written = publication_day(fields.get("post_day") or fields.get("post_date"))
        if self.official_catalog is None or written is None:
            return None, ""
        selected = [r for r in self.official_catalog.lookup_by_url(url) if canonical_official_url(r.get("url")) == url]
        own = (_author_credits(a for r in selected for a in r.get("authors") or ())
               or _author_credits(decision.get("authors")))
        key, kind = work_title_key(title), edition_and_title(title)[0]
        here = official_product_platform(url)
        store = "" if replacing_awaited else self._designated_store(fields, title, decision)
        found = {}
        for row in selected:
            for other in self._older_listings(row):
                target = canonical_official_url(other.get("url"))
                credits = _author_credits(other.get("authors"))
                if (not target or target == url or target in found
                        or other.get("source_partition") != "official_platform_snapshot"
                        or work_title_key(other["title"]) != key or edition_and_title(other["title"])[0] != kind
                        or not (own.keys() & credits.keys())
                        or type(other.get("chapter_count")) is not int or other["chapter_count"] <= 0):
                    continue
                day, source = self._first_existence(target, [other], written=written, require_episode=True)
                if day is not None and day <= written:
                    found[target] = (other, day, source)
        if not found:
            return None, ""
        if store:
            found = {t: v for t, v in found.items() if official_product_platform(t) == store}
            if not found:
                return None, f"pre_post_listing_kept:named_store:{store}"
        if replacing_awaited:
            first = min(v[1] for v in found.values())
            if len({official_product_platform(t) for t, v in found.items() if v[1] == first}) != 1:
                return None, ""
        target = min(found, key=lambda t: (not replacing_awaited and official_product_platform(t) != here, found[t][1], t))
        row, day, source = found[target]
        return row, f"{source}:{day.isoformat()}"

    def _work_surfaces(self, title, decision):
        return [title, edition_text(title), decision.get("title"), decision.get("matched_surface"),
                *(decision.get("product_aliases") or ()), *(decision.get("aliases") or ()),
                *(decision.get("l1_observed_alias_forms") or ())]

    def _awaited_store_of_listing(self, fields, title, url, decision, page=None) -> str:
        """Wave 40A: 글이 작품이 아직 들어오지 않았다고 말하면, 선택한 상품의 판매처를 반환한다.

        글쓴이가 직접 읽거나 산다고 지정한 판매처는 댓글의 기다린다는 말보다 우선한다. 글을 쓴 날까지
        등록된 상품은 댓글이 무엇을 묻든 이미 있는 것이다."""
        here = official_product_platform(url)
        if not here or here not in _stores_awaiting_launch(fields, self._work_surfaces(title, decision)):
            return ""
        request = self._listing_request(fields, title, decision)
        if request.store == here:
            return ""
        if self.work_entity_graph and here not in request.repeated:
            # U6 경로는 뒷받침이 있어야 한다. 추측성 댓글 하나로는 판단하지 않는다.
            return ""
        written = publication_day(fields.get("post_day") or fields.get("post_date"))
        rows = [r for r in (self.official_catalog.lookup_by_url(url) if self.official_catalog else ())
                if canonical_official_url(r.get("url")) == url]
        evidence = self._existence_evidence(url, rows, page, title=title, written=written, require_episode=True)
        if written and any(day <= written for day in evidence.values()):
            return ""
        return here

    def _listing_credits(self, url, decision, page) -> dict:
        """이 URL에 묶인 저자 표기를 우선한다. 이전 후보로 새 충돌을 해소할 수 없다."""
        names = []
        if self.official_catalog is not None:
            rows = [r for r in self.official_catalog.lookup_by_url(url) if canonical_official_url(r.get("url")) == url]
            names.extend(a for r in rows for a in r.get("authors") or ())
        if self.work_entity_graph:
            try:
                record = self.work_entity_graph.resolve_by_url(url)
                listings = self.work_entity_graph.get_listings(record.canonical_work_id) if record else ()
                names.extend(a for listing in listings if canonical_official_url(getattr(listing, "canonical_url", "")) == url
                             for a in getattr(listing, "authors", None) or ())
            except (RuntimeError, sqlite3.Error):
                pass
        meta = (page or {}).get("metadata") or {}
        for receipt in (meta, decision.get("u1_verified_receipt") or {}):
            if canonical_official_url(receipt.get("official_url")) == url:
                names.extend(re.split(r"[,/;&·]", str(receipt.get("author") or "")))
        return _author_credits(names) or _author_credits(decision.get("official_product_authors")
                                                        or decision.get("authors") or decision.get("l1_authors"))

    def _explicit_writer_conflict(self, fields, title, url, decision, page):
        """Wave 40A: 글이 선택한 작품의 작가로 밝힌 이름이 상품의 기록에 없다.

        `(name, row)`를 반환한다. `name`은 제목이나 본문이 작품의 작가로 밝힌 등록 작가 이름이다. 상품에
        기록된 어떤 저자 표기와도 같지 않고, 포함 관계도 줄인 꼴도 아니며, 공동 집필이나 필명 변경의
        근거도 없어야 한다. 아니면 "". `row`는 그 작가 이름으로 등록된 같은 제목·같은 형식의 회차 있는
        상품이다. 스냅샷에 정확히 하나일 때만 반환하고 아니면 None."""
        if self.official_catalog is None:
            return "", None
        known = getattr(self.official_catalog, "has_registered_author", None)
        credited = _explicitly_credited_writers(fields, self._work_surfaces(title, decision), known=known)
        if not credited or not known:
            return "", None
        credits = self._listing_credits(url, decision, page)
        if not credits:
            return "", None
        writers = set(credits) - GENERIC_2CHAR_WORDS - GENERIC_ENTITY_NAMES - {norm_compact(edition_text(title))}
        people = {norm_compact(c) for c in (*(decision.get("product_characters") or ()), *(decision.get("characters") or ()))}
        conflicts = [name for name, form in credited
                     if (form != "title_genitive" or len(norm_compact(name)) >= 3)
                     and norm_compact(name) not in people and not PLATFORM_MENTION_RE.fullmatch(name)
                     and not any(_same_writer(name, credit) for credit in credits)
                     and known(name) and not _positive_credit_relation(fields, name, writers)]
        if not conflicts:
            return "", None
        name = conflicts[0]
        if len(credited) != 1:
            # 긍정하는 작가 표기가 서로 충돌하면 바로 공개하지도, 추측으로 전환하지도 않는다.
            return name, None
        key, kind = work_title_key(title), edition_and_title(title)[0]
        rows = {}
        for row in self._exact_snapshot_products(title) if getattr(self.official_catalog, "lookup_exact_title", None) else ():
            target = canonical_official_url(row.get("url"))
            if (target and target != url and row.get("source_partition") == "official_platform_snapshot"
                    and target != (decision.get("pre_post_listing") or {}).get("late_url")
                    and not any((decision.get(flag) or {}).get("from_url") == target
                                for flag in ("store_cue_listing", "store_not_launched_listing"))
                    and work_title_key(row["title"]) == key and edition_and_title(row["title"])[0] == kind
                    and type(row.get("chapter_count")) is int and row["chapter_count"] > 0
                    and not _listed_after_post(fields.get("post_day") or fields.get("post_date"), row)
                    and any(_same_writer(name, credit) for credit in _author_credits(row.get("authors")))
                    and not self._awaited_store_of_listing(fields, row["title"], target, decision)):
                rows[target] = row
        here = [row for target, row in rows.items() if official_product_platform(target) == official_product_platform(url)]
        pool = here or list(rows.values())
        return name, (pool[0] if len(pool) == 1 else None)

    def _uncatalogued_without_metadata(self, fields, decision, title, url, page, t2_receipt) -> str:
        """Wave 40A: 공식 스냅샷에도 엔터티 그래프에도 없고, 글과 비교할 소개글도 태그도 없는 상품.
        이 상품을 입증할 것은 일치한 이름뿐이다. 글쓴이가 쓴 주소나 제목과 확인된 작가가 있어야 한다.
        글 제목이 작품명 전체로 시작하고 본문에 연재 단서가 있으며 독립적으로 확인된 저자 표기가
        하나 있으면 UEV를 거쳐야 한다."""
        if not decision.get("official_product_unverified"):
            return ""
        if (page or {}).get("status") != "verified" and not decision.get("product_corroborated"):
            # 검증된 상세 정보가 전혀 없다. 로컬 카탈로그에 작가가 있어도
            # 필수 official_product_unverified 거부와 그 U2 진단을 유지한다.
            return ""
        if self.official_catalog is not None and any(
                canonical_official_url(r.get("url")) == url for r in self.official_catalog.lookup_by_url(url)):
            return ""
        if self.work_entity_graph:
            try:
                if self.work_entity_graph.resolve_by_url(url) is not None:
                    return ""
            except (RuntimeError, sqlite3.Error):
                pass
        if self._uev_official_meta(url, page, t2_receipt or {}).get("meta_available"):
            return ""
        if url in _authored_official_urls(fields):
            return ""
        recorded = _author_credits(decision.get("l1_authors") or ())
        meta = (page or {}).get("metadata") or {}
        shown = _author_credits(re.split(r"[,/;&·]", str(meta.get("author") or "")))
        if ((page or {}).get("status") != "verified" or canonical_official_url(meta.get("official_url")) != url
                or not snapshot_matches_live_title(title, meta.get("verified_display_title"), url)
                or not shown or (recorded and recorded.keys() != shown.keys())):
            return "weak_uncatalogued_no_meta"
        channels = [fields.get(ch) or "" for ch in ("title", "body")]
        key = norm_compact(edition_text(title))
        writers = set(shown) - GENERIC_2CHAR_WORDS - GENERIC_ENTITY_NAMES - {key}
        words = re.findall(r"[가-힣A-Za-z0-9]+", edition_text(title))
        titled = len(words) >= 2 and (any(surface_spans(ch, {key}) for ch in channels) or _title_core_in_post(title, channels))
        credited = {norm_compact(name) for name, _ in _explicitly_credited_writers(fields, [title, edition_text(title)])}
        if titled and credited and credited <= writers:
            return ""
        if (self._uev_enabled and titled and len(recorded) == len(writers) == 1
                and norm_compact(meta["verified_display_title"]) == key
                and re.match(_spaced(key).pattern + r"(?=\s|$)", channels[0].strip(), re.I)
                and (_U2_OVERRIDE_U3_SERIAL_RE.search(channels[1]) or _EPISODE_NUMBER_RE.search(channels[1]))
                and not decision.get("homonym_conflict") and not decision.get("competing_same_clue_titles")
                and not any(surface_spans(ch, writers) for ch in channels)):
            decision["uncatalogued_exact_headline"] = True
            return ""
        return "weak_uncatalogued_no_meta"

    def _selected_metadata_conflict(self, fields, title, url, page, decision=None, *, pinned=False):
        """모든 후보 경로와 URL 교체 뒤에 같은 회차 수 계약을 적용한다."""
        if decision and url != decision.get("url"):
            # 형식, 글 이전 상품, 빈 상품, 입점, 저자 표기에 따른 교체 직후에 호출한다.
            check = self._product_binding(fields, title, url, decision, page)
            if check.reason:
                return True, self._binding_hold(check.reason), {}
        rows = self.official_catalog.lookup_by_url(url) if self.official_catalog else []
        selected = [r for r in rows if canonical_official_url(r.get("url")) == url]
        post_day = fields.get("post_day") or fields.get("post_date")
        written = publication_day(post_day)
        evidence = self._existence_evidence(url, selected, page, title=title, written=written, probe_late=True)
        proven = min(evidence.values()) if evidence else None
        if decision is not None:
            decision.pop("first_existence", None)
            if written and proven and ("registered" not in evidence or evidence["registered"] > written):
                source = min(evidence, key=evidence.get)
                decision["first_existence"] = {"official_url": url, "day": proven.isoformat(), "source": source,
                                               "posted": written.isoformat(),
                                               **{k: v.isoformat() for k, v in sorted(evidence.items())}}
                neighbor = self._id_order_day(selected)
                if neighbor:
                    decision["first_existence"]["id_order_diagnostic"] = neighbor.isoformat()
        if written and proven and proven > written:
            return True, "meta_post_predates_product", {"switchable": not pinned}
        # Wave 37A/B: 글쓴이가 이 작품의 입점이 임박했다고 알렸으면, 하루라도 늦게 등록된 상품이 바로 그
        # 예정된 상품이다. 이전 판본이 기록에 있으면 작품의 새 입점을 명시한 경우만 센다.
        # 재개한다고 한 연재는 이전 판본이다.
        late = [row for row in selected if _listed_after_post(post_day, row)]
        if late and not pinned:
            earlier = any((day := product_publication_day(old)) and day <= written
                          for row in late for old in self._older_listings(row))
            known = decision or {}
            names = [title, edition_text(title), *(r.get("title") for r in selected),
                     *(known.get("product_aliases") or ()), *(known.get("l1_observed_alias_forms") or ())]
            if _announces_upcoming_release(fields, names, earlier_edition=earlier):
                return True, "meta_post_predates_product", {}
        selected_page = page
        reference = self.meta_cache.reference_metadata(url, title)
        live = (page or {}).get("metadata") or {}
        if reference and ((page or {}).get("status") != "verified" or canonical_official_url(live.get("official_url")) != url):
            selected_page = {"status": "verified", "metadata": reference}
        elif reference and verified_episode_count(live) is None and verified_episode_count(reference) is not None:
            selected_page = {**page, "metadata": {**live, "episode_count": verified_episode_count(reference)}}
        alternative = False
        if (any(type(r.get("chapter_count")) is int and r["chapter_count"] == 0 for r in selected)
                and verified_episode_count((selected_page or {}).get("metadata") or {}) is None):
            if getattr(self.official_catalog, "lookup_exact_title", None):
                alternative = any(canonical_official_url(r.get("url")) != url and work_title_key(r["title"]) == work_title_key(title)
                                  and (r.get("chapter_count") or 0) > 0 for r in self._exact_snapshot_products(title))
            if not alternative and self.work_entity_graph:
                try:
                    record = self.work_entity_graph.resolve_by_url(url)
                    alternative = bool(record and any(r.canonical_url != url and r.chapter_count > 0
                                       and work_title_key(r.raw_title) == work_title_key(title)
                                       for r in self.work_entity_graph.get_listings(record.canonical_work_id)))
                except (RuntimeError, sqlite3.Error):
                    pass  # 독립된 L2와 검증된 페이지 근거는 그대로 적용한다.
        return check_metadata_conflict(fields, title, url, selected_page, snapshot_zero_with_alternative=alternative,
                                       snapshot_authors=[a for r in selected for a in r.get("authors") or ()],
                                       pinned_product=pinned)

    def _product_identity_guard(self, fields: dict, decision: dict, title: str, url: str,
                                page: Optional[dict], t2_verified_urls: set[str], *, has_image: bool = False) -> str:
        """U2 전에 독립적인 상품 근거를 기록하고, 풀리지 않은 경쟁 결속은 보류한다."""
        products = self.official_catalog.lookup_by_url(url) if self.official_catalog is not None else []
        products = [r for r in products if canonical_official_url(r.get("url")) == url]
        meta = (page or {}).get("metadata") or {}
        verified_page = ((page or {}).get("status") == "verified" and canonical_official_url(meta.get("official_url")) == url
                         and snapshot_matches_live_title(title, meta.get("verified_display_title"), url))
        if decision.get("surface_grounding_reason") in {"exact_base_title", "exact_2char_title_token"}:
            lookup = getattr(self.official_catalog, "works_by_homonymous_author", None)
            credits = _author_credits(a for row in products for a in row.get("authors") or ())
            if verified_page:
                credits.update(_author_credits(meta.get("author")))
            people = set(credits) | set(decision.get("product_characters") or ())
            people -= GENERIC_2CHAR_WORDS | GENERIC_ENTITY_NAMES | {norm_compact(edition_text(title))}
            people.update(name + "님" for name in credits if name in people)
            channels = [fields.get(ch) or "" for ch in FIELDS]
            if (lookup and norm_compact(edition_text(title)) not in credits
                    and not any(url in official_urls_in_text(ch) or surface_spans(ch, people) for ch in channels)):
                works = lookup(title)
                if len(works) >= 2:
                    decision.update(title_author_homonym_collision=True, homonym_author_works=works)
        missing = self.official_catalog is not None and not (
            products or self.meta_cache.reference_verifies(url, title) or url in t2_verified_urls)
        if missing:
            decision["official_product_unverified"] = True
            decision["product_corroborated"] = bool(verified_page and not _snapshot_page_issue(
                {"title": decision.get("title") or title}, url, page,
                expected_authors=decision.get("l1_authors") or ()))
        if _uncorroborated_snapshot(fields, decision, title, url, page, products):
            reference = self.meta_cache.reference_metadata(url, title)
            if not self._homonym_review_supported(fields, decision, title, url, products, reference):
                return "uncorroborated_homonym_product"
        rivals = self._shared_alias_competitors(fields, decision, title, products)
        if not rivals:
            return ""

        channels = [fields.get(ch) or "" for ch in FIELDS]
        clue = norm_compact(decision.get("matched_surface"))
        observed = set(decision.get("l1_observed_alias_forms") or ())
        raw_aliases = {norm_compact(a) for a in decision.get("product_aliases") or ()}
        base_clue = clue
        if clue not in raw_aliases:
            for suffix in (ALIAS_ENDING_RE, PARTICLE_SUFFIX_RE):
                stripped = suffix.sub("", clue)
                if stripped != clue and stripped in observed:
                    base_clue = stripped
                    break
        rivals = {t for t in rivals if work_title_key(t) != work_title_key(title)}
        rival_products = []
        resolved_rivals = set()
        strong_rivals = set()
        local_collision = False
        row_labels = set(decision.get("shared_alias_labels") or ())
        selected_authors = (_author_credits(a for r in products for a in r.get("authors") or ())
                            or _author_credits(decision.get("l1_authors")))
        known_labels = decision.get("shared_alias_labels_by_surface", {})
        runtime_labels = decision.get("official_shared_aliases", {})
        soft_prefix = decision.get("headline_prefix_clue")
        major_selected = official_product_platform(url) in MAJOR_NOVEL_STORES
        strong_rows = []
        for rival in sorted(rivals):
            # 정제된 카탈로그는 경쟁작을 "title (credits)" 꼴로 표시한다.
            # 글자 그대로의 제목을 먼저 찾고, 이어서 저자 표기가 맞는 표시 형식을 푼다.
            display = re.fullmatch(r"(.+) \(([^()]+)\)", rival)
            for name in dict.fromkeys([rival, display[1] if display else rival]):
                rows = self._exact_snapshot_products(name) if self.official_catalog is not None else []
                rows = [*rows, *(r for r in getattr(self.catalog, "by_title", {}).get(norm_compact(name), ())
                                 if r.get("binding_verified"))]
                if name != rival:
                    credits = _author_credits(display[2].split(","))
                    rows = [r for r in rows if credits.keys() & _author_credits(r.get("authors")).keys()]
                matched = [r for r in rows if work_title_key(r["title"]) == work_title_key(name)
                           and work_title_key(name) != work_title_key(title)
                           and canonical_official_url(r.get("url")) not in {"", url}]
                if matched:
                    if rival in row_labels and selected_authors and all(
                        selected_authors.keys() & _author_credits(r.get("authors")).keys() for r in matched
                    ):
                        rivals.discard(rival)
                        break
                    keys = {k for labels in (known_labels, runtime_labels) for k, matches in labels.items()
                            if rival in matches and k != soft_prefix}
                    if clue and clue != soft_prefix and (not keys or rival not in row_labels):
                        keys.add(clue)
                        if base_clue != soft_prefix:
                            keys.add(base_clue)
                    for product in matched:
                        hard, local = _shared_product_binding(product, keys, selected_authors,
                                                              row_label=rival in row_labels, major_selected=major_selected)
                        if hard:
                            strong_rivals.add(product["title"])
                            strong_rows.append(product)
                        local_collision |= local
                    rival_products.extend(matched)
                    resolved_rivals.add(rival)
                    break
        decision["competing_same_clue_titles"] = sorted(rivals)
        if not rivals:
            decision["ambiguous_shared_alias"] = False
            return ""
        decision["verified_clue_competitors"] = sorted(strong_rivals)
        rival_forms = {work_title_key(t) for t in rivals}
        credits = _author_credits(a for r in products for a in r.get("authors") or ())
        if not credits:
            credits = _author_credits([meta["author"]] if verified_page and meta.get("author") else decision.get("l1_authors"))
        rival_names = {norm_compact(a) for r in rival_products for a in r.get("authors") or ()}
        store = official_product_platform(url)
        mentioned = {m.lastgroup for text in channels for m in PLATFORM_MENTION_RE.finditer(text)}
        service = named_offer_platform(fields)
        if service:
            mentioned.add(service)
        known_rival_stores = {official_product_platform(r.get("url") or "") for r in rival_products}
        different_outlets = rivals <= resolved_rivals and store not in known_rival_stores
        platform_specific = mentioned == {store} and (not rivals or different_outlets)
        distinct_authors = credits.keys() - rival_names - GENERIC_2CHAR_WORDS - GENERIC_ENTITY_NAMES - {clue}
        author_specific = any(surface_spans(ch, distinct_authors) for ch in channels)
        title_surface = norm_compact(edition_text(title))
        eligible_titles = {title_surface} if not any(title_surface in norm_compact(edition_text(t)) for t in rivals) else set()
        if decision.get("ambiguous_shared_alias"):
            eligible_titles.discard(clue)
        full_title = any(surface_spans(ch, eligible_titles) for ch in channels)
        linked = any(url in official_urls_in_text(ch) for ch in channels)
        if author_specific or platform_specific or linked:
            return ""
        def resolve(rival_products, strong_rivals):
            excluded = GENERIC_ENTITY_NAMES | GENERIC_2CHAR_WORDS | GENERIC_STOP_ABBREV
            distinctive = {norm_compact(w) for w in re.findall(r"[가-힣a-zA-Z0-9]+", edition_text(title))}
            distinctive = {w for w in distinctive - excluded if len(w) >= 2 and w not in clue
                           and not any(w in rival for rival in rival_forms)}
            # 바로 이 검증된 상품에 묶인 등장인물만 쓰고, 알려진 경쟁작의 등장인물은 뺀다.
            rival_chars = {norm_compact(c) for r in rival_products for c in r.get("characters") or ()}
            authored = "\n".join(fields.get(ch) or "" for ch in ("title", "body"))
            independent = [r for r in rival_products if credits and not DERIVATIVE_RIVAL.search(r["title"])
                           and (rival_credits := _author_credits(r.get("authors")))
                           and credits.keys().isdisjoint(rival_credits)]
            rival_only = {norm_compact(c) for r in independent for c in r.get("characters") or ()}
            rival_only -= excluded | {clue} | set(decision.get("product_characters") or ())
            if surface_spans(authored, {c for c in rival_only if len(c) >= 2}):
                return "ambiguous_alias_rival_character_conflict"
            if not decision.get("l1_author_conflict") and decision.get("url") == url:
                names = set(decision.get("product_characters") or ()) - excluded - rival_chars - {clue}
                lookup = getattr(self.catalog, "lookup_character", None)
                if lookup:
                    names = {n for n in names if not any(work_title_key(r["title"]) in rival_forms for r in lookup(n))}
                if any(surface_spans(ch, names) for ch in channels):
                    return ""
            work_names = {work_title_key(title), clue, *decision.get("l1_observed_alias_forms", ())}
            if (decision.get("ambiguous_shared_alias") and credits
                    and _different_writer(authored, credits, work_names)):
                return "ambiguous_alias_author_mismatch"
            if full_title or any(surface_spans(ch, distinctive) for ch in channels):
                return ""
            if (has_image and decision.get("ambiguous_shared_alias")
                    and (not (fields.get("ocr") or "").strip() or _transcript_silent(fields, decision, title))
                    and not norm_compact(fields.get("body")) and not norm_compact(fields.get("comments"))):
                return "ambiguous_alias_no_disambiguator"
            independent_credits = {a for r in independent for a in _author_credits(r.get("authors"))}
            if surface_spans(authored, independent_credits - excluded - {clue}):
                return "ambiguous_alias_rival_author_conflict"
            removed = _author_credits(decision.get("sanitized_foreign_authors"))
            if (decision.get("ambiguous_shared_alias") and
                    any(removed.keys() & _author_credits(r.get("authors")).keys() for r in independent)):
                # 이전에 이 작가들 사이에서 섞였던 공유 별칭은 줄거리 묘사만으로 다시 연결할 수 없다.
                return "ambiguous_alias_no_disambiguator"
            if (decision.get("ambiguous_shared_alias") and len(base_clue) >= 4
                    and base_clue not in title_surface
                    and any(norm_compact(edition_text(r["title"])).startswith(base_clue) for r in independent)):
                # 제목의 부분 문자열이 아닌 공유 별칭은, 그 별칭으로 시작하는 독립된 공식 작품들보다 우선할 수 없다.
                return "ambiguous_alias_no_disambiguator"
            if decision.get("l1_binding_grounded") and not local_collision:
                exact = any(surface_spans(fields.get(ch) or "", {title_surface}) for ch in ("title", "body"))
                registered = {s for s in decision.get("l1_observed_alias_forms", ()) if len(s) >= 3}
                observed = any(surface_spans(fields.get(ch) or "", registered) for ch in ("title", "body"))
                context = norm_compact(authored)
                for name in sorted(registered | {title_surface, clue}, key=len, reverse=True):
                    if name:
                        context = context.replace(name, " ")
                if ((exact or observed) and WORK_DISCUSSION.search(context)
                        or exact and re.search(r"끝내|끝나|끝났", context)):
                    return ""
            if not strong_rivals or specific_story_context(authored) or contextual_l1_alias(fields, decision):
                return ""
            review_basis = shared_alias_review_basis(fields, decision, title, strong_rivals)
            if review_basis:
                decision["shared_alias_review_basis"] = review_basis
                return ""
            return "ambiguous_alias_no_disambiguator"

        issue = resolve(rival_products, strong_rivals)
        if issue != "ambiguous_alias_no_disambiguator":
            return issue
        # Wave 37A/B: 알려진 판본이 모두 글보다 늦게 등록됐거나, 이 스레드가 공유 이름으로 언급한 회차보다
        # 짧은 경쟁작은 그 이름이 가리킨 작품일 수 없다. 도달 가능한 경쟁작만 놓고 보류를 다시 판단한다.
        # 경쟁작 목록과 공유 별칭 플래그는 그대로 두므로 U2와 통합 검증기는
        # 여전히 모든 경쟁작을 본다.
        anchors = [title, clue, *credits]
        anchors += [n for key in ("product_aliases", "l1_observed_alias_forms", "product_characters")
                    for n in decision.get(key) or ()]
        foreign = [m.get(key) for m in decision.get("other_grounded_work_mentions") or () for key in ("surface", "title")]
        cited = _cited_instalments(fields, anchors, foreign)
        if not (any(cited) and products and all(_holds_instalments(r, *cited) for r in products)):
            cited = (0, 0)
        gone = [r for r in rival_products if self._out_of_reach(fields, r, cited)]
        if not gone:
            return issue
        gone_urls = {canonical_official_url(r.get("url")) for r in gone}
        reachable = [r for r in rival_products if canonical_official_url(r.get("url")) not in gone_urls]
        strong_left = {r["title"] for r in strong_rows if canonical_official_url(r.get("url")) not in gone_urls}
        if resolve(reachable, strong_left):
            return issue
        left = {work_title_key(r["title"]) for r in reachable}
        decision["out_of_reach_competitors"] = sorted({r["title"] for r in gone if work_title_key(r["title"]) not in left})
        return ""

    def _serial_edition(self, fields, title, url, page):
        authored = (fields.get("title") or "") + "\n" + (fields.get("body") or "")
        if not SERIAL_CUE.search(authored) or VOLUME_CUE.search(authored):
            return None, ""
        products = self.official_catalog.lookup_by_url(url) if self.official_catalog else []
        selected = [r for r in products if canonical_official_url(r["url"]) == url]
        meta = (page or {}).get("metadata") or {}
        verified = (page or {}).get("status") == "verified" and canonical_official_url(meta.get("official_url")) == url
        names = [r["title"] for r in selected] + [title]
        if verified:
            names.append(meta.get("verified_display_title") or "")
        volume = next((name for name in names if VOLUME_MARKER.search(name)), "")
        if not volume:
            return None, ""
        base = VOLUME_MARKER.sub("", volume).strip()
        authors = _author_credits(a for r in selected for a in r.get("authors") or ())
        if not authors and verified:
            authors = _author_credits([meta.get("author")])
        lookup = getattr(self.official_catalog, "lookup_product_homonyms", self._exact_snapshot_products)
        matches = {}
        if self.official_catalog and base and authors:
            store = official_product_platform(url)
            for row in lookup(base):
                other_url = canonical_official_url(row["url"])
                if (other_url and other_url != url and official_product_platform(other_url) == store
                        and norm_compact(row["title"]) == norm_compact(base)
                        and authors.keys() == _author_credits(row.get("authors")).keys()):
                    matches[other_url] = row
        if len(matches) == 1:
            return next(iter(matches.values())), ""
        return None, "edition_serial_vs_volume_mismatch"

    def _authored_product_focus(self, fields, decision, title, url, groups, mentioned, *, has_image=False):
        if _unspecific_derivative(fields, decision, title, url):
            return "unspecific_derivative_parody"
        if (has_image and decision.get("surface_grounding_reason") == "single_character_in_post"
                and (not (fields.get("ocr") or "").strip() or _transcript_silent(fields, decision, title))
                and len(_caption_text(fields.get("title") or "")) <= 10
                and not norm_compact(fields.get("body")) and not norm_compact(fields.get("comments"))):
            return "single_character_image_uncorroborated"
        if character := _isolated_character(fields, decision, title):
            words = re.findall(r"[가-힣a-z0-9]+", _CAPTION_PREFIX.sub("", fields.get("title") or "").casefold())
            first = next((i for i, word in enumerate(words) if word not in _DISCOURSE_OPENERS), len(words))
            if first + 1 < len(words) and surface_spans(words[first + 1], {character}):
                prefix = words[first]
                letters = re.sub(r"\d+", "", prefix)
                if len(letters) >= 2:
                    proposed_terms = (
                        title,
                        *(decision.get("aliases") or ()),
                        *(decision.get("official_product_authors") or decision.get("authors") or ()),
                        *(decision.get("product_characters") or ()),
                    )
                    def _is_subseq(needle: str, haystack: str) -> bool:
                        it = iter(haystack)
                        return all(ch in it for ch in needle)
                    if not any(_is_subseq(letters, norm_compact(edition_text(t))) for t in proposed_terms if t):
                        proposed_key = work_title_key(title)
                        for group in groups:
                            if work_title_key(group.title) == proposed_key:
                                continue
                            g_words = re.findall(r"[가-힣a-z0-9]+", edition_text(group.title).casefold())
                            initials = "".join(w[0] for w in g_words if w) if len(g_words) >= 2 else ""
                            alias_norms = {norm_compact(a) for a in group.aliases if a}
                            alias_letters = {re.sub(r"\d+", "", a) for a in alias_norms}
                            if (letters == initials) or (prefix in alias_norms) or (letters in alias_letters):
                                return "single_character_headline_rival_prefix"
        header = fields.get("title") or ""
        names = {norm_compact(n) for n in (title, *(decision.get("aliases") or ()),
                                           *(decision.get("product_characters") or ()))}
        names -= GENERIC_ENTITY_NAMES | GENERIC_2CHAR_WORDS
        subjects = getattr(self.official_catalog, "headline_subject_products", None)
        if url not in official_urls_in_text(header) and not surface_spans(header, names):
            rivals = list(decision.get("author_headline_competitors") or ())
            if subjects:
                rivals.extend(r["title"] for r in subjects(fields) if canonical_official_url(r["url"]) != url)
            prefixes = {g.title: norm_compact(r["headline_surface"]) for g in groups for r in g.rows
                        if g.title in rivals and verified_headline_prefix(r, fields)}
            for rival in rivals:
                key = prefixes.get(rival) or work_title_key(rival)
                if key and not any(key in name for name in names) and surface_spans(header, {key}):
                    return "author_title_other_official_work_conflict"
        body = fields.get("body") or ""
        if not (re.search(r"[,、/·\n]|(?:하고|이랑|랑)\s", body)
                and re.search(r"(?<!\w)(?:모두|전부|둘\s*다|셋\s*다|다)\s*(?:재밌|재미|좋|맛있|훌륭|명작)", body)):
            return ""
        authors = _author_credits(decision.get("official_product_authors") or decision.get("authors"))
        named = {a for _, _, a in surface_spans(header + "\n" + body, authors)}
        if not authors:
            return ""
        lookup = getattr(self.official_catalog, "authored_abbreviation_products", None)
        rows = [r for g in groups for r in g.rows]
        if named and lookup:
            rows.extend(lookup(fields))
        if self.official_catalog:
            for other in mentioned:
                rows.extend(self._exact_snapshot_products(other))
        by_surface = {}
        for row in rows:
            writers = authors.keys() & _author_credits(row.get("authors")).keys()
            if not writers:
                continue
            terms = {norm_compact(edition_text(row["title"]))}
            if row.get("binding_verified"):
                terms.update(norm_compact(a) for a in row.get("aliases") or ())
            if row.get("match_type") == "official_snapshot_author_abbrev":
                terms.add(norm_compact(row.get("matched_surface")))
            for start, end, _ in surface_spans(body, terms - GENERIC_STOP_ABBREV - GENERIC_2CHAR_WORDS):
                titles = by_surface.setdefault((start, end), {})
                titles.setdefault(work_title_key(row["title"]), set()).update(writers)
        unambiguous = [(pos, *next(iter(titles.items()))) for pos, titles in by_surface.items() if len(titles) == 1]
        if any(a[1] <= b[0] and left != right and common & other
               for a, left, common in unambiguous for b, right, other in unambiguous):
            return "multi_work_author_co_mention"
        return ""

    def _author_named_works(self, fields, decision, groups):
        lookup = getattr(self.official_catalog, "author_title_surfaces", None)
        official_names = lookup(fields) if lookup else {}
        title, aliases = decision["title"], decision.get("aliases") or ()
        names = {k: set(v) for k, v in official_names.items()}
        authored = (fields.get("title") or "") + "\n" + (fields.get("body") or "")
        headline = fields.get("title") or ""
        operands = headline if HEADLINE_RANK_COMPARISON.search(headline) else ""
        series = edition_text(title).split()
        continuity = (len(series) >= 2 and re.search(r"(?:이어지는|연결되는)\s*(?:작품|소설|세계관)", authored)
                      and any(surface_spans(fields.get(ch) or "", {norm_compact(title)}) for ch in ("title", "body")))
        for group in groups:
            if group.verified_urls or group.unverified_urls:
                # 이어지는 이야기인지 묻는 질문에서는 둘째 권·시리즈 이름이 이미 나온 앞부분을 생략할 수 있다.
                sibling = edition_text(group.title).split()
                if continuity and len(sibling) >= 2 and series[0] == sibling[0] and sibling != series:
                    suffix = norm_compact(" ".join(sibling[1:]))
                    if len(suffix) >= 3 and suffix not in GENERIC_STOP_ABBREV | GENERIC_2CHAR_WORDS:
                        names.setdefault(suffix, set()).add(group.title)
                for name in (group.title, *group.aliases):
                    key = norm_compact(edition_text(name))
                    if len(key) >= 2 and key not in GENERIC_2CHAR_WORDS | GENERIC_STOP_ABBREV:
                        names.setdefault(key, set()).add(group.title)
                for row in group.rows:
                    # 검색으로 찾은 부분열은 실제로 관측한 별칭이 아니다. 글쓴이가 그 표기를
                    # 비교 대상으로 실제로 썼을 때만 센다.
                    key = norm_compact(row.get("matched_surface"))
                    if (row.get("match_type") == "title_abbrev" and len(key) >= 3
                            and key not in GENERIC_2CHAR_WORDS | GENERIC_STOP_ABBREV
                              and (surface_spans(operands, {key}, particles_only=True) or re.search(r"(?<!\w)" + re.escape(key) +
                                           r"\s*(?:보다\s*(?:먼저|빨리)\s*(?:복귀|연재|완결|나오)"
                                            r"|중\s*(?:어느|어떤|뭐|무엇|누가)|급이면|유니버스면|둘\s*(?:다|만))", authored))
                            and re.search(".*?".join(map(re.escape, key)), norm_compact(group.title))):
                        names.setdefault(key, set()).add(group.title)
        lookup_names = getattr(self.catalog, "author_work_mentions", None)
        if operands:
            header_only = {"title": operands}
            ranked = (lookup_names(header_only, names, title, aliases) if lookup_names else
                      author_named_titles(header_only, names, {}, title, aliases))
            if len(ranked) >= 2:
                decision["headline_ranked_works"] = ranked
        return (lookup_names(fields, names, title, aliases) if lookup_names else
                author_named_titles(fields, names, {}, title, aliases))

    def _check_l1_product_authors(self, decision: Dict[str, Any], title: str, url: str) -> None:
        """스냅샷에만 있는 결속까지 포함해, 선택한 상품을 독립된 저자 표기와 대조한다."""
        if self.official_catalog is None:
            return
        selected = [r for r in self.official_catalog.lookup_by_url(url)
                    if canonical_official_url(r.get("url")) == url]
        exact = self._exact_snapshot_products(title)
        key = work_title_key(title)
        # 스냅샷은 모호한 짧은 제목의 정확 일치 조회를 일부러 막는다.
        # 다른 색인으로는 경쟁 상품을 찾아 검증할 수 있다.
        short_unresolved = not exact and len(key) <= 3 and any(work_title_key(r["title"]) == key for r in selected)
        if short_unresolved:
            lookup = getattr(self.official_catalog, "lookup_product_homonyms", None)
            exact = lookup(title) if lookup else self.official_catalog.search({"title": title}, limit=8)

        official = _author_credits(a for r in selected for a in r.get("authors", ()))
        local = _author_credits(decision.get("l1_authors"))
        products = {}
        for row in [*selected, *exact]:
            product_url = canonical_official_url(row.get("url"))
            if product_url and work_title_key(row["title"]) == key:
                products.setdefault(product_url, {}).update(_author_credits(row.get("authors")))
        credited = [(official_product_platform(u), names.keys()) for u, names in products.items() if names]
        distinctive = len(re.findall(r"[^\W_]+", edition_text(title))) >= 3 or len(norm_compact(edition_text(title))) >= 6
        homonyms = any(
            first.isdisjoint(second) and not (
                distinctive and platform and other_platform and platform != other_platform
                and any(min(len(a), len(b)) >= 2 and (a in b or b in a) for a in first for b in second)
            )
            for i, (platform, first) in enumerate(credited) for other_platform, second in credited[i + 1:]
        )
        # 이 상품에 다른 표기가 더 있거나 저자 표기가 불완전하다고 해서
        # 두 번째 작가가 있다고 보지 않는다. 추가 표기를 경쟁 상품과 연결해 본다.
        extra = local.keys() - official.keys()
        contaminated = False
        if extra and local.keys() & official.keys():
            for rival_title in set(decision.get("competing_same_clue_titles") or ()):
                rival_key = work_title_key(rival_title)
                if not rival_key or rival_key == key:
                    continue
                for row in self.official_catalog.lookup_exact_title(rival_title):
                    rival_url = canonical_official_url(row.get("url"))
                    if rival_url and rival_url != url and work_title_key(row["title"]) == rival_key:
                        products.setdefault(rival_url, {}).update(_author_credits(row.get("authors")))
            contaminated = any(
                rival_url != url and extra.intersection(names) and official.keys().isdisjoint(names)
                for rival_url, names in products.items()
            )
        if contaminated or homonyms or short_unresolved:
            decision.update(l1_author_conflict=contaminated, homonym_conflict=homonyms,
                            short_title_unresolved=short_unresolved and not homonyms,
                            official_product_authors=sorted(official.values()),
                            homonym_authors=[{"official_url": u, "authors": sorted(names.values())}
                                             for u, names in sorted(products.items()) if names])

    def _verified_alias_listing(self, pid, fields, rows, chosen, answer, has_image, title_token_df):
        """주소가 같은 T2 페이지, L2 제목, 작가가 유일하게 맞을 때만 오래된 L1 제목을 다시 평가한다."""
        if not self._uev_enabled or not self.official_catalog or has_image or not chosen:
            return None
        header = fields.get("title") or ""
        if not re.search(r"재밌|재미|읽|봤|본\s*거|에피소드|장면|전개|정주행|정독", header + "\n" + (fields.get("body") or "")):
            return None
        links = {canonical_official_url(r.get("url")) for r in chosen.rows if canonical_official_url(r.get("url"))}
        if len(links) != 1:
            return None
        url = next(iter(links))
        if _authored_official_urls(fields) - links:
            return None
        fetched = [r for r in rows if r.get("source_partition") == "hybrid_m3_live_t2_verified"
                   and r.get("match_type") == "t2_official_fetched_detail" and r.get("binding_verified")]
        if len(fetched) != 1 or canonical_official_url(fetched[0].get("url")) != url:
            return None
        meta = fetched[0].get("t2_fetched_meta") or {}
        title = meta.get("fetched_title") or ""
        author = norm_compact(meta.get("fetched_author") or "")
        if (not author or not title or not meta.get("fetched_synopsis")
                or title != fetched[0].get("title") or author not in _author_credits(fetched[0].get("authors"))):
            return None
        products = self.official_catalog.lookup_by_url(url)
        if len(products) != 1 or canonical_official_url(products[0].get("url")) != url:
            return None
        product = products[0]
        if (not snapshot_matches_live_title(product["title"], title, url)
                or author not in _author_credits(product.get("authors"))):
            return None
        written = publication_day(fields.get("post_day"))
        fetched = None if is_series_modification_source(meta.get("fetched_first_published_source")) else (
            publication_day(meta.get("fetched_first_published_at")))
        days = [day for day in (product_publication_day(product), fetched) if day]
        if not written or not days or max(days) > written:
            return None
        for row in chosen.rows:
            alias = norm_compact(row.get("matched_surface") or "")
            if (row.get("match_type") != "exact_alias" or row.get("binding_verified")
                    or canonical_official_url(row.get("url")) != url or len(alias) < 3
                    or alias not in {norm_compact(a) for a in row.get("aliases") or ()}
                    or not surface_spans(header, {alias}, particles_only=True)
                    or author not in _author_credits(row.get("authors"))):
                continue
            old = re.sub(r"\s*[\[(]완(?:결)?[\])]\s*$", "", row["title"])
            if not exact_title_integrity_match(old, title):
                # 제목이 바뀐 경우에는 특징적인 끝부분이 같고, 이 URL에 대한 두 번째 L1 근거가 있어야 한다.
                if (len(norm_compact(title)) < 6 or norm_compact(old)[-4:] != norm_compact(title)[-4:]
                        or not any(r.get("source_partition") == row.get("source_partition")
                                   and r.get("binding_verified") and canonical_official_url(r.get("url")) == url
                                   and exact_title_integrity_match(r["title"], title)
                                   and author in _author_credits(r.get("authors")) for r in rows)):
                    continue
            bound = dict(row, binding_verified=True, title=title, authors=[meta["fetched_author"]])
            # L1이 관측된 별칭을 또 다른 필명으로 색인했다면,
            # 서로 일치하는 두 공식 저자 표기만 이 URL의 별칭을 구분해 줄 수 있다.
            if alias == author or alias in _author_credits(product.get("authors")):
                continue
            updated = []
            for r in rows:
                if r is row:
                    updated.append(bound)
                elif (canonical_official_url(r.get("url")) == url
                      and r.get("source_partition") == row.get("source_partition")
                      and exact_title_integrity_match(r["title"], title)
                      and author in _author_credits(r.get("authors"))):
                    updated.append(dict(r, authors=[a for a in r["authors"] if norm_compact(a) != alias]))
                else:
                    updated.append(r)
            regrouped, _ = group_canonical_works(updated, pid, post_fields=fields)
            group = next((g for g in regrouped[:MAX_T1_CANDIDATES] if bound in g.rows), None)
            if not group or set(group.verified_urls) != links:
                continue
            new, groups, _ = evaluate_hybrid_decision(
                pid, fields, updated, llm_assessment={**answer, "selected_cid": group.cid},
                has_image=has_image, require_verified_url=True, title_token_df=title_token_df,
                official_catalog=self.official_catalog)
            if new.get("status") == "publish" and new.get("url") == url:
                new["verified_alias_listing"] = url
                return new, groups
        return None

    def _evaluate_candidates(
        self, pid: str, fields: Dict[str, str], rows: List[Dict[str, Any]],
        answer: Optional[Dict[str, Any]], has_image: bool,
    ) -> Tuple[Dict[str, Any], List[CanonicalWorkGroup]]:
        title_token_df = getattr(self.official_catalog, "title_token_df", None)
        if not callable(title_token_df):
            title_token_df = None
        decision, groups, chosen = evaluate_hybrid_decision(
            pid, fields, rows, llm_assessment=answer, has_image=has_image, require_verified_url=True,
            title_token_df=title_token_df, official_catalog=self.official_catalog,
        )
        if not answer:
            return decision, groups
        if chosen is None and decision.get("role_reason") == "existence_unverified":
            chosen = next((g for g in groups if g.cid == answer.get("selected_cid")), None)
        if chosen is None:
            return decision, groups
        if decision.get("role_reason") == "existence_unverified":
            recovered = self._verified_alias_listing(pid, fields, rows, chosen, answer, has_image, title_token_df)
            if recovered:
                return recovered
        url = decision.get("url")
        character_lookup = any(r.get("t2_character_clue") for r in chosen.rows)
        web_lookup = any(web_decoded_lead(r, fields) for r in chosen.rows)
        needs_page = [r for r in chosen.rows if canonical_official_url(r.get("url")) and
                       (r.get("t2_character_clue") or web_lookup or (self.official_catalog is not None
                       and r.get("source_partition") == "official_platform_snapshot"))]
        cited = official_urls_in_text("\n".join(fields.get(f) or "" for f in FIELDS))
        if len(cited) == 1 and any(canonical_official_url(r.get("url")) in cited for r in chosen.rows):
            if cited.isdisjoint(chosen.verified_urls + chosen.unverified_urls):
                return _reproject_decision(int(pid), fields, decision, final_title=chosen.title,
                                           verified_url=next(iter(cited)), blocked=True,
                                           block_reason="official_product_title_mismatch"), groups
        if len(cited) == 1 and any(canonical_official_url(r["url"]) in cited for r in needs_page):
            url = next(iter(cited))
        if url:
            needs_page = [r for r in needs_page if canonical_official_url(r.get("url")) == url]
            if not character_lookup and not web_lookup and decision.get("l1_binding_grounded") and decision.get("url") == url:
                return decision, groups
        ordered_urls = chosen.verified_urls + chosen.unverified_urls
        needs_page = [r for r in needs_page if canonical_official_url(r.get("url")) in ordered_urls]
        if not needs_page:
            if web_lookup:
                decision = _reproject_decision(int(pid), fields, decision, final_title=chosen.title, verified_url=url or "",
                                               blocked=True, block_reason="snapshot_page_unverified")
            return decision, groups
        row = min(needs_page, key=lambda r: ordered_urls.index(canonical_official_url(r["url"])))
        url = canonical_official_url(row["url"])
        original_url, original_platform = url, official_product_platform(url)
        offer = (self._offer_product(named_offer_platform(fields), chosen.title, url, chosen.authors)
                 if decision.get("authored_product_grounding") else None)
        if offer:
            # 행사로 언급된 판본이 T1 후보 목록에 없을 수 있다. 그 판본 자체의
            # URL을 검증한 뒤에만 선택한 작품이 존재한다는 근거로 쓴다.
            url = canonical_official_url(offer["url"])
            row = offer
        entry = (self._current_listing_page(url) if offer
                 else self.meta_cache.get_or_fetch(url, self.mcp, current_run=True) or {})
        expected_authors = row.get("authors", ()) if web_lookup else ()
        if offer:
            expected_authors = offer.get("authors") or chosen.authors
        issue = _snapshot_page_issue(row, url, entry, expected_authors=expected_authors)
        if issue:
            prefix = "platform_offer" if offer else "character_lookup" if character_lookup else "snapshot"
            decision = _reproject_decision(int(pid), fields, decision, final_title=chosen.title,
                                           verified_url=url, blocked=True, block_reason=f"{prefix}_{issue}")
            return decision, groups

        # 행을 검증하면 동점 묶음의 순서가 바뀔 수 있다. T1의 원래 작품 결속을 유지한다.
        verified = [dict(r, binding_verified=True) if r is row else r for r in rows]
        if offer:
            verified.append(dict(offer, binding_verified=True))
        regrouped, _ = group_canonical_works(verified, pid, post_fields=fields)
        if offer:
            bound = next((g for g in regrouped[:MAX_T1_CANDIDATES] if url in g.verified_urls
                          and any(r in g.rows for r in chosen.rows)), None)
        else:
            bound = next((g for g in regrouped[:MAX_T1_CANDIDATES] if g.group_key == chosen.group_key), None)
        if bound is None:
            decision = _reproject_decision(int(pid), fields, decision, final_title=chosen.title, verified_url=url,
                                           blocked=True, block_reason="official_product_binding_conflict")
            return decision, groups
        decision, groups, _ = evaluate_hybrid_decision(
            pid, fields, verified, llm_assessment={**answer, "selected_cid": bound.cid},
            has_image=has_image, require_verified_url=True,
            title_token_df=title_token_df, official_catalog=self.official_catalog,
        )
        if offer and canonical_official_url(decision.get("url")) == url and url != original_url:
            decision["platform_rebound_from"] = original_platform
            decision["offer_source_url"] = original_url
        return decision, groups

    def process_post(self, post: PostInput) -> PickvelOutputItemV2:
        with mcp_fetch_trace_context(run_id=self.orchestrator.run_id, post_id=str(post.post_id)):
            return self._process_post(post)

    def _process_post(self, post: PostInput) -> PickvelOutputItemV2:
        t0 = time.perf_counter()
        pid = int(post.post_id)
        pid_str = str(pid)
        fields, has_image = _extract_post_channels(post)
        image_read = self._read_inline_images(post, fields, pid)
        prompt_tokens = image_read.get("prompt_tokens", 0)
        completion_tokens = image_read.get("completion_tokens", 0)
        queries_issued = 0
        fetches_issued = 0
        t2_used = False
        t2_verified_urls = set()
        t2_receipt = {}
        stage_notes: list[str] = []
        diagnostics = {}
        reason_titles: Dict[str, str] = {}

        # 1. 로컬 카탈로그 검색(작품 상위 5개)
        self._emit_stage("expert_start", "Gatekeeper", pid, "hybrid-m3 catalog retrieval")
        cold_raw = self.catalog.search(fields, limit=15) if self.catalog is not None else []
        answer_url = direct_comment_answer_url(fields)
        if self.official_catalog is not None:
            snapshot = self.official_catalog.search(fields, limit=8)
            if answer_url:
                answers = [r for r in self.official_catalog.lookup_by_url(answer_url)
                           if canonical_official_url(r.get("url")) == answer_url
                           and r.get("source_partition") == "official_platform_snapshot"]
                if answers:
                    snapshot = answers + [r for r in snapshot if canonical_official_url(r.get("url")) != answer_url]
            cold_raw = [*cold_raw, *({**r, "binding_verified": False} for r in snapshot
                                    if r.get("source_partition") == "official_platform_snapshot")]
        cold_raw = self._product_title_evidence(cold_raw)
        cold_groups, _ = group_canonical_works(cold_raw, pid_str, post_fields=fields)
        _record_merge_trace(diagnostics, "initial", cold_groups)
        top_cold_groups = cold_groups[:MAX_T1_CANDIDATES]
        top_cold_rows = [r for g in top_cold_groups for r in g.rows]
        self._emit_stage("expert_done", "Gatekeeper", pid, f"candidates={len(top_cold_groups)}")

        # 2. Stage-1 구조화 판정기(M2.5)
        self._emit_stage("expert_start", "Decoder", pid, "hybrid-m3 T1 structured judge")
        t1_ans, u1 = self._t1_judge.assess(fields, top_cold_groups, allow_no_candidate_hint_call=True)
        reason_titles = {g.cid: g.title for g in top_cold_groups}
        prompt_tokens += u1["prompt_tokens"]
        completion_tokens += u1["completion_tokens"]
        dec, groups = self._evaluate_with_transcript(pid_str, fields, top_cold_rows, t1_ans, has_image)
        if (answer_url and dec["status"] != "publish"
                and not any(answer_url in g.verified_urls for g in top_cold_groups)):
            dec["disputed_url"] = answer_url
        self._emit_stage("expert_done", "Decoder", pid, f"t1_status={dec['status']}")

        # 3. 필요할 때만 실행하는 2단계 T2 웹 탐색(미해결 소설이거나 존재가 확인되지 않은 경우)
        trig_t2, t2_mode, t2_hint = False, "mcp_missing" if self.enable_t2 else "disabled", ""
        if self.enable_t2 and self.mcp is not None:
            trig_t2, t2_mode, t2_hint = should_trigger_t2(dec, t1_ans, top_cold_groups)
        try:
            diagnostics["initial_t1_t2_branch"] = _initial_t1_t2_branch(
                dec, t1_ans, len(top_cold_groups), trig_t2, t2_mode)
        except Exception as exc:
            diagnostics["initial_t1_t2_branch"] = dict(
                t1_status="unknown", t1_role=None, t1_reason="missing", t1_selected_cid=None,
                t1_answer_role=None, t1_negative_flags=0, hint_state="unknown",
                t2_triggered=trig_t2, t2_mode=t2_mode, initial_candidate_count=len(top_cold_groups))
            diagnostics["initial_t1_t2_branch_error"] = type(exc).__name__
        if trig_t2:
            self._emit_stage("expert_start", "Verifier", pid, f"t2:{t2_mode}:{t2_hint[:24]}")
            t2_res = run_t2_for_post(
                self.mcp,
                pid_str,
                t2_mode,
                t2_hint,
                top_cold_groups,
                catalog=self.catalog,
                official_catalog=self.official_catalog,
                post_fields=fields,
            )
            queries_issued += len(t2_res["queries"])
            t2_verified_urls.update(canonical_official_url(r.get("url")) for r in t2_res["verified_rows"]
                                    if r.get("source_partition") == "hybrid_m3_live_t2_verified"
                                    and r.get("match_type") == "t2_official_fetched_detail")
            fetches_issued += int(t2_res["fetches"])
            t2_receipt = {k: t2_res[k] for k in ("decoded_titles", "official_urls_found", "t2_degraded",
                                                   "t2_snapshot_hits", "competing_same_clue_titles")}
            decoded_leads = {r["url"]: r["t2_web_decode"] for r in t2_res["verified_rows"] + t2_res["snapshot_rows"]
                             if r.get("t2_web_decode")}
            if decoded_leads:
                t2_receipt["web_decoded_leads"] = decoded_leads
            # Wave 31 (U3): fetch·검색이 반환한 구조화된 사실을 receipt에 남긴다.
            if t2_res.get("fetched_meta"):
                t2_receipt["fetched_meta"] = t2_res["fetched_meta"]
            if t2_res.get("bridge_leads"):
                t2_receipt["bridge_leads"] = t2_res["bridge_leads"]
            stage_notes.append("t2_receipt=" + json.dumps(t2_receipt, ensure_ascii=False, separators=(",", ":")))
            vrows = t2_res["verified_rows"] + t2_res["snapshot_rows"] + t2_res["unverified_character_rows"]
            diagnostics["t2"] = []  # 합쳐진 행이 0개인 실행과 T2가 실행되지 않은 경우를 구분한다.
            diagnostics["t2_joined"] = len(vrows)
            if vrows:
                t2_used = True
                vrows = mark_decoded_phrase(vrows, top_cold_rows, fields, t2_hint, t2_res["decoded_titles"])
                combined = self._product_title_evidence(vrows + top_cold_rows)
                mg, _ = group_canonical_works(combined, pid_str, post_fields=fields)
                _record_merge_trace(diagnostics, "t2", mg)
                top_mg = mg[:MAX_T1_CANDIDATES]
                top_mr = [r for g in top_mg for r in g.rows]
                t2_ans, u2 = self._t1_judge.assess(fields, top_mg, allow_no_candidate_hint_call=False)
                reason_titles = {g.cid: g.title for g in top_mg}
                prompt_tokens += u2["prompt_tokens"]
                completion_tokens += u2["completion_tokens"]
                dec, groups = self._evaluate_with_transcript(pid_str, fields, top_mr, t2_ans, has_image)
                stage_notes.append(f"t2:{t2_mode}:hits={len(vrows)}")
            self._emit_stage("expert_done", "Verifier", pid, f"t2_status={dec['status']}")

        # 4. Upgrade 1: 공식 페이지 메타데이터 갱신과 결정론적 충돌 게이트
        final_dec = dec
        if dec.get("role_reason") == "headline_episode_work_tag_mismatch":
            stage_notes.append("u1_blocked:headline_episode_work_tag_mismatch")
        mentioned = []
        triggers = []
        u2_bypass = ""
        u2_override = ""
        uev_required = False
        uev_hint = ""
        parallel_issue = ""
        uev_u2_context: Optional[Dict[str, Any]] = None
        title_changed = False
        page_entry: Optional[Dict[str, Any]] = None
        effective_receipt: Optional[Dict[str, Any]] = None
        # T1이 이미 판매처 행사 상품으로 옮겼을 수 있다. 원래 출발점을 변경 가능한 결정과
        # 따로 보관해야 두 번째 전환(출발점으로 되돌아가는 경우 포함)이 드러난다.
        initial_url = canonical_official_url(final_dec.get("url"))
        source_url = canonical_official_url(final_dec.get("offer_source_url") or initial_url)
        source_title = final_dec.get("title") or ""
        changes = []

        def select_listing(raw_url, reason=""):
            # 사유가 비어 있지 않으면 판매처·판본 제안이다. 기존의 명시적 링크, 시간,
            # 작가 교정은 각자의 근거 조건을 유지한다.
            selected = canonical_official_url(raw_url)
            previous = changes[-1][0] if changes else source_url
            if selected != previous:
                if reason != "initial_binding":  # 근거는 _bind_selected_product가 이미 바꿨다
                    self._discard_product_evidence(final_dec)
                changes.append((selected, reason))
            return selected

        if final_dec.get("status") == "publish" and initial_url:
            select_listing(initial_url, "platform_offer")
            final_dec, page_entry = self._bind_selected_product(pid, fields, final_dec, stage_notes, diagnostics)
        bound_url = (final_dec.get("store_edition_rebound") or {}).get("url")
        if final_dec.get("status") == "publish":
            old_title = str(final_dec.get("title") or "")
            curl = select_listing(final_dec.get("url"), "initial_binding")
            if not curl:
                final_dec = _reproject_decision(pid, fields, final_dec, final_title=old_title, verified_url="",
                                                blocked=True, block_reason="unverified_url")
            else:
                display_title = clean_platform_title(old_title, curl)
                if display_title != old_title:
                    stage_notes.append(f"platform_title_cleaned:{old_title}->{display_title}")
                old_title = display_title
                platform, promo = platform_attribution(fields)
                authored_binding = final_dec.get("authored_product_grounding")
                target_store = platform if authored_binding and (promo or platform != official_product_platform(curl)
                                            or final_dec.get("platform_rebound_from")) else ""
                # 행사 문구나 읽기 절이 없어도, 다른 판매처에 도착했다고 밝히면 판본을 가리킨다.
                arrival_store = "" if platform else _realized_store_arrival(fields, final_dec, old_title)
                strict_offer = bool(not target_store and arrival_store and authored_binding
                                    and arrival_store != official_product_platform(curl))
                offer_store = arrival_store if strict_offer else target_store
                missing_l1 =(final_dec.get("l1_binding_grounded") and self.official_catalog is not None
                              and curl not in t2_verified_urls and not self.meta_cache.reference_verifies(curl, old_title)
                              and not self.official_catalog.lookup_by_url(curl))
                # Wave 38A: 글쓴이가 붙인 상품 주소가 글이 말하는 상품이다. 행사, 판매처 단서, 그래프 기본값으로는
                # 공개 대상을 다른 곳으로 옮기지 않으며, 같은 작품의 다른 상품은 이 주소로 바꾼다.
                # 아래 가드는 모두 그 결과 주소를 읽는다.
                if bound_url:
                    direct_url, direct_row, direct_page, direct_note = bound_url, None, page_entry, ""
                else:
                    direct_url, direct_row, direct_page, direct_note = self._authored_direct_listing(
                        fields, old_title, curl, final_dec)
                hold_direct = bool(direct_url and direct_url != curl and not self._uev_enabled)
                if direct_note:
                    stage_notes.append("direct_url_held:uev_required" if hold_direct else direct_note)
                pinned = bool(direct_url) and not (missing_l1 and direct_url == curl)
                hold_store_switch = False
                edition_issue = ""
                replacement = False
                if pinned:
                    offer = None
                    if direct_url != curl and not hold_direct:
                        final_dec["direct_url_preserved_from"] = curl
                        curl = select_listing(direct_url)
                        old_title, missing_l1 = clean_platform_title(direct_row["title"], direct_url), False
                        page_entry = direct_page
                    elif not bound_url:
                        page_entry = self.meta_cache.get_or_fetch(curl, self.mcp)
                elif missing_l1:
                    offer = self._replacement_product(fields, old_title, curl, final_dec.get("l1_authors")) if authored_binding else None
                    replacement = bool(offer)
                else:
                    offer = self._offer_product(offer_store, old_title, curl, final_dec.get("authors"),
                                                require_author_match=strict_offer)
                if not offer and not pinned:
                    page_entry = self.meta_cache.get_or_fetch(curl, self.mcp)
                    refreshed = refresh_verified_display_title(old_title, curl, page_entry)[0]
                    if refreshed != old_title and not missing_l1:
                        offer = self._offer_product(offer_store, refreshed, curl, final_dec.get("authors"),
                                                    require_author_match=strict_offer)
                if pinned:
                    pass
                elif offer:
                    previous_platform = final_dec.get("platform_rebound_from") or official_product_platform(curl)
                    curl = select_listing(offer["url"], "l1_replacement" if replacement else "platform_offer")
                    if replacement:
                        final_dec["l1_product_rebound"] = True
                        stage_notes.append(f"l1_product_rebound:{final_dec['url']}->{curl}")
                    else:
                        if strict_offer:
                            platform = arrival_store
                            stage_notes.append("platform_arrival_switch")
                        stage_notes.append(f"platform_offer_url:{platform}:{curl}")
                    page_entry = self._current_listing_page(curl)
                else:
                    # Wave 33 (U6): 글이 언급하면 같은 작품의 다른 공식 상품으로 바꾼다.
                    try:
                        u6_url, u6_page, u6_note = self._resolve_selected_listing(
                            fields, old_title, curl, final_dec, allow_graph=not missing_l1,
                            t2_pages=t2_receipt.get("fetched_meta"), t2_verified_urls=t2_verified_urls)
                    except Exception as exc:
                        u6_url, u6_page, u6_note = "", None, f"store_edition_rebound_held:{type(exc).__name__}"
                        edition_issue = "store_edition_rebound_page_unverified"
                    if u6_note:
                        stage_notes.append(u6_note)
                    if u6_url:
                        if u6_note.endswith("_url_resolved:current_platform_use"):
                            hold_store_switch = not (self._uev_enabled and callable(getattr(self._uev_verifier, "verify", None)))
                            if hold_store_switch:
                                stage_notes.append("store_cue_listing_held:uev_required")
                            else:
                                stage_notes.append(f"store_cue_listing:{official_product_platform(u6_url)}:{curl}->{u6_url}")
                                final_dec["store_cue_listing"] = {"from_url": curl}
                        if not hold_store_switch:
                            # L2·T2 판매처 단서에는 이미 독립된 필수 UEV 정책이 있다.
                            dedicated = u6_note in {"l2_url_resolved:current_platform_use", "t2_url_resolved:current_platform_use"}
                            reason = "" if dedicated else u6_note.rpartition(":")[2] or "u6_selection"
                            curl, page_entry = select_listing(u6_url, reason), u6_page
                            if reason == "current_platform_use":
                                page_entry = self._current_listing_page(curl)
                # 직접 링크, 행사, 그래프 선호는 저마다 시작 주소를 바꿀 수 있다.
                # 형식을 더 교정하기 전에 바뀐 상품부터 검사한다.
                if curl != initial_url and not bound_url:
                    check = self._product_binding(fields, old_title, curl, final_dec, page_entry)
                    if check.reason:
                        diagnostics["replacement_binding"] = check.receipt(curl)
                        edition_issue = self._binding_hold(check.reason)
                serial = None
                if not edition_issue and not bound_url:
                    serial, edition_issue = self._serial_edition(fields, old_title, curl, page_entry)
                if pinned and serial:
                    direct_conflict, reason, _ = self._selected_metadata_conflict(
                        fields, old_title, curl, page_entry, final_dec, pinned=curl == direct_url)
                    if direct_conflict:
                        serial, edition_issue = None, reason
                if serial:
                    previous_url = curl
                    curl = select_listing(serial["url"], "serial_edition")
                    old_title = serial["title"]
                    page_entry = self._current_listing_page(curl)
                    page_issue = _snapshot_page_issue(serial, curl, page_entry, expected_authors=serial["authors"])
                    live_title = (page_entry.get("metadata") or {}).get("verified_display_title") or ""
                    if page_issue or VOLUME_MARKER.search(live_title):
                        edition_issue = "edition_serial_vs_volume_mismatch"
                    else:
                        stage_notes.append(f"edition_serial_rebound:{previous_url}->{curl}")
                conflict, conflict_reason, temporal = self._selected_metadata_conflict(
                    fields, old_title, curl, page_entry, final_dec, pinned=pinned and curl == direct_url)
                if conflict_reason == "meta_post_predates_product" and temporal.get("switchable") and not hold_direct:
                    # Wave 39A: 글을 쓴 때에 선택한 상품이 없었다. 당시 있던 같은 작가의 같은 작품 상품을 대신
                    # 제안하고 반드시 검증기로 보낸다. 그런 상품이 없거나 글이 늦게 생긴 상품의 판매처를
                    # 언급하면 보류를 유지한다.
                    earlier, proof = self._pre_post_listing(fields, old_title, curl, final_dec)
                    if earlier is None and proof:
                        stage_notes.append(proof)
                    elif earlier is not None and not self._uev_enabled:
                        stage_notes.append("pre_post_listing_held:uev_required")
                    elif earlier is not None:
                        target = canonical_official_url(earlier["url"])
                        page = self.meta_cache.get_or_fetch(target, self.mcp, current_run=True) or {}
                        status = page.get("status")
                        if status == "verified":
                            usable = not _snapshot_page_issue(earlier, target, page, expected_authors=earlier.get("authors"))
                        else:
                            usable = not status or status == "fetch_error"
                        if usable:
                            stage_notes.append(f"pre_post_listing_switch:{proof}:{curl}->{target}")
                            final_dec["pre_post_listing"] = {"late_url": curl, "proof": proof}
                            curl = select_listing(target)
                            final_dec["authors"] = list(earlier.get("authors") or ())
                            old_title = clean_platform_title(earlier["title"], target)
                            page_entry = page if status == "verified" else None
                            conflict, conflict_reason, _ = self._selected_metadata_conflict(
                                fields, old_title, curl, page_entry, final_dec)
                if hold_direct:
                    conflict, conflict_reason = True, "direct_url_requires_uev"
                if conflict_reason == "meta_zero_episode_stub" and self._uev_enabled and not pinned:
                    # Wave 38A: 빈 상품은 계속 막는다. 글의 작가 단서가 가리키는 같은 제목의 회차 있는 상품을
                    # 대신 제안하고 반드시 검증기로 보낸다.
                    # 한 댓글 안의 줄바꿈은 보존하되 다른 화자의 댓글과는 잇지 않는다.
                    replies = [" ".join(r["text"].split()) for r in _comment_speaker_roles(post)]
                    stand_in, clue = self._zero_stub_alternative(
                        {**fields, "comments": "\n".join(replies)}, old_title, curl, final_dec)
                    if stand_in:
                        target = canonical_official_url(stand_in["url"])
                        page = self.meta_cache.get_or_fetch(target, self.mcp, current_run=True) or {}
                        status = page.get("status")
                        if status == "verified":
                            usable = not _snapshot_page_issue(stand_in, target, page, expected_authors=stand_in.get("authors"))
                        else:
                            usable = not status or status == "fetch_error"
                        if usable:
                            stage_notes.append(f"zero_stub_alternative:{clue}:{curl}->{target}")
                            final_dec["zero_stub_alternative"] = {"stub_url": curl, "clue": clue}
                            curl = select_listing(target)
                            final_dec["authors"] = list(stand_in.get("authors") or ())
                            old_title = clean_platform_title(stand_in["title"], target)
                            page_entry = page if status == "verified" else None
                            conflict, conflict_reason, _ = self._selected_metadata_conflict(
                                fields, old_title, curl, page_entry, final_dec)
                if not conflict and not pinned:
                    # Wave 40A: 글이 선택한 상품의 판매처에 작품이 아직 없다고 말한다.
                    # 글을 쓴 날까지 다른 곳에 있던 같은 작가의 같은 작품 상품을 대신 제안하고
                    # 반드시 검증기로 보낸다. 그런 상품이 없으면 글을 보류한다.
                    awaited = self._awaited_store_of_listing(fields, old_title, curl, final_dec, page_entry)
                    if awaited:
                        earlier, proof = self._pre_post_listing(fields, old_title, curl, final_dec, replacing_awaited=True)
                        usable, page = False, None
                        if earlier is not None and self._uev_enabled:
                            target = canonical_official_url(earlier["url"])
                            page = self.meta_cache.get_or_fetch(target, self.mcp, current_run=True) or {}
                            status = page.get("status")
                            if status == "verified":
                                usable = not _snapshot_page_issue(earlier, target, page, expected_authors=earlier.get("authors"))
                            else:
                                usable = not status or status == "fetch_error"
                        elif earlier is not None:
                            stage_notes.append("store_not_launched_listing_held:uev_required")
                        if usable:
                            stage_notes.append(f"store_not_launched_switch:{awaited}:{proof}:{curl}->{target}")
                            final_dec["store_not_launched_listing"] = {"awaited_store": awaited, "from_url": curl}
                            curl = select_listing(target)
                            final_dec["authors"] = list(earlier.get("authors") or ())
                            final_dec["official_product_authors"] = final_dec["authors"]
                            old_title = clean_platform_title(earlier["title"], target)
                            page_entry = page if page.get("status") == "verified" else None
                            conflict, conflict_reason, _ = self._selected_metadata_conflict(
                                fields, old_title, curl, page_entry, final_dec)
                        else:
                            stage_notes.append(f"store_not_launched:{awaited}")
                            conflict, conflict_reason = True, "explicit_store_not_yet_launched"
                if not conflict and not pinned:
                    # Wave 40A: 글이 작품의 작가로 밝힌 이름이 선택한 상품에 없다.
                    writer, listing = self._explicit_writer_conflict(fields, old_title, curl, final_dec, page_entry)
                    if writer:
                        usable, page = False, None
                        if listing is not None and self._uev_enabled:
                            target = canonical_official_url(listing["url"])
                            page = self.meta_cache.get_or_fetch(target, self.mcp, current_run=True) or {}
                            status = page.get("status")
                            if status == "verified":
                                usable = not _snapshot_page_issue(listing, target, page, expected_authors=listing.get("authors"))
                            else:
                                usable = not status or status == "fetch_error"
                        elif listing is not None:
                            stage_notes.append("explicit_author_listing_held:uev_required")
                        if usable:
                            stage_notes.append(f"explicit_author_listing_switch:{curl}->{target}")
                            final_dec["explicit_author_listing"] = {"from_url": curl}
                            curl = select_listing(target)
                            final_dec["authors"] = list(listing.get("authors") or ())
                            final_dec["official_product_authors"] = final_dec["authors"]
                            old_title = clean_platform_title(listing["title"], target)
                            page_entry = page if page.get("status") == "verified" else None
                            conflict, conflict_reason, _ = self._selected_metadata_conflict(
                                fields, old_title, curl, page_entry, final_dec)
                        else:
                            stage_notes.append("explicit_author_listing_mismatch")
                            conflict, conflict_reason = True, "explicit_author_mismatch_hold"
                # 위의 전환은 저마다 시점과 회차 수를 다시 확인한다. 최종 목적지에서도 두 제약을 함께
                # 맞추되, 또 다른 교체 제안을 재귀적으로 따라가지는 않는다.
                if not conflict and (final_dec.get("explicit_author_listing") or final_dec.get("store_not_launched_listing")):
                    if self._awaited_store_of_listing(fields, old_title, curl, final_dec, page_entry):
                        conflict, conflict_reason = True, "explicit_store_not_yet_launched"
                    elif self._explicit_writer_conflict(fields, old_title, curl, final_dec, page_entry)[0]:
                        conflict, conflict_reason = True, "explicit_author_mismatch_hold"
                if not conflict:
                    check = self._product_binding(fields, old_title, curl, final_dec, page_entry)
                    if check.reason:
                        diagnostics["replacement_binding"] = check.receipt(curl)
                        conflict, conflict_reason = True, self._binding_hold(check.reason)
                target, reason = changes[0] if changes else (source_url, "")
                if len(changes) > 1 or curl != target or (bound_url and bound_url != target):
                    conflict, conflict_reason = True, "store_edition_rebound_url_changed"
                elif reason:
                    if not self._uev_enabled or not callable(getattr(self._uev_verifier, "verify", None)):
                        conflict, conflict_reason = True, "store_edition_rebound_requires_uev"
                    elif not conflict and not edition_issue and not bound_url:
                        try:
                            issue = self._later_listing_issue(
                                fields, source_url, source_title, target, reason, check.request, page_entry, final_dec)
                        except Exception as exc:
                            stage_notes.append(f"store_edition_rebound_held:{type(exc).__name__}")
                            issue = "unverified_product"
                        if issue:
                            conflict, conflict_reason = True, "store_edition_rebound_" + issue
                        else:
                            stage_notes.append(f"store_edition_rebound:{reason}:{source_url}->{target}")
                    # 결정을 다시 투영하거나 검증기가 값을 바꿔도 URL은 따로 유지한다.
                    bound_url = target
                    final_dec["store_edition_rebound"] = {"from_url": source_url, "url": bound_url}
                if hold_store_switch:
                    conflict, conflict_reason = True, "store_cue_listing_requires_uev"
                if final_dec.get("verified_alias_listing") and final_dec["verified_alias_listing"] != curl:
                    conflict, conflict_reason = True, "verified_alias_listing_changed"
                existence = final_dec.get("first_existence") or {}
                if existence.get("official_url") == curl:
                    stage_notes.append("first_existence=" + json.dumps(existence, ensure_ascii=False, separators=(",", ":")))
                try:
                    u1_receipt = self.meta_cache.live_receipt(curl, page_entry)
                except Exception as exc:
                    if not changes and not bound_url:
                        raise
                    stage_notes.append(f"store_edition_rebound_held:{type(exc).__name__}")
                    u1_receipt = None
                if bound_url and (curl != bound_url or not self._receipt_matches_page(bound_url, u1_receipt, page_entry)):
                    if not conflict:
                        conflict, conflict_reason = True, "store_edition_rebound_receipt_missing"
                    u1_receipt = None
                if u1_receipt:
                    final_dec["u1_verified_receipt"] = dict(u1_receipt) if bound_url else u1_receipt
                    stage_notes.append("u1_verified_receipt=" + json.dumps(u1_receipt, ensure_ascii=False, separators=(",", ":")))
                effective_receipt = u1_receipt
                if not effective_receipt and (page_entry or {}).get("status") == "verified":
                    meta = (page_entry or {}).get("metadata") or {}
                    if meta.get("verified_display_title") and canonical_official_url(meta.get("official_url")) == curl:
                        effective_receipt = {
                            "verified_display_title": meta["verified_display_title"],
                            "author": meta.get("author"),
                            "official_url": curl,
                        }
                        if dates := verified_publication_dates(meta):
                            effective_receipt["first_published_at"], effective_receipt["first_published_source"] = min(dates)
                if edition_issue:
                    conflict, conflict_reason = True, edition_issue
                elif offer and not serial:
                    expected_authors = offer.get("authors") or final_dec.get("authors")
                    issue = _snapshot_page_issue(offer, curl, page_entry, expected_authors=expected_authors)
                    if issue:
                        conflict = True
                        conflict_reason = ("l1_replacement_" if replacement and not target_store else "platform_offer_") + issue
                products = []
                if not conflict:
                    proposed = refresh_verified_display_title(old_title, curl, page_entry)[0]
                    final_dec["t2_product_verified"] = curl in t2_verified_urls
                    if t2_receipt.get("decoded_titles"):
                        final_dec["t2_decoded_titles"] = list(t2_receipt["decoded_titles"])
                    self._check_l1_product_authors(final_dec, proposed, curl)
                    decoded_lead = final_dec.get("t2_web_decode")
                    absent_stores = _t2_decoded_store_conflict(
                        fields, proposed, curl, self.official_catalog, t2_receipt.get("official_urls_found"),
                    ) if decoded_lead else frozenset()
                    if absent_stores:
                        stage_notes.append("t2_decoded_store_conflict_detected")  # 감사 기록일 뿐 보류하지 않는다
                    if _nested_fiction_lead(decoded_lead) and _decode_is_sole_binding(fields, final_dec, proposed, curl):
                        # 글과 이 상품을 잇는 것이 검색 발췌뿐이고, 그 발췌는 단서를 상품의 이야기 속에
                        # 둔다. 상품 이름을 가리키는 것이 아니다.
                        identity_issue = "t2_nested_fiction_clue"
                    elif (decoded_lead and _decode_is_sole_binding(fields, final_dec, proposed, curl)
                          and any(_nested_fiction_lead(lead) for lead in final_dec.get("t2_bridge_leads") or ())):
                        # Wave 31B: 주 발췌와 모순되는 보조 발췌도 함께 읽는다.
                        identity_issue = "t2_nested_fiction_clue"
                    else:
                        identity_issue = self._product_identity_guard(fields, final_dec, proposed, curl, page_entry,
                                                                      t2_verified_urls, has_image=has_image)
                    if final_dec.get("official_product_unverified"):
                        proof = "u1_detail" if final_dec.get("product_corroborated") else "missing"
                        stage_notes.append(f"product_verification={proof}:{curl}")
                    if final_dec.get("out_of_reach_competitors"):
                        stage_notes.append("u1_competitors_out_of_reach=" + "|".join(final_dec["out_of_reach_competitors"]))
                    if not identity_issue:
                        mentioned = self._author_named_works(fields, final_dec, groups)
                        if len(mentioned) >= 2:
                            final_dec["author_named_works"] = mentioned
                        identity_issue = _authored_scope_issue(
                            fields, final_dec, proposed, curl, mentioned, official_catalog=self.official_catalog,
                        )
                        if (identity_issue == "weak_l2_fts_common_word"
                                and self._fts_episode_context(fields, final_dec, proposed, curl, groups)):
                            final_dec["fts_episode_context"] = True
                            identity_issue = ""
                        if not identity_issue:
                            identity_issue = self._authored_product_focus(
                                fields, final_dec, proposed, curl, groups, mentioned, has_image=has_image
                            )
                        if not identity_issue:
                            products = self.official_catalog.lookup_by_url(curl) if self.official_catalog else []
                            identity_issue = self._structural_focus_issue(fields, final_dec, proposed, products)
                            if identity_issue == "parallel_work_evaluation":
                                # 기존 U2 비교 판정을 유지한다. bypass하거나 승인해도
                                # UEV·직접 공개 전에 같은 거부 조건을 거친다.
                                parallel_issue, identity_issue = identity_issue, ""
                            identity_issue = identity_issue or self._weak_grounding_issue(fields, final_dec, proposed, curl, products)
                            identity_issue = identity_issue or self._publication_path_issue(fields, final_dec, proposed, curl, page_entry, products)
                            identity_issue = identity_issue or self._unanchored_minor_product(fields, final_dec, proposed, curl, products)
                            identity_issue = identity_issue or self._unsupported_product(
                                fields, final_dec, proposed, curl, page_entry, products, t2_receipt)
                            identity_issue = identity_issue or self._uncatalogued_without_metadata(
                                fields, final_dec, proposed, curl, page_entry, t2_receipt)
                            sequel_lookup = getattr(self.official_catalog, "sequel_titles", None)
                            if sequel_lookup and re.search(r"시즌\s*2|(?<!\d)2\s*부", "\n".join(fields.get(ch) or "" for ch in FIELDS)):
                                authors = [a for p in products for a in p.get("authors") or ()]
                                sequels = sequel_lookup(proposed, authors, curl)
                                if sequels:
                                    final_dec["sequel_products"] = sequels
                    if identity_issue:
                        conflict, conflict_reason = True, identity_issue
                if conflict:
                    stage_notes.append(f"u1_blocked:{conflict_reason}")
                    final_dec = _reproject_decision(
                        pid,
                        fields,
                        final_dec,
                        final_title=old_title,
                        verified_url=curl,
                        blocked=True,
                        block_reason=conflict_reason,
                    )
                else:
                    if offer and platform and previous_platform != platform:
                        stage_notes.append(f"platform_rebound:{previous_platform}->{platform}")
                    refreshed_title, title_changed, _ = refresh_verified_display_title(old_title, curl, page_entry)
                    if title_changed:
                        stage_notes.append(f"u1_refreshed:{old_title}->{refreshed_title}")
                    display = restore_snapshot_display_title(refreshed_title, curl, products)
                    if (display.endswith(" [독점]") and self._receipt_matches_page(curl, u1_receipt, page_entry)):
                        display = _series_display_title(
                            display, curl, u1_receipt, products, self.work_entity_graph,
                            decision=final_dec, metadata=page_entry.get("metadata"),
                        )
                    if display != refreshed_title:
                        stage_notes.append(f"official_display_title_restored:{refreshed_title}->{display}")
                    final_dec = _reproject_decision(
                        pid,
                        fields,
                        final_dec,
                        final_title=display,
                        verified_url=curl,
                        blocked=False,
                        block_reason="",
                    )

                    # 5. 위험 단서가 있는 후보는 U2의 긍정 확인이 필요하다.
                    if final_dec.get("status") == "publish":
                        triggers = _image_aware_triggers(
                            fields, final_dec, refreshed_title,
                            lambda view: check_adversarial_triggers(
                                view,
                                final_dec,
                                t2_used=t2_used,
                                final_title=refreshed_title,
                                title_changed=title_changed,
                                has_image=has_image,
                                lookup_character=getattr(self.catalog, "lookup_character", None),
                            ))
                        if final_dec.get("answered_bracket_subtitle_no_tag") and "answered_bracket_subtitle_no_tag" not in triggers:
                            triggers = [*triggers, "answered_bracket_subtitle_no_tag"]
                        mandatory = final_dec.get("l1_binding_grounded") or bool(set(triggers) - {"title_refreshed", "ocr_only_grounding"})
                        if "single_entity_only" in triggers and _single_entity_quote_mismatch(
                            fields, final_dec, refreshed_title, curl, has_image=has_image,
                        ):
                            stage_notes.append("u1_blocked:uncorroborated_single_character_quote_mismatch")
                            final_dec = _reproject_decision(
                                pid,
                                fields,
                                final_dec,
                                final_title=refreshed_title,
                                verified_url=curl,
                                blocked=True,
                                block_reason="uncorroborated_single_character_quote_mismatch",
                            )
                        elif _reserved_alias_wordstart_conflict(
                            fields, final_dec, final_dec.get("title") or refreshed_title, curl, self.official_catalog,
                            self.catalog, u1_receipt=effective_receipt,
                        ):
                            stage_notes.append("u1_blocked:reserved_alias_wordstart_conflict")
                            final_dec = _reproject_decision(
                                pid,
                                fields,
                                final_dec,
                                final_title=refreshed_title,
                                verified_url=curl,
                                blocked=True,
                                block_reason="reserved_alias_wordstart_conflict",
                            )
                        elif self._uev_enabled and triggers and (self.enable_adversarial or mandatory):
                            # Wave 32 (U4): U2의 질문은 아래 통합 검증기가 답한다.
                            stage_notes.append(f"u2_triggers={','.join(triggers)}")
                            if final_dec.get("official_product_unverified") and not final_dec.get("product_corroborated"):
                                stage_notes.append("u2_blocked:official_product_unverified")
                                final_dec = _reproject_decision(
                                    pid,
                                    fields,
                                    final_dec,
                                    final_title=refreshed_title,
                                    verified_url=curl,
                                    blocked=True,
                                    block_reason="official_product_unverified",
                                )
                            else:
                                uev_required = True
                                uev_hint = u2_bypass_reason(fields, final_dec, refreshed_title, triggers)
                                uev_u2_context = {"catalog_title": old_title, "final_title": refreshed_title,
                                                  "title_changed": title_changed, "official_url": curl}
                        elif triggers and (self.enable_adversarial or mandatory):
                            u2_bypass = u2_bypass_reason(fields, final_dec, refreshed_title, triggers)
                            if u2_bypass:
                                stage_notes.append(f"u2_triggers={','.join(triggers)}")
                                stage_notes.append(f"u2_bypassed:{u2_bypass}")
                                final_dec["u2_bypassed"] = u2_bypass
                            else:
                                stage_notes.append(f"u2_triggers={','.join(triggers)}")
                                final_dec["cited_products"] = self._cited_products(fields, curl)
                                self._emit_stage("expert_start", "Critic", pid, f"adv:{','.join(triggers)}")
                                adv_ans, u3 = self._adv_verifier.verify(
                                    fields,
                                    final_title=refreshed_title,
                                    catalog_title=old_title,
                                    title_changed=title_changed,
                                    official_url=curl,
                                    page_entry=page_entry,
                                    decision=final_dec,
                                    triggers=triggers,
                                )
                                prompt_tokens += u3["prompt_tokens"]
                                completion_tokens += u3["completion_tokens"]
                                uncorroborated = final_dec.get("official_product_unverified") and not final_dec.get("product_corroborated")
                                if uncorroborated or not confirms_publish(adv_ans):
                                    cat = str(adv_ans.get("mismatch_category") or "unknown")
                                    if uncorroborated:
                                        cat = "official_product_unverified"
                                        stage_notes.append(f"unverified_product_u2_confirmed={confirms_publish(adv_ans)}")
                                    stage_notes.append(f"u2_blocked:{cat}")
                                    override = (
                                        ""
                                        if uncorroborated
                                        else _u2_rejection_focus_override_reason(
                                            fields,
                                            final_dec,
                                            refreshed_title,
                                            triggers,
                                            adv_ans,
                                            groups,
                                            u1_receipt=effective_receipt,
                                        )
                                    )
                                    if override:
                                        u2_override = override
                                        final_dec["u2_rejected_sent_to_focus"] = override
                                        stage_notes.append(f"u2_rejected_sent_to_focus:{override}")
                                    else:
                                        final_dec = _reproject_decision(
                                            pid,
                                            fields,
                                            final_dec,
                                            final_title=refreshed_title,
                                            verified_url=curl,
                                            blocked=True,
                                            block_reason=cat if uncorroborated else f"adv_falsified:{cat}",
                                        )
                                else:
                                    final_dec["u2_confirmed"] = True
                                    stage_notes.append(f"u2_confirmed:{','.join(triggers)}")
                                self._emit_stage("expert_done", "Critic", pid, f"adv_confirmed={confirms_publish(adv_ans)}")

        if parallel_issue and final_dec.get("status") == "publish":
            stage_notes.append("subject_focus_blocked:" + parallel_issue)
            final_dec = _reproject_decision(pid, fields, final_dec, final_title=final_dec["title"],
                                            verified_url=final_dec["url"], blocked=True, block_reason=parallel_issue)

        # T2가 찾은 상품은 이 글을 위해 웹에서 읽은 것이므로 제목 단어가 흩어져 있는 것이 자연스럽다.
        if final_dec.get("status") == "publish" and not t2_used and _non_collocated_weak_word_overlap(
            fields, final_dec, final_dec["title"], final_dec.get("url") or "", self.official_catalog,
            u1_receipt=effective_receipt,
        ):
            stage_notes.append("subject_focus_blocked:non_collocated_weak_word_overlap")
            final_dec = _reproject_decision(
                pid, fields, final_dec, final_title=final_dec["title"], verified_url=final_dec["url"],
                blocked=True, block_reason="subject_focus_rejected:non_collocated_weak_word_overlap")

        if final_dec.get("status") == "publish":
            title = final_dec["title"]
            if _edition_ambiguous(fields, title, final_dec.get("url") or "", self.official_catalog):
                stage_notes.append("edition_ambiguous")  # 감사용으로 기록하며 글을 보류하지 않는다
            proposed_url = final_dec["url"]
            # 통합 모드이거나 U2를 건너뛴 경우에도 검증기에 들어가기 전에 결속한다.
            if (self._uev_enabled and not has_image and not mentioned and "official_snapshot_fts" in triggers
                    and _instalment_illustrator(fields, title, proposed_url, final_dec.get("u1_verified_receipt"))):
                final_dec["instalment_illustrator"] = proposed_url
            switch = "store_edition_rebound" if bound_url else next(
                (flag for flag in _UEV_BOUND_DECISIONS if final_dec.get(flag)),
                "listing_replacement" if changes else "")
            if switch:
                final_dec.pop("uev_confirmed", None)
                final_dec.pop("uev_approved_url", None)
            if switch and ((changes and proposed_url != changes[0][0])
                           or not (self._uev_enabled and callable(getattr(self._uev_verifier, "verify", None)))):
                final_dec = _reproject_decision(pid, fields, final_dec, final_title=title, verified_url=proposed_url,
                                                blocked=True, block_reason=f"{switch}_requires_uev")
            elif self._uev_enabled:
                # Wave 32 (U4): 통합 호출 한 번이 U2와 SubjectFocus 검사를 대신한다.
                try:
                    verified_dec, uev_usage = self._unified_evidence_check(
                        pid, fields, final_dec, u2_triggers=triggers, u2_required=uev_required, u2_bypass_hint=uev_hint,
                        mentioned=mentioned, page_entry=page_entry, t2_receipt=t2_receipt, has_image=has_image,
                        stage_notes=stage_notes, u2_context=uev_u2_context,
                    )
                    if not isinstance(verified_dec, dict) or not verified_dec.get("status"):
                        raise ValueError("missing verifier decision")
                    prompt_tokens += uev_usage["prompt_tokens"]
                    completion_tokens += uev_usage["completion_tokens"]
                    final_dec = verified_dec
                except Exception as exc:
                    if not switch:
                        raise
                    stage_notes.append(f"{switch}_held:{type(exc).__name__}")
                    final_dec = _reproject_decision(pid, fields, final_dec, final_title=title, verified_url=proposed_url,
                                                    blocked=True, block_reason=f"{switch}_requires_uev")
                if (switch and final_dec.get("status") == "publish" and
                        (final_dec.get("uev_confirmed") is not True or final_dec.get("uev_approved_url") != proposed_url
                         or final_dec.get("url") != proposed_url)):
                    final_dec = _reproject_decision(pid, fields, final_dec, final_title=title, verified_url=proposed_url,
                                                    blocked=True, block_reason=f"{switch}_requires_uev")
            elif _COMMUNITY_OR_IMAGE_CUE_RE.search(
                    "\n".join(str(fields.get(k) or "") for k in ("title", "body", "comments"))):
                stage_notes.append("community_meta_or_image_cue_held:uev_required")
                final_dec = _reproject_decision(pid, fields, final_dec, final_title=title, verified_url=final_dec["url"],
                                                blocked=True, block_reason="community_meta_or_image_cue_requires_uev")

        if not self._uev_enabled and final_dec.get("status") == "publish":
            title = final_dec["title"]
            sf_u2_triggers = () if u2_bypass.startswith("headline_surface_") else triggers
            sf_dec = {**final_dec, "author_named_works": mentioned}
            sf_official_meta = _verified_sf_official_metadata(page_entry, final_dec.get("url") or "")
            if sf_official_meta:
                sf_dec["official_metadata"] = sf_official_meta
            rival_authors_map, series_rivals = self._collect_sf_rival_context(fields, sf_dec, title)
            if rival_authors_map:
                sf_dec["rival_authors_map"] = rival_authors_map
            if series_rivals:
                sf_dec["series_subtitle_rivals"] = series_rivals
                stage_notes.append("series_subtitle_homonym_detected")
            focus_triggers = _image_aware_triggers(
                fields, sf_dec, title,
                lambda view: check_subject_focus_triggers(
                    view, sf_dec, title, u2_triggers=sf_u2_triggers, has_image=has_image,
                ))
            if u2_bypass and "u2_bypassed_focus_check" not in focus_triggers:
                if u2_bypass.startswith("headline_surface_") or not (
                        {"body_only_alias_no_reading_relation", "body_yardstick_only"} & set(focus_triggers)):
                    focus_triggers.append("u2_bypassed_focus_check")
            if u2_override and "u2_rejected_focus_override" not in focus_triggers:
                focus_triggers.append("u2_rejected_focus_override")
            mandatory_focus = {"t2_web_decoded_alias", "sequel_products", "t2_similar_title_rivals",
                               "title_author_homonym_collision", "single_character_image_dependent",
                               "comment_title_initials_request", "u2_confirmed_focus_check", "l1_direct_no_story_anchor",
                               "image_caption_alias_focus", "body_only_alias_no_reading_relation",
                               "body_yardstick_only",
                               "u2_bypassed_focus_check", "u2_rejected_focus_override",
                               "derivative_merch_no_story_anchor", "proposed_work_excluded_request",
                               "inspiration_no_story_anchor",
                               "comment_example_without_title_request", "unverified_product_weak_grounding",
                               "likeness_predicate_not_subject", "co_mention_exemplar_no_headline",
                               "platform_outage_no_story_anchor", "fandom_event_headline",
                               "term_origin_question", "headline_surface_compared",
                               "single_character_sole_grounding",
                               "weak_suffix_match", "t2_meta_bridge", "body_alias_story_evidence"}
            if focus_triggers and (self.enable_adversarial or mandatory_focus.intersection(focus_triggers)):
                detail = ",".join(focus_triggers)
                stage_notes.append(f"subject_focus_triggers={detail}")
                self._emit_stage("expert_start", "SubjectFocusVerifier", pid, detail)
                # 여기서는 여러 작품 U2 트리거가 없어도 언급된 다른 작품 하나가 의미가 있다.
                answer, usage = self._subject_focus_verifier.verify(
                    fields, sf_dec, title, triggers=focus_triggers, has_image=has_image,
                )
                prompt_tokens += usage["prompt_tokens"]
                completion_tokens += usage["completion_tokens"]
                if isinstance(answer, dict) and "target_kind" in answer:
                    stage_notes.append(f"subject_focus_kind={answer['target_kind']},other={answer.get('other_work', '')}")
                if confirms_subject_focus(answer):
                    outcome = "subject_focus_confirmed"
                else:
                    cls = answer["main_subject_class"]
                    outcome = f"subject_focus_blocked:{cls}"
                    final_dec = _reproject_decision(
                        pid, fields, final_dec, final_title=title, verified_url=final_dec["url"],
                        blocked=True, block_reason=f"subject_focus_rejected:{cls}")
                stage_notes.append(outcome)
                self._emit_stage("expert_done", "SubjectFocusVerifier", pid, outcome)

        binding_action = None
        tier_product = None
        if final_dec.get("status") == "publish":
            url, title = final_dec["url"], final_dec["title"]
            check = self._product_binding(fields, title, url, final_dec, page_entry)
            binding_action = check.action
            issue = self._binding_hold(check.reason)
            if bound_url and (url != bound_url or not self._uev_enabled
                              or not u1_receipt or final_dec.get("u1_verified_receipt") != u1_receipt
                              or final_dec.get("uev_confirmed") is not True
                              or final_dec.get("uev_approved_url") != bound_url):
                issue = "store_edition_rebound_requires_uev"
            if issue:
                diagnostics["final_binding"] = check.receipt(url)
                stage_notes.append("u1_blocked:" + issue)
                final_dec = _reproject_decision(pid, fields, final_dec, final_title=title, verified_url=url,
                                                blocked=True, block_reason=issue)
        if final_dec.get("status") == "publish":
            url, title = final_dec["url"], final_dec["title"]
            rows = self.official_catalog.lookup_by_url(url) if self.official_catalog else []
            tier_product = next((r for r in rows if r.get("url") == url), None)
            if not any(product_publication_day(r) for r in rows if canonical_official_url(r.get("url")) == url):
                receipt = self._first_publication_receipt(url, title, fetch=True)
                if receipt and (published_day := product_publication_day(receipt)):
                    stage_notes.append("u1_first_published=" + json.dumps(receipt, ensure_ascii=False, separators=(",", ":")))
                    written = publication_day(fields.get("post_day") or fields.get("post_date"))
                    if written and published_day > written:
                        stage_notes.append("u1_blocked:meta_post_predates_product")
                        final_dec = _reproject_decision(pid, fields, final_dec, final_title=title, verified_url=url,
                                                        blocked=True, block_reason="meta_post_predates_product")

        if final_dec.get("status") == "publish" and self.product_alignment_mode == "llm":
            platform = ""
            try:
                platform = official_product_platform(final_dec["url"])
                speakers = _comment_speaker_roles(post)
                if has_product_alignment_signal(fields.get("title"), fields.get("body"), speakers):
                    products = known_work_products(self.work_entity_graph, self.official_catalog, final_dec["url"])
                    products[0]["title"] = final_dec["title"]
                    bound = dict(products[0], platform=platform)
                    bound["official_title"] = bound.pop("title")
                    bound["edition_format"] = ((tier_product or {}).get("edition_format")
                                               or final_dec.get("edition_format") or bound["edition_format"])
                    answer, usage = self._product_alignment.verify(
                        fields, comments=speakers, bound_product=bound, products=products)
                    prompt_tokens += usage["prompt_tokens"]
                    completion_tokens += usage["completion_tokens"]
                    if not answer["valid"]:
                        diagnostics["product_defer_error"] = answer["error"]
                    stage_notes.extend(alignment_notes(answer, platform))
            except Exception as exc:
                diagnostics["product_defer_error"] = type(exc).__name__
                stage_notes.extend(alignment_notes(invalid_alignment(type(exc).__name__), platform))
        elif final_dec.get("status") == "publish" and self.product_alignment_mode == "legacy":
            try:
                if note := _product_defer_note(fields, post, final_dec["title"], final_dec["url"], final_dec,
                                                edition_format=(tier_product or {}).get("edition_format")):
                    stage_notes.append(note)
            except Exception as exc:
                diagnostics["product_defer_error"] = type(exc).__name__
        if final_dec.get("status") != "publish":
            visible = [g.title for g in groups[:MAX_T1_CANDIDATES] if g.verified_urls or g.unverified_urls]
            try:
                diagnostics.update(_observe_unresolved(self.catalog, self.official_catalog, fields,
                                                       _comment_speaker_roles(post), visible, t2_receipt))
            except Exception as exc:
                # 스냅샷이 오래됐거나 쓸 수 없어도 관찰 때문에 결정이 실패하거나 바뀌면 안 된다.
                diagnostics["observer_error"] = type(exc).__name__

        def record_tokens() -> SimpleNamespace:
            return SimpleNamespace(
                post_id=pid,
                token_usage={
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                },
            )

        self.orchestrator._last_ctx = record_tokens()
        output = self._to_output_item(
            pid=pid, post=post, fields=fields, image_read=image_read,
            created_at=fields.get("post_day"),
            binding_action=binding_action,
            tier_product=tier_product,
            page_entry=page_entry,
            decision=final_dec,
            groups=groups,
            queries_issued=queries_issued,
            fetches_issued=fetches_issued,
            stage_notes=stage_notes,
            t2_receipt={**t2_receipt, "retrieval_diagnostics": diagnostics},
            elapsed_s=round(time.perf_counter() - t0, 4),
            reason_titles=reason_titles,
        )
        enrichment_usage = self._enrich_published(
            output, fields, final_dec, stage_notes, image_read.get("catalog"), pid)
        prompt_tokens += enrichment_usage["prompt_tokens"]
        completion_tokens += enrichment_usage["completion_tokens"]
        self.orchestrator._last_ctx = record_tokens()
        return output

    # --- Wave 33 (U6): 작품 엔터티 그래프 ---

    @staticmethod
    def _used_store(fields, title, decision):
        authored = "\n".join(fields.get(k) or "" for k in ("title", "body"))
        # 등록된 제목 안의 판매처 단어는 판매처를 가리키지 않는다.
        search = authored
        names = {title, *(decision.get("product_aliases") or ()), *(decision.get("aliases") or ()),
                 *(decision.get("l1_observed_alias_forms") or ())}
        for name in sorted((n for n in names if n), key=len, reverse=True):
            compact = "".join(name.split())
            if len(compact) >= 2:
                search = re.sub(r"[^\S\n]*".join(map(re.escape, compact)), " ", search, flags=re.I)
            else:
                search = search.replace(name, " ")
        # 과거·가정·경쟁 판매처를 제외하는 current_use_platform의 규칙을 유지한다.
        search = re.sub(r"((?:에서(?:도|만)?|로)\s*)(?:(?:이미|벌써|방금|오늘|어제|드디어)\s*)*"
                        r"(?:(?:유료|소장|대여)(?:으로|로)?\s*)?(?=결제|구매)", r"\1", search)
        store = current_use_platform(search)
        if store:
            payment_clauses = [clause for clause in re.split(r"[.!?。！？,，;\n]", search)
                               if re.search(r"구매|결제|소장|대여", clause) and PLATFORM_MENTION_RE.search(clause)]
            if payment_clauses and all(_DISTRIBUTION_UNREALIZED.search(clause) for clause in payment_clauses):
                store = ""
        store = store or _distribution_store(search)
        if not store:
            # Wave 39A: 한 판매처에서의 작품 성적을 전하면 그 판매처의 상품을 가리킨다.
            store = store_reception_platform(authored, [title, edition_text(title), decision.get("matched_surface"),
                                                        *(decision.get("product_aliases") or ()),
                                                        *(decision.get("aliases") or ()),
                                                        *(decision.get("l1_observed_alias_forms") or ())])
            if store and any(m.get("channel") in {"title", "body"} and m.get("title")
                             and work_title_key(m["title"]) != work_title_key(title)
                             for m in decision.get("other_grounded_work_mentions") or ()):
                return ""
            return store
        if store:
            others = [m.get("title") for m in decision.get("other_grounded_work_mentions") or ()
                      if m.get("channel") in {"title", "body"} and m.get("title")
                      and work_title_key(m["title"]) != work_title_key(title)]
            if others and not names_purchase_target(authored, title, decision.get("product_aliases") or (), store, others):
                return ""
        return store

    def _resolve_selected_listing(self, fields, title, url, decision, *, allow_graph=True, t2_pages=None,
                                  t2_verified_urls=()):
        resolved = self._u6_resolve_listing(fields, title, url, decision) if allow_graph else ("", None, "")
        store = self._current_target_store(fields, title, decision)
        if not store or store == official_product_platform(resolved[0] or url) or not self.official_catalog:
            return resolved
        if store == official_product_platform(url):
            return "", None, "u6_url_kept:current_platform_use"
        row = self._offer_product(store, title, url, decision.get("authors"), require_author_match=True)
        if (row and (row.get("chapter_count") or 0) > 0
                and edition_and_title(row["title"])[0] == edition_and_title(title)[0]):
            page = self.meta_cache.get_or_fetch(row["url"])
            if not page or not _snapshot_page_issue(row, row["url"], page, expected_authors=row["authors"]):
                return row["url"], page, "l2_url_resolved:current_platform_use"
        # Wave 39A: 스냅샷에는 그 판매처의 작품이 없지만, 이번 실행에서 T2가 그곳의 페이지를 가져와
        # 같은 제목과 공통 저자 표기로 검증했다.
        own = _author_credits(a for r in self.official_catalog.lookup_by_url(url)
                              if canonical_official_url(r.get("url")) == url for a in r.get("authors") or ())
        own = own or _author_credits(decision.get("authors"))
        found = []
        for raw, meta in (t2_pages or {}).items():
            target = canonical_official_url(raw)
            if (target and target != url and target in t2_verified_urls and isinstance(meta, dict)
                    and official_product_platform(target) == store
                    and work_title_key(str(meta.get("fetched_title") or "")) == work_title_key(title)
                    and edition_and_title(str(meta.get("fetched_title") or ""))[0] == edition_and_title(title)[0]
                    and own.keys() & _author_credits(re.split(r"[,/;&·]", str(meta.get("fetched_author") or ""))).keys()):
                found.append(target)
        if len(found) == 1:
            page = self.meta_cache.get_or_fetch(found[0], self.mcp, current_run=True) or {}
            meta = page.get("metadata") or {}
            if (page.get("status") == "verified" and canonical_official_url(meta.get("official_url")) == found[0]
                    and snapshot_matches_live_title(title, meta.get("verified_display_title") or "", found[0])):
                return found[0], page, "t2_url_resolved:current_platform_use"
        return resolved

    def _first_publication_receipt(self, url, title, *, fetch):
        """선택한 작품과 판본의 날짜를 공식 페이지에서 읽는다. 캐시를 먼저 본다."""
        reader = getattr(self.meta_cache, "first_published", None)
        return reader(url, self.mcp if fetch else None, expected_title=title) if reader and title else {}

    def _structural_focus_issue(self, fields, decision, title, products):
        header, body = (fields.get(k) or "" for k in ("title", "body"))
        authored = header + "\n" + body
        if merch_without_story(fields, decision, title):
            return "derivative_merch_no_story_anchor"
        names = set(_registered_non_person_work_surfaces(decision, title))
        authors = {norm_compact(a) for a in decision.get("authors") or ()}
        new_work = r"(?:신작|차기작|후속작)"
        for m in re.finditer(r"(\w+?)\s*(?:(작가(?:님)?(?:의)?)\s*)?" + new_work, authored):
            previous = norm_compact(m[1])
            if previous in authors:
                continue
            parts = re.findall(r"[가-힣a-z0-9]+", title.casefold())
            contracted = (any(parts[0].startswith(previous[:i]) and any(p.startswith(previous[i:]) for p in parts[1:])
                              for i in range(2, len(previous)-1)) if parts else False)
            prefix = authored[:m.end(1)]
            named_prior = previous in names or any(match.end() == len(prefix) for pat in _surface_patterns(names)
                                                   for match in pat.finditer(prefix))
            # '작가' 표현이 없으면 '신작' 앞의 장르나 시리즈가 선택한 작품 자체를
            # 설명할 수 있다. 제목에 따로 언급된 주어가 있어야 한다.
            separate = (m.start() > len(header) and re.match(r"^\s*\w{2,}\s+(?:볼만|재밌|읽을)", header)
                        and not any(surface_spans(header, {name}) for name in names))
            if (m[2] or separate) and (named_prior or contracted):
                return "prior_work_in_new_release"
        # 글쓴이가 신작이라고 표시한 뒤 다른 제목을 명시하면 그것이 별도 대상이다.
        other = _other_work_surfaces(decision, title, tuple(names))
        if any(re.search(new_work + r"""\s*[〈《「'"]?\s*""" + re.escape(n), authored)
               for n in other):
            return "prior_work_in_new_release"
        quoted_new = re.search(r"""(\w+?)(?:\s*작가(?:님)?)?(?:의)?\s*""" + new_work +
                               r"""\s*[〈《「"']([^〉》」"'\n]+)[〉》」"']""", authored)
        if quoted_new and norm_compact(quoted_new[1]) in authors and norm_compact(quoted_new[2]) not in names:
            return "prior_work_in_new_release"

        def works(operand):
            key = norm_compact(operand)
            owners = {work_title_key(title)} if key in names else set()
            owners.update(work_title_key(m["title"]) for m in decision.get("other_grounded_work_mentions") or ()
                          if m.get("title") and key in {norm_compact(m.get("surface")), norm_compact(m["title"])})
            lookup = getattr(self.catalog, "author_work_mentions", None)
            if lookup:
                owners.update(work_title_key(t) for t in lookup({"title": operand}))
            return owners

        # 함께 묶어 물은 대상만 센다. 리뷰의 다른 곳에 나온 작품은 세지 않는다.
        question = re.match(r"^\s*(.+?)\s*(?:둘\s*다|각각|둘\s*중|중에?|모두)?\s*"
                            r"(?:재밌|재미있|볼만|뭐\s*부터|뭐가\s*더|어느\s*쪽|읽는\s*순서|어때|어떰|"
                            r"(?:연재\s*)?평(?:가|해|좀|\s|$))", header)
        if question and not re.search(r"(?:처럼|같은|같이|에\s*비해|보다는|풍으로)", question[1]):
            operands = question[1].strip()
            for sep in re.finditer(r"\s*(?:이랑|랑|하고|와|과|[,，·])\s*|\s+", operands):
                a, b = works(operands[:sep.start()]), works(operands[sep.end():])
                if len(a) == len(b) == 1 and a.isdisjoint(b) and work_title_key(title) in a | b:
                    return "parallel_work_evaluation"
        # Wave 39A: 등록된 두 작품이 같은 연재 상태를 공유한다("A도 휴재 B도 휴재", "A랑 B 둘 다 연중").
        # 둘 다 주어이므로 어느 쪽도 글의 단일 작품이 아니다.
        for line in (header, *body.splitlines()):
            for pattern in _SHARED_STATE_PAIR_RES:
                pair = pattern.match(line)
                if pair and not _NEGATED_SERIAL_STATE.match(line[pair.end():]):
                    a, b = works(pair["a"].strip()), works(pair["b"].strip())
                    if len(a) == len(b) == 1 and a.isdisjoint(b) and work_title_key(title) in a | b:
                        return "parallel_work_evaluation"
        if "\n" in body:
            collective = re.search(r"(?:시리즈|작품|연재).{0,12}(?:전부|둘\s*다|각각|모두)|(?:각각|둘\s*다).{0,10}평", header)
            topics = set()
            for line in body.splitlines():
                topic = re.match(r"^\s*([가-힣\w]{2,20}?)(?:은|는)\s+(.+)$", line)
                if topic and re.search(r"노잼|유잼|재밌|재미|필력|작풍|너무.{0,12}맛|전개.{0,10}(?:좋|별로|느[리림])", topic[2]):
                    topics.add(topic[1])
            selected = {t for t in topics if norm_compact(t) in names}
            if any(works(b) - {work_title_key(title)} or (collective and len(a) >= 4 and len(b) >= 4
                                                         and a[1:] == b[1:] and a[1:] in header)
                   for a in selected for b in topics - selected):
                return "parallel_work_evaluation"
        # Wave 37A/B: 다른 작품을 수상 후보로 들거나 글이 둘 중 하나를 고를 때만 여러 작품을 견주는 것으로
        # 본다. 배경에 나온 두 번째 작품은 후보가 아니다.
        if _AWARD_CONTEST_RE.search(authored) and any(
                surface_spans(authored, {name}) or re.search(_spaced(name).pattern + r"(?:이랑|랑|하고|과|와)(?![가-힣])", authored, re.I)
                for name in _compact_names(names)):
            selected_key = work_title_key(title)
            others = _compact_names(m.get("surface") for m in decision.get("other_grounded_work_mentions") or ()
                                    if m.get("title") and m.get("channel") in {"title", "body"}
                                    and work_title_key(m["title"]) != selected_key)
            mine = _compact_names(names)
            if others - mine and _award_weighs_other_work(header, body, mine, others - mine):
                return "parallel_work_evaluation"
        series = re.split(r"\s*[-–—:：]\s*", edition_text(title), maxsplit=1)
        if (len(series) == 2 and norm_compact(series[0]) in norm_compact(authored)
                and norm_compact(series[1]) not in norm_compact(authored)):
            total = re.search(r"(?:전체|총)\s*(\d+)\s*화|(?<!\d)(\d+)\s*화\s*(?:정도|가량|쯤)?(?:의)?\s*"
                              r"(?:딱\s*)?(?:적당한\s*)?분량", authored)
            count = int(total[1] or total[2]) if total else 0
            edition_counts = [p["chapter_count"] for p in products if (p.get("chapter_count") or 0) > 0]
            divergent = count and edition_counts and all(abs(n - count) >= max(50, count * 0.4) for n in edition_counts)
            broad = re.search(r"작가.{0,15}(?:유명|문체|필력|사람)|시리즈.{0,10}(?:전반|전체|어때)", authored)
            sibling = getattr(self.official_catalog, "has_series_sibling", None)
            if (broad or divergent) and sibling and sibling(*series, [a for p in products for a in p.get("authors") or ()]):
                return "series_installment_unspecified"
        if (re.search(r"(?:휴재|쉬는|안\s*오는).{0,6}날", authored)
                and re.search(r"[가-힣]*(?:갤|갤러리|게시판)(?:의|이|가|에서|에선).{0,22}(?:논란|떡밥|폭파|불타|저격)", authored)
                and re.search(r"터[지졌뜨트]|폭파|불타|논란|떡밥\s*꺼", authored)
                and not re.search(r"작중|소설\s*속|작품\s*속|이번\s*화|주인공", authored)):
            return "community_event_work_as_background"
        if self._finished_work_is_request_background(fields, decision, title, names):
            return "finished_background_next_read_request"
        return ""

    @staticmethod
    def _finished_work_is_request_background(fields, decision, title, names) -> bool:
        """Wave 39A: 글쓴이가 다음에 읽을 것을 물으면서 선택한 작품은 이미 다 읽은 것으로만 언급한다.
        제목에 작품명이 없고, 모든 언급이 다 읽었다는 말이며, 글의 다른 곳에서 작품의 회차·인물·이야기
        용어를 다루지 않아야 한다. 완독 리뷰, 재독, 다음 권에 대한 질문은 여기에 해당하지 않는다."""
        header, body = (fields.get(k) or "" for k in ("title", "body"))
        authored = header + "\n" + body
        # 전해 들은 요청을 지운 뒤 글쓴이 자신의 요청을 찾는다.
        requests = re.sub(r"추천\s*(?:좀|점)?\s*(?:해\s*달라|해\s*주라|해\s*줘|부탁한다)(?:고|는|던|며|면서)",
                          "", _REPORTED_SPEECH.sub(lambda m: m[0] if m["writer"] else " ", authored))
        if not _NEXT_READ_REQUEST_RE.search(requests):
            return False
        surfaces = _compact_names([*names, title, edition_text(title), decision.get("matched_surface")])
        if not surfaces or any(pattern.search(header) for pattern in map(_spaced, surfaces)):
            return False
        mentions = finished = 0
        rest = body
        for surface in sorted(surfaces, key=len, reverse=True):
            pattern = _spaced(surface)
            for match in pattern.finditer(rest):
                mentions += 1
                finished += bool(_FINISHED_TAIL_RE.match(rest[match.end():]))
            rest = pattern.sub(" ", rest)
        if not mentions or mentions != finished:
            return False
        people = {norm_compact(c) for c in (*(decision.get("product_characters") or ()), *(decision.get("characters") or ()),
                                             *(decision.get("authors") or ()))}
        people -= GENERIC_2CHAR_WORDS | GENERIC_ENTITY_NAMES | surfaces | {""}
        if any(surface_spans(fields.get(ch) or "", people) for ch in ("title", "body")):
            return False
        return not re.search(r"\d+\s*(?:화|권|부)|후속|외전|[2-9]\s*부|시즌\s*\d|다음\s*(?:권|화|부)|결말|엔딩|전개|떡밥|복선", rest)

    def _u6_resolve_listing(self, fields: Dict[str, Any], title: str, url: str,
                            decision: Dict[str, Any]) -> Tuple[str, Optional[Dict[str, Any]], str]:
        """글이 선택한 작품의 다른 공식 상품을 가리키는지 엔터티 그래프에 묻는다.

        `(new_url, verified_page, note)`를 반환한다. 다음을 모두 만족하지 않으면 `new_url`은 ""이다.
        그래프가 `U6_SWITCH_REASONS` 중 하나로 같은 작품의 다른 상품을 지목한다. 로컬 공식 스냅샷이 그
        상품을 같은 작품 제목으로 알고, 저자 표기가 현재 상품과 모순되지 않는다. 이번 실행에서 가져온 공식
        페이지의 제목과 작가가 일치한다. 현재 이용(current_use) 경로는 그 대신 회차 있는 같은 형식의 스냅샷
        상품, 공통 저자 표기, 모순되는 캐시 receipt가 없을 것을 요구하며 페이지는 None일 수 있다.
        전환에 실패하면 원래 URL로 공개한다.
        """
        graph = self.work_entity_graph
        if graph is None or self.official_catalog is None:
            return "", None, ""
        try:
            record = graph.resolve_by_url(url)
            if record is None:
                return "", None, ""
            picked = graph.select_best_listing(
                record.canonical_work_id, post_title=str(fields.get("title") or ""),
                post_body=str(fields.get("body") or ""), current_url=url, explicit_direct_url="",
            )
            current = next((r for r in graph.get_listings(record.canonical_work_id) if r.canonical_url == url), None)
        except Exception as exc:  # 스냅샷이 닫혔거나 깨져도 글 처리까지 멈추면 안 된다
            return "", None, f"u6_unavailable:{type(exc).__name__}"
        target = canonical_official_url(picked.selected_url)
        if not picked.switched or not target or target == url:
            return "", None, ""
        reason = picked.reason
        if reason not in U6_SWITCH_REASONS or (
                reason == "default_serial" and (current is None or current.edition_format == "serial")):
            return "", None, f"u6_url_kept:{reason}"
        rows = [r for r in self.official_catalog.lookup_by_url(target)
                if canonical_official_url(r.get("url")) == target and work_title_key(r["title"]) == work_title_key(title)]
        if len(rows) != 1:
            return "", None, f"u6_url_kept:{reason}:snapshot_title"
        row = rows[0]
        own = _author_credits(a for r in self.official_catalog.lookup_by_url(url)
                              if canonical_official_url(r.get("url")) == url for a in r.get("authors") or ())
        own = own or _author_credits(decision.get("authors"))
        theirs = _author_credits(row.get("authors"))
        if own and theirs and own.keys().isdisjoint(theirs):
            return "", None, f"u6_url_kept:{reason}:author"
        if reason == "current_platform_use":
            # 이용 단서를 한 작품과 판본에 묶는다. 근거가 로컬 공식 스냅샷인 상품에
            # U1 receipt를 만들어 붙이지 않는다.
            authored = "\n".join(fields.get(k) or "" for k in ("title", "body"))
            competing = [
                m["title"]
                for m in decision.get("other_grounded_work_mentions") or ()
                if m.get("channel") in {"title", "body"} and m.get("title") and work_title_key(m["title"]) != work_title_key(title)
            ]
            if official_urls_in_text(authored) - {url, target} or (
                competing and not names_purchase_target(authored, title, decision.get("product_aliases") or (),
                                                        picked.listing.platform, competing)
            ):
                return "", None, f"u6_url_kept:{reason}:competing_work"
            if not (own.keys() & theirs.keys() and (row.get("chapter_count") or 0) > 0
                    and snapshot_matches_live_title(title, row["title"], target)):
                return "", None, f"u6_url_kept:{reason}:snapshot_identity"
            page = self.meta_cache.get_or_fetch(target)
            if page and _snapshot_page_issue(row, target, page, expected_authors=row["authors"]):
                return "", None, f"u6_url_kept:{reason}:cache_conflict"
            return target, page, f"u6_url_resolved:{reason}"
        page = self.meta_cache.get_or_fetch(target, self.mcp, current_run=True) or {}
        issue = _snapshot_page_issue(row, target, page, expected_authors=row.get("authors") or decision.get("authors"))
        if issue:
            return "", None, f"u6_url_kept:{reason}:{issue}"
        return target, page, f"u6_url_resolved:{reason}"

    def _u6_l1_assets(self, decision: Dict[str, Any], url: str) -> Tuple[List[str], List[str], int]:
        """`url`의 작품에 대해 엔터티 그래프가 가진 L1 별칭과 등장인물. L1에서 오지 않은 후보에 쓴다.
        `(aliases, characters, sibling_listing_count)`를 반환한다. 검증기에 줄 근거일 뿐이며
        후보를 고르거나 결속하거나 공개하지 않는다."""
        graph = self.work_entity_graph
        if graph is None or not url or decision.get("l1_binding_grounded"):
            return [], [], 0
        try:
            record = graph.resolve_by_url(url)
            if record is None or not (record.l1_aliases or record.l1_characters):
                return [], [], 0
            siblings = [u for u in graph.cross_platform_urls(record.canonical_work_id) if u != canonical_official_url(url)]
        except Exception:
            return [], [], 0
        return list(record.l1_aliases), list(record.l1_characters), len(siblings)

    # --- Wave 32 (U4): 통합 근거 검증기 ---

    def _uev_official_meta(self, url: str, page_entry: Optional[Dict[str, Any]],
                           t2_receipt: Dict[str, Any]) -> Dict[str, Any]:
        """속성 검사에 쓸 제안 상품의 공식 사실. 검증된 실시간 상세를 먼저 쓰고, T2가 이 URL에서 가져온
        내용, 로컬 플랫폼 스냅샷 순으로 빈 필드를 채운다."""
        curl = canonical_official_url(url)
        sources: List[Dict[str, Any]] = []
        meta = (page_entry or {}).get("metadata") if isinstance(page_entry, dict) else None
        verified = isinstance(page_entry, dict) and (
            page_entry.get("status") == "verified" or page_entry.get("verified") is True)
        if verified and isinstance(meta, dict) and curl and canonical_official_url(meta.get("official_url")) == curl:
            sources.append(meta)
        fetched = t2_receipt.get("fetched_meta") if isinstance(t2_receipt, dict) else None
        if isinstance(fetched, dict):
            for key, value in fetched.items():
                if isinstance(value, dict) and canonical_official_url(key) == curl:
                    sources.append(value)
        if self.official_catalog is not None and curl:
            try:
                rows = self.official_catalog.lookup_by_url(curl)
            except Exception:
                rows = []
            sources.extend(r for r in rows if isinstance(r, dict) and canonical_official_url(r.get("url")) == curl)
        return merge_official_meta(*sources)

    def _uev_competitors(self, decision: Dict[str, Any], title: str, url: str,
                         rival_authors_map: Dict[str, List[str]], series_rivals: List[Dict[str, Any]],
                         t2_receipt: Dict[str, Any]) -> List[Dict[str, Any]]:
        """같은 단서를 두고 경쟁하는 작품들. 저마다 자기 상품 기록에 묶는다.

        주소가 제안 상품과 같거나, 제목이 같고 양쪽에 공통 작가가 있을 때만 제안 상품으로 본다.
        같은 제목이라도 작가가 다르면 남기고, 어느 한쪽의 작가를 모르면 주소가 다른 상품도 남긴다.
        소개글과 태그는 경쟁작의 정확한 주소를 가진 스냅샷 행에서 가져온다. 없으면 제목과 작가가 모두
        같은 행, 그것도 없으면 그 제목의 유일한 행을 쓴다.
        """
        proposed_url = canonical_official_url(url)
        proposed_key = work_title_key(title)
        proposed_authors = set(_author_credits(
            decision.get("official_product_authors") or decision.get("authors") or decision.get("l1_authors") or ()))
        labelled: List[Tuple[str, List[str], str, str]] = []

        def add(item: Any, why: str) -> None:
            if isinstance(item, str) and item.strip():
                labelled.append((item.strip(), [], "", why))
            elif isinstance(item, dict) and str(item.get("title") or "").strip():
                authors = item.get("authors") or ()
                authors = [authors] if isinstance(authors, str) else [str(a) for a in authors]
                labelled.append((str(item["title"]).strip(), authors,
                                 canonical_official_url(item.get("url")) or "", why))

        for item in decision.get("homonym_author_works") or ():
            add(item, "same_title_other_author")
        for item in series_rivals or ():
            add(item, "series_subtitle_rival")
        receipt_rivals = t2_receipt.get("competing_same_clue_titles") if isinstance(t2_receipt, dict) else ()
        for key, why in (("t2_similar_title_rivals", "t2_similar_title"), ("competing_same_clue_titles", "same_clue"),
                         ("sequel_products", "sequel"), ("author_headline_competitors", "author_headline"),
                         ("other_grounded_work_mentions", "other_work_named_in_post")):
            for item in decision.get(key) or ():
                add(item, why)
        for item in receipt_rivals or ():
            add(item, "t2_same_clue")

        out: List[Dict[str, Any]] = []
        seen: set = set()
        seen_keys: set = set()
        for raw, authors, rival_url, why in labelled:
            parsed = _RIVAL_DISPLAY_CREDIT_RE.fullmatch(raw)
            name = parsed[1].strip() if parsed else raw
            key = work_title_key(name)
            if not key:
                continue
            authors = authors or list(rival_authors_map.get(raw) or rival_authors_map.get(name) or ())
            if not authors and parsed:
                authors = [a.strip() for a in parsed[2].split(",")
                           if a.strip() and norm_compact(a) not in _RIVAL_NON_AUTHOR_PARENS]
            credits = set(_author_credits(authors))
            row: Dict[str, Any] = {}
            if self.official_catalog is not None:
                try:
                    if rival_url:
                        rows = [r for r in self.official_catalog.lookup_by_url(rival_url)
                                if canonical_official_url(r.get("url")) == rival_url]
                        row = rows[0] if rows else {}
                    else:
                        rows = [r for r in self.official_catalog.lookup_exact_title(name, limit=8)
                                if canonical_official_url(r.get("url")) != proposed_url]
                        if credits:
                            rows = [r for r in rows if credits & set(_author_credits(r.get("authors") or ()))]
                            row = rows[0] if rows else {}
                        elif len({canonical_official_url(r.get("url")) for r in rows}) == 1:
                            row = rows[0]
                except Exception:
                    row = {}
            rival_url = rival_url or canonical_official_url(row.get("url")) or ""
            if not credits:
                credits = set(_author_credits(row.get("authors") or ()))
            if rival_url and rival_url == proposed_url:
                continue
            if key == proposed_key:
                if credits and proposed_authors and not credits.isdisjoint(proposed_authors):
                    continue  # 공통 작가가 있으므로 제안 작품이거나 다른 곳의 판본이다
                if not rival_url and not credits:
                    continue  # 주소도 작가도 없어 제안 작품과 구별할 수 없다
                # 그 밖에는 남긴다. 어느 한쪽의 작가를 모르면 주소가 다른 것을 다른 상품으로 본다.
            identity = rival_url or (key, tuple(sorted(credits)))
            if identity in seen or (not rival_url and not credits and key in seen_keys):
                continue
            seen.add(identity)
            seen_keys.add(key)
            out.append({"title": name, "authors": authors or list(row.get("authors") or ()),
                        "tags": row.get("tags") or (), "synopsis": row.get("synopsis") or "",
                        "why": why, "url": rival_url})
            if len(out) >= 6:
                break
        return out

    @staticmethod
    def pre_uev_focus_triggers(fields: Dict[str, Any], decision: Dict[str, Any], title: str, *,
                               u2_triggers: Sequence[str] = (), has_image: bool = False,
                               u2_bypass_hint: str = "") -> Tuple[List[str], List[str]]:
        """모듈 수준 함수 `pre_uev_focus_triggers`의 별칭."""
        return pre_uev_focus_triggers(fields, decision, title, u2_triggers=u2_triggers, has_image=has_image,
                                      u2_bypass_hint=u2_bypass_hint)

    def _unified_evidence_check(
        self,
        pid: int,
        fields: Dict[str, Any],
        final_dec: Dict[str, Any],
        *,
        u2_triggers: List[str],
        u2_required: bool,
        u2_bypass_hint: str,
        mentioned: List[Any],
        page_entry: Optional[Dict[str, Any]],
        t2_receipt: Dict[str, Any],
        has_image: bool,
        stage_notes: List[str],
        u2_context: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, int]]:
        """`unified_uev`: 기존 경로의 U2 호출, SubjectFocus 호출, 또는 둘 다를 검증기 호출 한 번으로 대신한다.

        U2나 SubjectFocus 검사가 실행됐을 후보이거나 구조적으로 약한 후보를 호출한다. 구조적으로 약하다는
        것은 제목에 작품 표기가 없거나 후보가 L2 또는 T2에서 왔다는 뜻이다. U2 트리거, SubjectFocus 트리거,
        구조 신호는 모두 위험 플래그로 넘긴다.

        정책(v2.1 hybrid): 기존 SubjectFocus 단계의 결정론적 보류 11개
        (`PRE_UEV_DETERMINISTIC_HOLD_TRIGGERS`: 비교 기준 보류와 R1-R3, R27-1..5c 규칙)는 기존 단계와 같은
        트리거 해석으로 모델 호출 없이 여기서 결정한다. 본문 별칭 보류(옛 P-D',
        `body_only_alias_no_reading_relation`)와 L1 직접 일치의 메타 단서 보류는 되살리지 않았다.
        두 조건은 위험 플래그로 모델에 전달할 뿐, 그것만으로 글을 보류하지 않는다.

        `hybrid_routed` (Wave 34, Policy B): 위 보류를 통과한 뒤, T2가 가져오지 않았고 OCR이나 공식 스냅샷
        전문 검색 결과에만 기대는 후보는 U2에 먼저 묻는다. 이때 기존 U2 호출이 받던 제목, URL, 페이지
        receipt, 트리거(`u2_context`)를 그대로 넘긴다. U2가 거절하거나 답을 읽을 수 없으면 통합 호출도 기존
        SubjectFocus 재판정도 없이 보류한다. U2가 확인하면 그대로 통합 호출로 이어진다.
        U2 판정은 통합 검증기에 보여 주지 않는다.
        """
        usage = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
        title = final_dec["title"]
        url = final_dec.get("url") or ""
        sf_dec = {**final_dec, "author_named_works": mentioned}
        sf_official_meta = _verified_sf_official_metadata(page_entry, url)
        if sf_official_meta:
            sf_dec["official_metadata"] = sf_official_meta
        rival_authors_map, series_rivals = self._collect_sf_rival_context(fields, sf_dec, title)
        if rival_authors_map:
            sf_dec["rival_authors_map"] = rival_authors_map
        if series_rivals:
            sf_dec["series_subtitle_rivals"] = series_rivals
            stage_notes.append("series_subtitle_homonym_detected")
        # 기존 경로는 제목 표기 때문에 bypass하면 U2 트리거를 뺐고, 그래야만 드러나는 신호(이야기 근거 없는
        # L1 직접 일치)를 찾았다. 모델에는 두 해석을 모두 전달하고,
        # 결정론적 보류는 기존 해석에서만 읽는다.
        focus_triggers, legacy_focus_triggers = pre_uev_focus_triggers(
            fields, sf_dec, title, u2_triggers=u2_triggers, has_image=has_image, u2_bypass_hint=u2_bypass_hint)
        preguard = pre_uev_deterministic_block(legacy_focus_triggers)
        if preguard:
            stage_notes.append(f"uev_triggers={','.join(merge_risk_flags(u2_triggers, focus_triggers))}")
            notes = pre_uev_stage_notes(preguard)
            stage_notes.extend(notes)
            self._emit_stage("expert_start", "UnifiedEvidenceVerifier", pid, f"preguard:{preguard}")
            final_dec = _reproject_decision(
                pid, fields, final_dec, final_title=title, verified_url=url,
                blocked=True, block_reason=pre_uev_block_reason(preguard))
            self._emit_stage("expert_done", "UnifiedEvidenceVerifier", pid, notes[-1])
            return final_dec, usage
        if final_dec.get("l1_binding_grounded"):
            source = "L1"
        elif final_dec.get("t2_product_verified") or final_dec.get("t2_web_decode"):
            source = "T2"
        elif final_dec.get("snapshot_match_types"):
            source = "L2"
        else:
            source = ""
        aliases = [*(final_dec.get("product_aliases") or ()), *(final_dec.get("aliases") or ())]
        characters = list(final_dec.get("product_characters") or final_dec.get("characters") or ())
        u6_aliases, u6_characters, u6_siblings = self._u6_l1_assets(final_dec, url)
        if u6_aliases or u6_characters:
            # Wave 33 (U6): 같은 작품이 L1에는 다른 상품으로 등록돼 있다. 그 별칭과
            # 등장인물도 검증기에 함께 보여 준다.
            aliases = merge_risk_flags(aliases, u6_aliases)
            characters = merge_risk_flags(characters, u6_characters)
            stage_notes.append(f"u6_cross_platform_l1_linked:listings={u6_siblings + 1}")
        matched_surface = str(final_dec.get("matched_surface") or "")
        structural = structural_risk_flags(
            fields, proposed_title=title, matched_surface=matched_surface, aliases=aliases, candidate_source=source,
        )
        replacement_flags = []
        if final_dec.get("direct_url_preserved_from"):
            replacement_flags.append("direct_url_preserved")
        if final_dec.get("zero_stub_alternative"):
            replacement_flags.append("zero_stub_alternative")
        if final_dec.get("pre_post_listing"):
            replacement_flags.append("pre_post_listing")
        replacement_flags.extend(flag for flag in _UEV_BOUND_DECISIONS if final_dec.get(flag))
        if not (u2_required or focus_triggers or structural or replacement_flags):
            # Wave 39A: 이 L1 일치를 검증기로 보낼 다른 이유가 없다. 글에 게시판 이야기(념글, 밈, 합성 사진,
            # 도배, 댓글창)가 없고 첨부 그림에 기대지도 않을 때만
            # 검증기 없이 공개한다.
            if not _COMMUNITY_OR_IMAGE_CUE_RE.search("\n".join(str(fields.get(k) or "") for k in ("title", "body", "comments"))):
                return final_dec, usage
            replacement_flags.append(COMMUNITY_OR_IMAGE_FLAG)
        hints = [f"u2_bypass_hint:{u2_bypass_hint}"] if u2_bypass_hint else []
        risk_flags = merge_risk_flags(replacement_flags, u2_triggers, focus_triggers, structural, hints)
        detail = ",".join(risk_flags)
        stage_notes.append(f"uev_triggers={detail}")
        if len(risk_flags) > UEV_RISK_FLAGS_MAX:
            stage_notes.append(f"uev_risk_flags_truncated={len(risk_flags) - UEV_RISK_FLAGS_MAX}")
        relation_leads = [lead for lead in (final_dec.get("t2_web_decode"), *(final_dec.get("t2_bridge_leads") or ()))
                          if isinstance(lead, dict)]
        u2_usage = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
        if hybrid_routed_needs_u2(self.verifier_mode, risk_flags):
            ctx = u2_context or {}
            u2_url = str(ctx.get("official_url") or url)
            u2_title = str(ctx.get("final_title") or title)
            stage_notes.append("hybrid_routed_u2_asked")
            final_dec["cited_products"] = self._cited_products(fields, u2_url)
            self._emit_stage("expert_start", "Critic", pid, f"adv:{','.join(u2_triggers)}")
            adv_ans, u3 = self._adv_verifier.verify(
                fields,
                final_title=u2_title,
                catalog_title=str(ctx.get("catalog_title") or title),
                title_changed=bool(ctx.get("title_changed")),
                official_url=u2_url,
                page_entry=page_entry,
                decision=final_dec,
                triggers=list(u2_triggers),
            )
            u2_usage = {"calls": int(u3.get("calls") or 1), "prompt_tokens": int(u3.get("prompt_tokens") or 0),
                        "completion_tokens": int(u3.get("completion_tokens") or 0)}
            confirmed = confirms_publish(adv_ans)
            self._emit_stage("expert_done", "Critic", pid, f"adv_confirmed={confirmed}")
            if not confirmed:
                cat = str((adv_ans or {}).get("mismatch_category") or "unknown") if isinstance(adv_ans, dict) else "unknown"
                stage_notes.append(f"u2_blocked:{cat}")
                # 삽화 질문이 UEV로 넘어가더라도 U2 판정은 기록한다.
                stage_notes.append("hybrid_routed_u2_blocked")
                if (cat == "other_medium_or_meta" and isinstance(adv_ans, dict)
                        and adv_ans.get("falsified") is True and adv_ans.get("confirm_publish") is False
                        and "official_snapshot_fts" in u2_triggers and not has_image and not mentioned
                        and final_dec.get("instalment_illustrator") == url):
                    stage_notes.append("hybrid_routed_illustrator_requires_uev")
                else:
                    final_dec = _reproject_decision(
                        pid, fields, final_dec, final_title=title, verified_url=url,
                        blocked=True, block_reason=f"adv_falsified:{cat}")
                    return final_dec, u2_usage
            else:
                stage_notes.append("hybrid_routed_u2_confirmed")
        self._emit_stage("expert_start", "UnifiedEvidenceVerifier", pid, detail)
        verdict, usage = self._uev_verifier.verify(
            fields,
            proposed_title=title,
            official_meta=self._uev_official_meta(url, page_entry, t2_receipt),
            # 바로 이 상품에 묶인 작가가 후보 묶음에서 병합한 작가보다 앞선다.
            authors=(final_dec.get("official_product_authors") or final_dec.get("authors")
                     or final_dec.get("l1_authors") or ()),
            aliases=aliases,
            characters=characters,
            matched_surface=matched_surface,
            grounding_reason=str(final_dec.get("surface_grounding_reason") or ""),
            candidate_source=source,
            risk_flags=risk_flags,
            competing_candidates=self._uev_competitors(
                final_dec, title, url, rival_authors_map, series_rivals, t2_receipt),
            proposed_url=url,
            t2_relation_evidence=relation_leads,
        )
        if usage.get("schema_fallback"):
            stage_notes.append("uev_schema_fallback=length_limits_off")
        if u2_usage["calls"]:
            usage = {**usage, **{k: int(usage.get(k) or 0) + u2_usage[k] for k in u2_usage}}
        notes = uev_stage_notes(verdict)
        stage_notes.extend(notes)
        if verdict["approved"] is True:
            final_dec["uev_confirmed"] = True
            final_dec["uev_approved_url"] = verdict.get("approved_url", url)
        else:
            final_dec = _reproject_decision(
                pid, fields, final_dec, final_title=title, verified_url=url,
                blocked=True, block_reason=verdict["block_reason"])
        self._emit_stage("expert_done", "UnifiedEvidenceVerifier", pid, notes[-1])
        return final_dec, usage

    def _image_receipt(self, image_read: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """행마다 VLM/OCR 설정과 실제 실행 횟수를 남긴다. 설정만 보고 실행했다고 읽히지 않게 한다."""
        enable_vlm, enable_ocr = getattr(self, "enable_vlm", None), getattr(self, "enable_ocr", None)
        if enable_vlm is None or enable_ocr is None:
            return {}
        read = image_read or {}
        return dict(
            vlm_enabled=enable_vlm,
            ocr_enabled=enable_ocr,
            vlm_enrichment_used=bool(read.get("vlm_enrichment_used")),
            image_fetch_count=read.get("image_fetch_count", 0),
            image_fetch_success=read.get("image_fetch_success", 0),
            vlm_chunks_sent=read.get("vlm_chunks_sent", 0),
            vlm_total_bytes=read.get("vlm_total_bytes", 0),
            image_enrichment_limitations=read.get("limitations") or None,
            image_evidence_catalog=read.get("catalog") or None,
        )

    def _to_output_item(
        self,
        *,
        pid: int,
        decision: Dict[str, Any],
        groups: List[CanonicalWorkGroup],
        queries_issued: int,
        fetches_issued: int,
        stage_notes: List[str],
        t2_receipt: Dict[str, Any],
        elapsed_s: float,
        created_at=None,
        binding_action=None,
        tier_product=None,
        page_entry=None,
        post=None,
        fields=None,
        image_read=None,
        reason_titles=None,
    ) -> PickvelOutputItemV2:
        contract_id = decision.get("contract_identity") or {}
        is_pub = decision.get("status") == "publish" and bool(decision.get("title")) and bool(decision.get("url"))
        pub_title = str(decision.get("title") or "") if is_pub else None
        pub_url = str(decision.get("url") or "") if is_pub else None

        novel_identity: Optional[NovelIdentity] = None
        if is_pub:
            novel_identity = NovelIdentity(
                official_title=pub_title,
                heretic_url=pub_url,
                confidence="High",
            )

        qspan = decision.get("quote_span") or {}
        evidence = None
        if qspan.get("grounded") and qspan.get("raw_quote"):
            evidence = Evidence(
                found_in_comment=(qspan.get("source") == "comments"),
                source_text=str(qspan.get("raw_quote")),
            )

        detected_titles: list[DetectedTitle] = []
        for g in groups[:MAX_T1_CANDIDATES]:
            g_url = g.verified_urls[0] if g.verified_urls else (g.unverified_urls[0] if g.unverified_urls else None)
            is_sel = is_pub and pub_title and g.cid == decision.get("selected_cid")
            if not is_sel and not g_url:
                continue
            detected_titles.append(
                DetectedTitle(
                    official_title=pub_title if is_sel else g.title,
                    heretic_url=pub_url if is_sel else g_url,
                    confidence="High" if is_sel else ("Medium" if g.verified_urls else "Low"),
                    source_tier="official_detail" if (is_sel or g.verified_urls) else "official_search",
                    locked=bool(is_sel),
                    reference_role="primary" if is_sel else "candidate",
                )
            )

        pub_status = "published" if is_pub else ("candidate_held" if groups else "rejected")
        if "retrieval_diagnostics" in t2_receipt:
            diag = t2_receipt["retrieval_diagnostics"]
            if not isinstance(diag, dict):
                diag = t2_receipt["retrieval_diagnostics"] = {}
            diag.pop("series_badge_corroboration", None)
            diag.pop("first_episode_evidence", None)
            diag.pop("s_corroboration_surface", None)
            diag["output"] = [
                {"rank": pos, "title": item.official_title, "url": item.heretic_url}
                for pos, item in enumerate(detected_titles, 1)
            ]
        identity_state = "resolved_title" if is_pub else ("unresolved_title" if groups else "non_relevant")
        reason_str = _public_reason(str(decision.get("role_reason") or ""), reason_titles or {})
        reason_lines = [f"engine={VERSION}", f"role={decision.get('role')}", f"reason={reason_str}", *stage_notes]

        # 모든 공개 검사 뒤에 관찰한다. 게이트 결정의 두 사본은 건드리지 않는다.
        listing = None
        if pub_url:
            try:
                listing = graph_listing(self.work_entity_graph, pub_url)
            except Exception as exc:
                # U6 reader가 없거나 호환되지 않으면 작품 ID를 입증할 수 없고 공개에도 영향을 주지 않는다.
                t2_receipt["tier_graph_error"] = type(exc).__name__
        if (listing or {}).get("edition_format") == "webtoon":
            reason_lines = [line for line in reason_lines
                            if not line.startswith(PRODUCT_DEFER_PREFIX + EDITION_PLATFORM_CONFLICT)]
        if is_pub and fields and _ocr_only_grounding(fields, decision, pub_title, pub_url):
            _hold_ocr_only_tier(reason_lines)
        tier_input = dict(
            publish_allowed=(contract_id.get("promotion_decision") or {}).get("publish_allowed"),
            binding_action=binding_action, official_title=pub_title, official_url=pub_url,
            created_at=created_at, reason_lines=reason_lines, u1_verified_receipt=decision.get("u1_verified_receipt"),
            uev_confirmed=decision.get("uev_confirmed"), uev_approved_url=decision.get("uev_approved_url"),
            l2_product=tier_product, listing=listing,
        )
        tiers = classify_output_tiers(**tier_input)
        if is_pub and isinstance(getattr(self, "mcp", None), _EpisodeEvidenceClient):
            receipt = decision.get("u1_verified_receipt") or {}
            tag = self.mcp.corroborates(pub_url, receipt, (page_entry or {}).get("metadata") or {})
            if tag:
                t2_receipt.setdefault("retrieval_diagnostics", {})["first_episode_evidence"] = tag
                # 결속과 승격 결정을 마친 뒤 출력 사본에만 표시한다.
                annotated = {**receipt, "first_episode_evidence": tag}
                for index, line in enumerate(reason_lines):
                    if line.startswith("u1_verified_receipt="):
                        reason_lines[index] = "u1_verified_receipt=" + json.dumps(
                            annotated, ensure_ascii=False, separators=(",", ":"))
                reason_lines.append("first_episode_evidence=" + tag)
        if is_pub and binding_action == "keep" and tiers["work_attribution"]["u1_title_author_match"]:
            if (post is not None and tier_input["publish_allowed"] is True
                    and decision.get("uev_confirmed") is True and decision.get("uev_approved_url") == pub_url
                    and not tiers["work_attribution"]["strong_cue"]
                    and not tiers["review_queue"]["product_defer_reason"]
                    and (rules := corroboration_rules(reason_lines))):
                proof = _live_corroboration(post, decision, getattr(self, "catalog", None), rules)
                if proof:
                    rule, signal, surface = proof
                    line = f"s_corroboration=v1:{rule};url={pub_url};signal={signal}"
                    promoted = classify_output_tiers(**{**tier_input, "reason_lines": [*reason_lines, line]})
                    if promoted["work_attribution"]["strong_cue"]:
                        reason_lines.append(line)
                        tiers = promoted
                        t2_receipt.setdefault("retrieval_diagnostics", {})["s_corroboration_surface"] = surface
            metadata = page_entry.get("metadata") if isinstance(page_entry, dict) else None
            badge = series_badge_corroboration(
                pub_url, pub_title, decision.get("u1_verified_receipt"), tier_product, listing, decision, metadata,
            )
            if badge:
                t2_receipt.setdefault("retrieval_diagnostics", {})["series_badge_corroboration"] = badge
        if is_pub and (missing := _date_missing_diagnostics(tiers, decision.get("u1_verified_receipt"), page_entry)):
            t2_receipt.setdefault("retrieval_diagnostics", {})["date_missing_diagnostics"] = missing
        identity = _TieredIdentity(
            **tiers,
            is_relevant=bool(is_pub),
            is_novel_related=bool(is_pub or groups),
            is_resolved_work_discussion=bool(is_pub),
            title_resolution_state="resolved" if is_pub else ("unresolved_matchable" if groups else "nonwork"),
            title_resolution_allowed=bool(is_pub),
            novel_identity=novel_identity,
            identity_confidence="High" if is_pub else ("Low" if groups else "None"),
            evidence_tier="official_detail" if is_pub else ("official_search" if groups else "none"),
            publication_status=pub_status,
            discussion_type="general" if is_pub else "noise",
            evidence=evidence,
            title_candidates=detected_titles or None,
            primary_work=next((dt for dt in detected_titles if dt.reference_role == "primary"), None),
            work_resolution="resolved" if is_pub else ("unresolved" if groups else "none"),
            search_health={
                "queries_issued": queries_issued,
                "fetches_issued": fetches_issued,
                "retried": 0,
                **t2_receipt,
            },
            promotion_decision=contract_id.get("promotion_decision"),
            promotion_gate_state=contract_id.get("promotion_gate_state"),
            promotion_gate_evidence=contract_id.get("promotion_gate_evidence"),
            publish_contract_trace=contract_id.get("publish_contract_trace"),
            publish_ledger=contract_id.get("publish_ledger"),
            publish_contract_input_fingerprint=contract_id.get("publish_contract_input_fingerprint"),
            publish_contract_version=contract_id.get("publish_contract_version"),
            reason=reason_str,
            reason_lines=reason_lines,
            system_state="clean",
            identity_state=identity_state,
            **self._image_receipt(image_read),
        )
        analysis = PickvelAnalysis(
            detected_titles=detected_titles,
            notes=f"hybrid_m3 elapsed={elapsed_s}s; " + "; ".join(stage_notes),
        )
        output = _TieredOutput(post_id=pid, identity=identity, analysis=analysis)
        obs_log: list[dict] = []
        object.__setattr__(
            output,
            "_final_source_context_receipt",
            {
                "output_id": id(output),
                "engine": VERSION,
                "observations": obs_log,
                "trace_observation": lambda obs: obs_log.append(dict(obs) if isinstance(obs, dict) else {"obs": obs}),
            },
        )
        return output
