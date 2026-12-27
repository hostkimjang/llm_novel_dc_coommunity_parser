"""Hybrid M3 Upgrade 1: 공식 페이지 메타데이터 추출·갱신과 결정론적 충돌 게이트.

M2.5+의 metadata_conflict_gate.py와 official_metadata_cache.py를 스레드 안전하게 운영용으로 옮겼다.
worker가 넘긴 MCPClient.fetch()를 쓰며(localhost 브리지 주소를 고정하지 않음) JSON 캐시는 선택 사항이다.
"""

from __future__ import annotations

from bisect import bisect_right
from concurrent.futures import Future
from datetime import date, datetime, timedelta, timezone
import hashlib
import html
from html.parser import HTMLParser
from itertools import accumulate
import json
import os
from pathlib import Path
import re
import threading
from time import perf_counter
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urljoin, urlsplit

from ..domain.title_integrity import exact_title_integrity_match, parse_title_integrity_parts
from ..search.client import MCPClient
from .catalog import author_credits, canonical_official_url, edition_text, norm_compact, surface_spans

GENERIC_SITE_HEADERS = {
    "앤드북스", "노벨피아", "문피아", "카카오페이지", "네이버시리즈", "네이버 시리즈",
    "리디", "리디북스", "웹소설", "novelpia", "munpia", "kakaopage", "ridibooks",
    "novelmunpia", "시리즈", "웹소설로꿈꾸는세상", "웹소설의유토피아",
}
GENERIC_TITLES_COMPACT = {re.sub(r"\W+", "", s.casefold()) for s in GENERIC_SITE_HEADERS}
ERROR_OR_BANNER_TITLE_RE = re.compile(
    r"(?:판매중지|존재하지|삭제된|글세상\s*문피아|유토피아|페이지\s*오류|로그인\s*필요|성인\s*인증|접근\s*권한|상품안내$|서비스\s*안내)",
    re.IGNORECASE,
)
PAGE_FAILURE_RE = re.compile(
    r"판매\s*중지(?:된|\s*상품)|판매\s*중지\s*작품|(?:존재하지\s*않는|삭제된|비공개)\s*(작품|상품|소설|페이지)|요청하신\s*페이지|페이지를?\s*찾을\s*수\s*없|access denied|404 not found",
    re.I,
)
NAV_RE = re.compile(
    r"^(?:추천\s*작품|이\s*작품과\s*함께|비슷한\s*작품|함께\s*보면|같이\s*본|작가의\s*다른|다른\s*작품|작품\s*리뷰|작품\s*댓글|댓글\s*(?:쓰기|목록)|에피소드\s*목록|회차\s*목록|이용\s*안내|이용약관|작품\s*구매|구매하기|대여하기|첫\s*화\s*보기|전체\s*회차|별점\s*리뷰|책소개\s*펼치기|출판사\s*서평|저자\s*소개|작가\s*소개|작품\s*목차|더보기|접기)(?:\s|$)"
)
INTRO_RE = re.compile(r"^(?:작품\s*(?:소개|설명)|책\s*소개|작품\s*줄거리|줄거리|시놉시스|내용\s*소개)(?:\s*[:：]\s*|\s+|$)")
EPISODES_RE = re.compile(r"(?:총\s*|회차\s*수\s*[:：]?\s*|연재\s*수\s*[:：]?\s*)([\d,]{1,8})\s*(?:화|회|편)(?![가-힣])")
STATUS_RE = re.compile(r"(?<![가-힣])(연재\s*중|완결|휴재\s*중|휴재)(?![가-힣])")
MARKETING_RE = re.compile(
    r"^(?:최대\s*\d|매일\s*무료|기다리면\s*무료|로그인|회원가입|장바구니|선물함|알림설정|선물하기|클릭하세요|이벤트|무료보기|메뉴|책갈피|작품정보\s*$|작품차트|연재현황)"
)
SITES_RE = r"(?:노벨피아|문피아(?:\s*웹소설)?|네이버\s*시리즈|카카오\s*페이지|리디(?:북스)?|조아라|소설\s*[-–—]\s*전자책)"

TRAILING_SITE_SLOGAN_RE = re.compile(
    r"\s*(?:[-|·–—:]\s*(?:노벨피아|문피아|카카오페이지|네이버\s*시리즈|리디(?:북스)?|조아라|웹소설|앤드북스)(?:\s*[:：\-|·].*)?)$",
    re.I,
)
RIDI_GENRE_SUFFIX_RE = re.compile(
    r"\s+[-|–—]\s*(?:현대\s*판타지|로맨스\s*판타지|판타지|무협|로맨스|로판|BL)\s+웹소설$",
    re.I,
)

TRAILING_HANJA_RE = re.compile(
    r"\s*[\(\[（【]\s*(?=(?:[\s·・]*[\u3400-\u4dbf\u4e00-\u9fff]){2})"
    r"[\u4e00-\u9fff\u3400-\u4dbf\s·・]{2,30}\s*[\)\]）】]\s*$"
)
TRAILING_EDITION_RE = re.compile(
    r"\s*[\(\[（【]\s*(?:연재본|단행본|독점|완결|개정판|무삭제|무삭제판|선공개|19금|15세|전연령|특별판|합본|e북|웹소설)\s*[\)\]）】]\s*$",
    re.I,
)
EPISODE_CITE_RE = re.compile(r"(?<![0-9.])(\d{1,4})\s*화(?![가-힣0-9])")
OCR_EPISODE_BAR_RE = re.compile(r"\|\s*(\d{2,4})(?![0-9.:/-]|년|월|일|시|분|초|%|원|명|점)")
_OCR_COMMUNITY_HEADER_RE = re.compile(
    r"(?:\(\d{1,3}\.\d{1,3}\)|\b조회\s*\d+|\b추천\s*\d+|\b댓글\s*\d+|(?:19|20)\d{2}\s*[./-]\s*\d{1,2}\s*[./-]\s*\d{1,2})"
)
MULTI_EP_CUE_RE = re.compile(
    r"(?:(?:\d{2,4})\s*(?:화|회)|초중반|중반|후반|최신화|연참|완독|정주행|장편)"
)
GRADE_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])([A-FS])\s*급", re.I)

PLATFORM_HOST_MAP = {
    "novelpia.com": "novelpia",
    "book.novelpia.com": "novelpia",
    "page.kakao.com": "kakaopage",
    "series.naver.com": "naver_series",
    "www.munpia.com": "munpia",
    "novel.munpia.com": "munpia",
    "ridibooks.com": "ridibooks",
    "www.joara.com": "joara",
}

PLATFORM_MENTION_RE = re.compile(
    r"(?<!\w)(?:(?P<naver_series>네이버\s*(?:시리즈|웹소설|프리패스)|시리즈)|(?P<kakaopage>카카오\s*페이지|카카페)"
    r"|(?P<munpia>문피아)|(?P<novelpia>노벨피아|노피아)|(?P<ridibooks>리디(?:북스)?)|(?P<joara>조아라))"
    r"(?=(?:에|엔|의|은|는|로|와|과|랑|하고|도|독점|무료|연재|이벤트|행사|프리패스|쿠키|매열무|유료|골드|선독점|플러스|대여|소장|단행본)|[^\w]|$)"
)
_AFFIRMED = r"(?!(?:가|는|도)?\s*(?:아니|아님|없))"
PLATFORM_OFFER_RE = re.compile(r"(?:무료|이벤트|행사|연재처|연재|판매처|유료|선독점|독점|골드|대여|소장|단행본|플러스|프리패스|쿠키|매열무|기다무)" + _AFFIRMED)
PLATFORM_PROMO_RE = re.compile(r"(?:프리패스|전\s*회차\s*무료|무료\s*행사|이벤트|기다무|매열무)" + _AFFIRMED)
STORE_SERVICE_RE = re.compile(r"(?P<naver_series>프리패스|매열무|쿠키\s*(?:구워|질러|로\s*봄))" + _AFFIRMED
                              + r"|(?P<kakaopage>기다무)" + _AFFIRMED)


def platform_attribution(fields: Dict[str, str]) -> tuple[str, bool]:
    """판매처 하나와, 같은 절이 그 판매처의 특정 행사를 설명하는지를 반환한다."""
    platforms = {}
    title, body = (str(fields.get(key) or "").strip() for key in ("title", "body"))
    # 판매처 이름만 쓴 제목은 본문 첫머리의 행사 내용도 한정한다.
    post = title + (" " if PLATFORM_MENTION_RE.fullmatch(title) else "\n") + body
    for clause in re.split(r"[.!?。！？;\n]", post):
        offers = list(PLATFORM_OFFER_RE.finditer(clause))
        promo = bool(PLATFORM_PROMO_RE.search(clause))
        stores = list(PLATFORM_MENTION_RE.finditer(clause))
        for service in STORE_SERVICE_RE.finditer(clause):
            platforms[service.lastgroup] = platforms.get(service.lastgroup, False) or promo
        for store in stores:
            consuming = re.match(r"(?:에서|로)\s*(?:읽|보|봤|봄|삼|샀)", clause[store.end():])
            if store.lastgroup in {"novelpia", "kakaopage", "naver_series"}:
                consuming = consuming or re.search(r"\d+\s*(?:화|권|편)|읽(?:는|었|음)|봤(?:는데|다|음)",
                                                    clause[store.end():store.end() + 48])
            if (consuming or clause.strip() == store[0] or store[0].replace(" ", "") == "네이버웹소설"
                    or any(store.start() <= offer.end() + 48 and offer.start() <= store.end() + 48 for offer in offers)):
                platforms[store.lastgroup] = platforms.get(store.lastgroup, False) or promo
    return next(iter(platforms.items())) if len(platforms) == 1 else ("", False)


def named_offer_platform(fields: Dict[str, str]) -> str:
    return platform_attribution(fields)[0]


def headline_platform_preference(fields: Dict[str, str]) -> str:
    """제목이 정확히 같은 상품끼리 우열을 가린다. 단순 언급을 행사로 보지 않는다."""
    offer = named_offer_platform(fields)
    if offer:
        return offer
    stores = {match.lastgroup for match in PLATFORM_MENTION_RE.finditer(fields.get("title") or "")}
    return stores.pop() if len(stores) == 1 else ""


def publication_day(value):
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2})(?:[ T]\d{2}:\d{2}.*)?", str(value or "").strip())
    try:
        return date.fromisoformat(match[1]) if match else None
    except ValueError:
        return None


def product_publication_day(product):
    """출처 표시가 없는 기존 L2 날짜는 쓰되, 수정일로 명시된 값은 등록일로 해석하지 않는다."""
    if is_series_modification_source(product.get("first_published_source")):
        return None
    return publication_day(product.get("first_published_at"))


def predates_product(post_day, product, earlier_listings, *, grace_days=60):
    written = publication_day(post_day)
    registered = product_publication_day(product)
    if written is None or registered is None or (registered - written).days < grace_days:
        return False
    return not any(day and day <= written for row in earlier_listings()
                   if (day := product_publication_day(row)))


# --- Wave 39A: 상품이 처음 존재한 날 ---
#
# 세 가지 근거로 그 날짜의 상한을 정한다. 로컬 공식 스냅샷의 등록일, 공식 페이지에서 읽은
# 명시적 최초 공개일, 그리고 생성 순서대로 상품 번호를 매기는 판매처라면
# 이 상품보다 뒤에 번호를 받은 상품들의 등록일이다.

_KST = timezone(timedelta(hours=9))
_DAY_TEXT_RE = re.compile(
    r"(?<!\d)((?:19|20)\d{2})\s*(?:[-./]|년)\s*(\d{1,2})\s*(?:[-./]|월)\s*(\d{1,2})(?!\d)"
    r"(?:\s*일)?(?:\.?\s*(?:T|\s)\s*(\d{1,2}):(\d{2})(?::\d{2}(?:\.\d+)?)?\s*(Z|[+-]\d{2}:?\d{2})?)?")
_DAY_DIGITS_RE = re.compile(r"((?:19|20)\d{2})(\d{2})(\d{2})(?:\d{6})?")
_EARLIEST_PRODUCT_DAY = date(1995, 1, 1)


def _sane_day(day):
    return day if day and _EARLIEST_PRODUCT_DAY <= day <= date(2100, 1, 1) else None


def publication_date_iso(value) -> str:
    """명시된 날짜 값 하나를 `YYYY-MM-DD`로 바꾼다. 아니면 "". 시간대 오프셋이 있는 시각과 epoch는
    한국 시간으로 읽고, 날짜 하나로 정해지지 않는 값은 거절한다."""
    try:
        if isinstance(value, bool) or value is None:
            return ""
        if isinstance(value, (int, float)) or re.fullmatch(r"\d{10}|\d{13}", str(value).strip()):
            number = float(value)
            if not 10 ** 9 <= number < 10 ** 13:
                return ""
            seconds = number / 1000 if number >= 10 ** 11 else number
            day = _sane_day(datetime.fromtimestamp(seconds, _KST).date())
            return day.isoformat() if day else ""
        text = _plain(value)
        digits = _DAY_DIGITS_RE.fullmatch(text)
        if digits:
            day = _sane_day(date(int(digits[1]), int(digits[2]), int(digits[3])))
            return day.isoformat() if day else ""
        found = _DAY_TEXT_RE.fullmatch(text.rstrip(". "))
        if not found:
            return ""
        day = date(int(found[1]), int(found[2]), int(found[3]))
        if found[4] and found[6]:
            offset = found[6]
            shift = timedelta(0) if offset == "Z" else timedelta(
                hours=int(offset[:3]), minutes=int(offset[0] + offset[-2:]))
            stamp = datetime(day.year, day.month, day.day, int(found[4]), int(found[5]), tzinfo=timezone(shift))
            day = stamp.astimezone(_KST).date()
        day = _sane_day(day)
        return day.isoformat() if day else ""
    except (ValueError, OverflowError, OSError):
        return ""


def _key_name(key) -> str:
    return re.sub(r"[^a-z0-9]", "", str(key).casefold())


# 작품이 시작된 때를 나타내는 필드. 최신 회차, 수정, 판매 기간이나 그 종료를 나타내는 필드는
# 이름에 무엇이 더 들어 있든 여기에 포함하지 않는다.
_START_KEYS = frozenset({
    "datepublished", "startdate", "opendt", "opendate", "opendatetime", "startsaledt", "startsaledate",
    "pubdate", "publishdate", "publisheddate", "publishedat", "serialstartdt", "serialstartdate",
    "serialstartdatetime", "firstpublishedat", "firstpublishdate", "firstpublisheddate", "firstepisodedate",
    "firstepisodedt", "firstregdate", "firstregdt", "firstopendt", "firstopendate", "servicestartdate", "servicestartdt",
})
_REGISTRATION_KEYS = frozenset({
    "registdate", "registdt", "regdate", "regdt", "regdatetime", "registerdate", "registereddate", "registeredat",
})
_PUBLISHED_KEYS = frozenset({"datepublished", "pubdate", "publishdate", "publisheddate", "publishedat",
                             "firstpublishedat", "firstpublishdate", "firstpublisheddate", "releasedate", "releasedat"})
_EPISODE_DAY_KEYS = _PUBLISHED_KEYS | {"opendt", "opendate", "opendatetime", "startsaledt", "startsaledate",
                                      "servicestartdate", "servicestartdt"}
_NOT_FIRST_KEY_RE = re.compile(r"updat|modif|last|latest|recent|edit|end|close|expir|free|wait|renew|refresh|crawl|sync")
_PRODUCT_ID_KEYS = frozenset({
    "id", "seriesid", "contentid", "contentsid", "productid", "productno", "novelno", "novelid", "novelkey",
    "bookid", "bookcode", "bookno", "workid", "workno", "originalproductid",
    "productnumber", "productnum", "productidentifier", "productserialnumber",
    "seriesnumber", "contentnumber", "novelnumber", "booknumber", "worknumber",
})
_EPISODE_NUMBER_KEYS = frozenset({
    "episodeno", "episodenumber", "episodenum", "epno", "epnum", "volumeno", "chapterno", "chapternumber",
    "chapternum", "roundno", "episodeseq", "serialno",
})
_EPISODE_TITLE_KEYS = frozenset({"title", "name", "subtitle", "episodetitle", "volumename", "volumetitle", "subject"})
_FIRST_EPISODE_TITLE_RE = re.compile(r"(?<![\d.])(?:제\s*)?0*1\s*(?:화|회|편)(?![\d가-힣]*\s*[~\-–]\s*\d)")
_PRODUCT_ROLES = {"book", "novel", "product", "creativeworkseries", "series", "work", "content", "contents"}
_OTHER_TREE = re.compile(r"recommend|related|similar|ranking|suggest|carousel|banner|comment|review|reply|event|"
                         r"notice|promotion|author|profile|user|rating|itemlist|breadcrumb|추천|댓글|이벤트", re.I)
_EPISODE_TREE = re.compile(r"^(?:episode|chapter|volume|round|serial)(?:s|list|items|data|info)?$")
PUBLICATION_PARSER_VERSION = 14
# 과거 v14 receipt는 공개일 자리 두 곳에 이 문자열을 썼다. 수정일로만 읽는다.
SERIES_FIRST_VOLUME_SOURCE = "first_episode:volumeList.lastVolumeUpdateDate"
SERIES_VOLUME_MODIFIED_SOURCE = "series_volume_modified_date"
_PAGE_SCRIPT_MAX = 3_000_000


def is_series_modification_source(source) -> bool:
    """receipt 접두어, 대소문자, 구분자와 무관하게 필드 이름을 비교한다."""
    return bool(source) and _key_name(str(source).rsplit(":", 1)[-1].rsplit(".", 1)[-1]) in {
        "lastvolumeupdatedate", "seriesvolumemodifieddate",
    }

# 화면에 보이는 행, 접근성 라벨, 기계 판독용 상태에 같은 미공개 검사를 쓴다.
_OWNED_ROW_UNRELEASED_RE = re.compile(
    r"비\s*공개|미\s*공개|초안|삭제|예약|미\s*서비스|서비스\s*종료|"
    r"(?:공개|서비스|판매|대여|연재)\s*(?:이|가|는|를)?\s*(?:중단|중지|정지|불가)|"
    r"(?:공개|서비스|오픈|출시|발매|연재)\s*(?:가|는|를)?\s*"
    r"(?:예정|전(?!체|환|용)|대기|(?:되|하|돼|했|됐)(?:어\s*있)?지\s*(?:않|못)|(?:안|못)\s*(?:된|되|했|함|됨|됐))|"
    r"(?:아직\s*)?(?:안|못)\s*공개(?:된|한|했|함)|"
    r"schedul|draft|unpublish|private|hidden|deleted|pending|reserv|unreleased|coming[ _-]?soon|"
    r"(?:not(?:[ _-]?yet)?|pre|before)[ _-]?(?:public|published|released?|open|start|service|available)|"
    r"(?:no|out[ _-]?of)[ _-]?service|service[ _-]?(?:end|stop|terminat|before)|"
    r"suspend|inactive|unavailable|closed", re.I)


def _unreleased(node):
    for key, value in node.items():
        if not isinstance(value, (bool, int, str)):
            continue
        name = _key_name(str(key).removeprefix("data-"))
        flag = str(value).strip().casefold()
        state = name.removeprefix("is").removesuffix("yn")
        if (state in {"published", "publish", "public", "released", "visible", "open", "service", "serviced", "available"}
                and flag in {"false", "0", "n", "no"}):
            return True
        if (state in {"draft", "scheduled", "private", "hidden", "deleted", "reserved", "unpublished", "unreleased"}
                and flag in {"true", "1", "y", "yes"}):
            return True
        if (name.endswith(("status", "state", "visibility", "statuscode")) and isinstance(value, str)
                and _OWNED_ROW_UNRELEASED_RE.search(flag)):
            return True
    return False


_RELATED_ROWS = re.compile(r"recommend|related|similar|suggest|ranking|carousel|banner|추천|관련|유사", re.I)
# 회차 행에서는 배지나 동작 버튼이 붙어 있어도 단위의 경계로 보지 않는다.
# 해당 음절이 단위가 아닌 합성어는 제외한다.
_NON_UNIT_COMPOUND = r"(?:편집|편의점|화면|화요일|화장실|회복|장면|권역|(?:회전|부대|막대|화질)(?![가-힣]))"
# 인라인 태그 때문에 문장부호 주변뿐 아니라 단어 안에도 공백이 생길 수 있다.
_ENGLISH_ORDINAL = "|".join(r"\s*".join(word) for word in (
    "episode", "ep", "chapter", "chap", "ch", "part", "pt", "volume", "vol",
))
_ACCESSIBLE_ORDINAL = re.compile(
    rf"(?<![\d.,])(?:제\s*)?(\d+)\s*(?!{_NON_UNIT_COMPOUND})(?:화|편|회차|회|부|권|장|막)|"
    rf"(?:회차|에피소드|(?<![a-z0-9])(?:{_ENGLISH_ORDINAL}))[\s.．:：#＃\-‐‑–—－]*(\d+)", re.I)


def _episode_ordinals(text):
    """조회수 같은 카운터는 회차를 나타내지 않는다. 화면 이름과 접근성 이름에 같은 번호 규칙을 쓴다."""
    for match in _ACCESSIBLE_ORDINAL.finditer(text):
        if match[2]:
            # 제목 바로 뒤에 그 행의 날짜가 올 수 있다.
            stamp = _ROW_DAY_RE.match(text, match.start(2))
            if stamp and _row_day(stamp):
                continue
        elif (match.start() == match.start(1) and not re.match(r"[가-힣]", text[match.end():match.end() + 1])
              and re.search(r"(?:조회|댓글|추천|좋아요|전체|총)(?:수)?\s*[:：]?\s*$", text[:match.start()])):
            continue
        yield match[1] or match[2]


def _contradicts_first(numbers):
    return any(not re.fullmatch(r"0*1", str(n)) for n in numbers)


def _row_objects(root):
    """모르는 래퍼 안에 있어도 이 행의 제약을 모은다. 추천 항목의 제약은 모으지 않는다."""
    stack = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            if any(_key_name(k) in {"type", "role", "objecttype", "areacode"} and isinstance(v, str)
                   and _RELATED_ROWS.search(v) for k, v in node.items()):
                continue
            yield node
            stack.extend(v for k, v in node.items() if isinstance(v, (dict, list)) and not _RELATED_ROWS.search(k))


def _episode_link_owner(url, href):
    """뷰어 주소는 경로가 공식 상위 상품까지 밝힐 때만 인정한다."""
    try:
        link = urlsplit(urljoin(url, href))
        match = re.fullmatch(r"(/content/\d+)/viewer/\d+/?|(/\d+)/page/\d+/neSrl/\d+/?|/novel/viewer/(\d+)/\d+/?",
                             link.path, re.I)
        if match and not link.query:
            path = match[1] or match[2] or f"/novel/detail/{match[3]}"
            return canonical_official_url(link._replace(path=path, fragment="").geturl())
    except ValueError:
        pass
    return ""


_ROW_EDIT = re.compile(r"updat|modif|(?:^|[\s_-]|last|recent|date)edit(?:ed|ing|s)?(?=$|[\s_-]|date|time|at)|"
                       r"notice|수정|편집|변경|갱신|공지|업데이트", re.I)
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_HIDDEN_STYLE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.I)
_ORDINAL_ELEMENT = re.compile(r"(?:^|[\s_-])(?:itemNumber|episodeNumber|episodeNo)(?:$|[\s_-])", re.I)
_ITEM_ELEMENT = re.compile(r"(?:^|\s)_?item(?:_[\w-]+)?(?=$|\s)", re.I)
_HIDDEN_CLASS = re.compile(r"(?:^|[\s_-])hidden(?:$|[\s_-])")


def _thumbnail_placeholder(attrs):
    """카카오의 이미지 비율용 여백과 빈 로딩 오버레이. 그 안의 내용은 무시하지 않는다."""
    if set(attrs) == {"aria-hidden", "style"} and attrs["aria-hidden"] == "true":
        return bool(re.fullmatch(r"padding-bottom:\s*\d+(?:\.\d+)?%;?", attrs["style"] or ""))
    classes = (attrs.get("class") or "").split()
    return (set(attrs) == {"class"} and {"absolute", "object-cover", "hidden"} <= set(classes)
            and all(c in {"absolute", "left-0", "top-0", "h-full", "w-full", "select-none",
                          "items-center", "justify-center", "object-cover", "hidden"}
                    or re.fullmatch(r"bg-\[rgb\(var\(--colors-[\w-]+\)_/_\d+%\)\]", c) for c in classes))


class _KakaoHead(HTMLParser):
    """Next.js 상품 제목은 문서 head에서만 읽는다. 스크립트 문자열은 훑지 않는다."""

    def __init__(self):
        super().__init__()
        self.in_head = self.in_title = False
        self.titles = []
        self.links = set()
        self.closed_head = False
        self.invalid = False
        self.inert = 0

    def handle_starttag(self, tag, attrs):
        if tag == "head" and not self.closed_head:
            self.invalid |= self.in_head
            self.in_head = True
        elif tag == "body":
            self.invalid = True
            self.in_head = False
        if not self.in_head:
            return
        if tag in {"template", "noscript", "svg"}:
            self.inert += 1
        data = dict(attrs)
        if tag in {"title", "link", "meta"}:
            self.invalid |= len(data) != len(attrs)
        if tag == "title":
            self.invalid |= self.inert > 0
            self.in_title = True
            self.titles.append("")
        if tag == "link" and "canonical" in (data.get("rel") or "").lower().split():
            self.links.add(canonical_official_url(data.get("href") or ""))
        if tag == "meta" and (data.get("property") or "").lower() == "og:url":
            self.links.add(canonical_official_url(data.get("content") or ""))

    def handle_data(self, data):
        if self.in_head and self.in_title:
            self.titles[-1] += data
        elif self.in_head and re.search(r"<title(?:\s|>)", data, re.I):
            # 단순 HTML 텍스트 변환으로는 스크립트 문구가 상품 제목처럼 보일 수 있다.
            self.invalid = True

    def handle_endtag(self, tag):
        if tag in {"template", "noscript", "svg"}:
            self.inert = max(0, self.inert - 1)
        if tag == "title":
            self.in_title = False
        if tag == "head":
            self.closed_head, self.in_head = True, False


def kakao_detail_title(html_text, url) -> Optional[str]:
    """유형이 확인된 제목을 반환한다. 판매처 메타데이터가 없으면 None, 충돌하면 빈 문자열이다."""
    head = _KakaoHead()
    end = re.search(r"</head\s*>", html_text, re.I)
    if not end:
        return "" if re.search(r"<(?:head|title|link|meta)\b", html_text, re.I) else None
    if end.end() > _PAGE_SCRIPT_MAX:
        return ""
    try:
        head.feed(html_text[:end.end()])
        head.close()
    except (AssertionError, ValueError):
        return ""
    if head.invalid or not head.closed_head or head.in_title or len(head.titles) > 1 or head.links - {url}:
        return ""
    if not head.titles:
        return None
    title = head.titles[0].strip()
    if re.fullmatch(r"[^<>]{2,150}\s+-\s+(?:웹소설|책|국내소설|외국소설)\s*\|\s*카카오페이지", title):
        return title
    # 유형 표시가 없는 문서 제목은 판매처 근거가 되지 않는다. 매체가 충돌하면 대체 경로도 막는다.
    return "" if re.search(r"카카오페이지|웹툰|만화|webtoon", title, re.I) else None


class _ListScope:
    """컨트롤을 바로 바깥 컨테이너와 함께 보관한다. 형제 행을 모두 확인한 뒤에만 평가한다."""

    def __init__(self, attrs, numbers):
        self.attrs = attrs
        self.numbers = numbers
        self.orders = {str(attrs[k]).upper() for k in ("data-order", "data-sort", "data-sort-order") if k in attrs}
        if any(attrs.get(k) == "false" for k in ("aria-pressed", "aria-selected", "data-active")):
            self.orders.add("UNKNOWN")
        self.pages = {str(attrs[k]) for k in ("data-page", "data-current-page", "data-page-no") if k in attrs}
        self.lists = 0
        self.rows = 0
        self.lines = []

    def control(self, attrs, text):
        if attrs.get("aria-current") == "page":
            self.pages.add(text)
        flags = {attrs[k] for k in ("aria-pressed", "aria-selected", "data-active") if k in attrs}
        active = ("true" in flags or "selected" in attrs
                  or re.search(r"(?:^|[\s_-])(?:active|selected)(?:$|[\s_-])", attrs.get("class") or ""))
        orders = {str(attrs[k]).upper() for k in ("data-order", "data-sort", "data-sort-order") if k in attrs}
        label = re.fullmatch(r"((?:첫\s*화|1\s*화|처음)\s*부터|최신(?:\s*화)?\s*(?:순|부터))(?:\s*보기)?", text)
        if not orders and not label:
            return
        self.orders.update(orders)
        if "false" in flags or "disabled" in attrs or attrs.get("aria-disabled") == "true" or not active:
            self.orders.add("UNKNOWN")
        elif label:
            self.orders.add("ASC" if _ASCENDING_ORDER_RE.fullmatch(label[1]) else "DESC")

    def first_ascending(self, parent):
        if (parent.lists != 1 or self.orders | parent.orders != {"ASC"}
                or self.pages | parent.pages != {"1"} or self.rows != len(self.lines)):
            return False
        last_day, last_number = "", 0
        for line in self.lines:
            span = _row_day_span(line)
            if not span or span[0] < last_day:
                return False
            last_day, start, _ = span
            number = re.search(r"(?:\((\d+)\)|(\d+)\s*(?:화|회))\s*$", line[:start])
            if number:
                n = int(number[1] or number[2])
                if (not last_number and n != 1) or n <= last_number:
                    return False
                last_number = n
        return True


class _PageDataScripts(HTMLParser):
    """페이지에 내장된 상품 상태와, 보조 패널 밖에 보이는 라벨·회차 행."""

    _VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
    _BLOCK = {"div", "section", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "p", "dt", "dd", "br"}

    def __init__(self, url):
        super().__init__()
        self.url = url
        self.product_id = _url_product_id(url)
        self.platform = official_product_platform(url)
        self.blocks: list[tuple[str, list[str]]] = []
        self._open = None
        self.visible = []
        self._hidden = []
        self._placeholder = False
        self._script = False
        self._scope = []
        self._lists = []
        self._row = None
        self.episode_rows = []

    def handle_starttag(self, tag, attrs):
        if self._placeholder:
            self._row["blocked"] = True
        # HTMLParser는 중복된 속성 이름을 보존한다. 먼저 dict로 바꾸면 마지막 소유자나 상태만 남는다.
        duplicate = len({k for k, _ in attrs}) != len(attrs)
        attrs = dict(attrs)
        if "aria-hidden" in attrs:
            attrs["aria-hidden"] = (attrs["aria-hidden"] or "").strip().casefold()
        owner_ids = {str(v) for k, v in attrs.items() if k.startswith("data-") and _key_name(k[5:]) in _PRODUCT_ID_KEYS - {"id"}}
        href = str(attrs.get("href") or "").strip() if tag == "a" else ""
        if re.match(r"(?:javascript|mailto|tel):", href, re.I):
            href = ""  # 스크립트 핸들러는 주소를 나타내지 않는다
        # Wave 40A: 스크립트로 페이지를 그리는 판매처는 블록과 행의 라벨을 JSON data 속성에 둔다.
        area, labelled = "", ""
        numbers = {str(v) for k, v in attrs.items()
                   if k.startswith("data-") and _key_name(k[5:]) in _EPISODE_NUMBER_KEYS}
        labels = [attrs.get(k) or "" for k in ("aria-label", "alt", "title")]
        restricted = any(_OWNED_ROW_UNRELEASED_RE.search(text) for text in labels)
        for text in labels:
            numbers.update(_episode_ordinals(text))
        structured = set()
        for key, value in attrs.items():
            if key.startswith("data-") and isinstance(value, str) and value.lstrip().startswith(("{", "[")):
                if len(value) > _PAGE_SCRIPT_MAX:
                    restricted = True
                    continue
                try:
                    label = json.loads(value)
                except (ValueError, RecursionError):
                    restricted |= key == "data-nelo"
                    continue
                structured.add(key)
                for data in _row_objects(label):
                    restricted = restricted or _unreleased(data) or any(
                        _ROW_EDIT.search(_CAMEL_BOUNDARY.sub(" ", k)) for k in data if not _RELATED_ROWS.search(k))
                    owner_ids.update(str(v) for k, v in data.items()
                                     if _key_name(k) in _PRODUCT_ID_KEYS - {"id"} and v is not None)
                    numbers.update(str(v) for k, v in data.items() if _key_name(k) in _EPISODE_NUMBER_KEYS)
                    for k, v in data.items():
                        if _key_name(k) in _EPISODE_TITLE_KEYS and isinstance(v, str):
                            numbers.update(_episode_ordinals(v))
                if isinstance(label, dict):
                    area = area or str(label.get("area_code") or "")
                    if tag != "a" and isinstance(label.get("href"), str):
                        labelled = labelled or label["href"].strip()
        episode_owner = _episode_link_owner(self.url, href) if href else ""
        linked_product = ""
        if href:
            try:
                linked_product = canonical_official_url(urljoin(self.url, href))
            except ValueError:
                pass
        blocked_link = bool(href and linked_product != self.url and episode_owner != self.url)
        # 카운터는 자기 하위 트리만 숨긴다. 행의 나머지에서 모순되는 근거를 계속 확인한다.
        labelled_owner = _episode_link_owner(self.url, labelled) if labelled else ""
        semantic = " ".join(f"{k} {v}" for k, v in attrs.items()
                            if k not in {"href", "src", "style"} and k not in structured)
        classes = attrs.get("class") or ""
        if self.platform == "kakaopage":
            # 이 유틸리티 클래스는 넘친 부분을 자르거나 포커스 윤곽선을 없앨 뿐 요소를 숨기지 않는다.
            classes = " ".join(c for c in classes.split() if c not in {"overflow-hidden", "focus:outline-hidden"})
        hard = bool(duplicate or tag in {"style", "nav", "footer", "aside", "template", "noscript"}
                    or blocked_link or owner_ids - {self.product_id} or _unreleased(attrs)
                    or (labelled_owner and labelled_owner != self.url)
                    or "hidden" in attrs or attrs.get("aria-hidden") == "true"
                    or _HIDDEN_STYLE.search(attrs.get("style") or "")
                    or _HIDDEN_CLASS.search(classes)
                    or (self.platform in {"kakaopage", "munpia", "novelpia"}
                        and (restricted or _ROW_EDIT.search(_CAMEL_BOUNDARY.sub(" ", semantic))))
                    or re.search(r"(?:^|[\s_-])(?:draft|scheduled|unpublished|deleted|private)(?:$|[\s_-])", str(attrs.get("class") or ""), re.I))
        soft = (any(_OTHER_TREE.search(str(attrs.get(k) or "")) for k in ("id", "class", "aria-label", "role"))
                or bool(area and _OTHER_TREE.search(area)))
        if not self._hidden and tag == "li" and self._lists:
            self._lists[-1].rows += 1
        if self._hidden or hard or soft:
            if not self._hidden and self._row is None and labelled_owner == self.url and self._scope:
                # 소유가 확인된 첫 노드 자체가 거부 표지를 달고 있을 수 있다. 형제까지 한 단위로 막는다.
                self._row = dict(depth=len(self._scope), start=self._scope[-1][3], owned=True, blocked=True)
            if self._row is not None:
                counter = (re.search(r"comment[-_ ]?count", semantic, re.I)
                           or re.fullmatch(r"댓글(?:\s*수)?\s*[\d,]+(?:개|건)?", attrs.get("aria-label") or ""))
                if (not self._hidden and not duplicate and hard and not soft and self.platform == "kakaopage"
                        and tag == "div" and self._row["owned"] and self._lists
                        and "image-container" in (self._lists[-1].attrs.get("class") or "").split()
                        and _thumbnail_placeholder(attrs)):
                    self._placeholder = True
                elif hard or (soft and not counter):
                    self._row["blocked"] = True
                self._row["secondary"] = True
            if tag not in self._VOID:
                self._hidden.append(tag)
            return
        if tag in self._BLOCK:
            self.visible.append("\n")
        _, owner, listing, _ = self._scope[-1] if self._scope else ("", False, False, 0)
        own_table = self.platform == "naver_series" and str(attrs.get("id") or "") == "volumeList"
        owner = owner or bool(owner_ids) or own_table
        listing = listing or own_table or bool(re.search(r"episode[-_ ]?list", area, re.I)) or any(
            re.search(r"(?:episode|chapter)[-_ ]?(?:list|table)|(?:회차|에피소드)\s*목록",
                      str(attrs.get(k) or ""), re.I) for k in ("id", "class", "aria-label"))
        if tag not in self._VOID:
            self._scope.append((tag, owner, listing, len(self.visible)))
            if tag in {"ul", "ol"} and self._lists:
                self._lists[-1].lists += 1
            self._lists.append(_ListScope(attrs, numbers))
        # 같은 문피아 항목 안에서 상태 아이콘이나 회차 번호가 라벨 붙은 뷰어 링크보다 먼저 올 수 있다.
        item = self.platform == "munpia" and tag == "div" and listing and _ITEM_ELEMENT.search(attrs.get("class") or "")
        if self._row is None and (tag in {"li", "tr"} or item or episode_owner == self.url):
            self._row = dict(depth=len(self._scope), start=len(self.visible), owned=owner and listing, blocked=False)
        elif (self._row is None and labelled and tag not in self._VOID and len(self._scope) >= 2
              and labelled_owner == self.url):
            # 라벨이 붙은 요소에는 회차 이름이 있고, 그 부모가 날짜까지 담은 행이다.
            self._row = dict(depth=len(self._scope) - 1, start=self._scope[-2][3], owned=True, blocked=False)
        if self._row is not None and (episode_owner == self.url or labelled_owner == self.url):
            self._row["owned"] = True
        if self._row is not None and self.platform in {"munpia", "kakaopage", "novelpia"}:
            # 뷰어가 먼저 열린 번호 행의 첫 자식일 수 있다.
            index = self._row["depth"] - 1
            outer = self._lists[index]
            self._row.setdefault("numbers", set()).update(outer.numbers, numbers)
            if "days" not in self._row:
                self._row["days"] = set(_row_date_constraints(self._scope[index][0], outer.attrs))
            if attrs is not outer.attrs:
                self._row["days"].update(_row_date_constraints(tag, attrs))
        if tag != "script":
            return
        self._script = True
        mime = str(attrs.get("type") or "").lower().split(";")[0].strip()
        if mime == "application/ld+json":
            self._open = ("jsonld", [])
        elif mime == "application/json" or str(attrs.get("id") or "") == "__NEXT_DATA__":
            self._open = ("json", [])
        else:
            self._open = None
        if self._open:
            self.blocks.append(self._open)

    def handle_endtag(self, tag):
        if self._hidden:
            if tag in self._hidden:
                del self._hidden[len(self._hidden) - 1 - self._hidden[::-1].index(tag):]
            if not self._hidden:
                self._placeholder = False
            return
        if self._scope and self._scope[-1][0] == tag:
            node = self._lists[-1]
            start = self._scope[-1][3]
            if (self.platform == "kakaopage" and self._row is not None and tag == "span"
                    and len(self.visible) == start + 2 and re.fullmatch(r"[1-9]\d{0,2}\s*쪽", self.visible[start].strip())):
                # 마침표로 끝나는 날짜 뒤에는 별도 쪽수 표시만 올 수 있다.
                self._row["page_counter"] = start
            if self._row is not None and _ORDINAL_ELEMENT.search(node.attrs.get("class") or ""):
                ordinal = re.sub(r"\s+", "", "".join(self.visible[start:])).rstrip(".")
                self._row.setdefault("numbers", set()).add(ordinal)
            if (self.platform == "kakaopage" and self._row is None and len(self._lists) >= 2
                    and tag in {"button", "span", "a", "div", "option", "select"}):
                text = "".join(self.visible[start:]).strip() if len(self.visible) - start <= 6 else ""
                if tag == "option":
                    # option은 select에 속한다. 선택되지 않은 형제나 다른 구역은 판단에 넣지 않는다.
                    if "selected" in node.attrs or node.attrs.get("aria-selected") == "true":
                        for i in range(len(self._scope) - 2, -1, -1):
                            if self._scope[i][0] == "select":
                                value = str(node.attrs.get("value")).upper()
                                if value in {"ASC", "DESC"}:
                                    self._lists[i].orders.add(value)
                                self._lists[i].control(node.attrs, text)
                                break
                            if self._scope[i][0] != "optgroup":
                                break
                elif tag == "select":
                    self._lists[-2].orders.update(node.orders)
                else:
                    self._lists[-2].control(node.attrs, text)
            if self._row is not None and self._row["depth"] == len(self._scope):
                row = self._row
                self._row = None
                if "page_counter" in row:
                    pos = row["page_counter"]
                    before = _line_text("".join(self.visible[row["start"]:pos]))
                    after = _line_text("".join(self.visible[pos + 1:]))
                    if before.endswith(".") and after in {"", "무료"}:
                        span = _row_day_span(before)
                        if span and span[2] == len(before):
                            self.visible[pos] = ""
                line = _line_text("".join(self.visible[row["start"]:])) if row["owned"] and not row["blocked"] else ""
                # 속성의 날짜는 화면에 보이는 날짜를 거부할 수 있지만, 그것만으로 날짜를 정하지는 못한다.
                if line and (not row.get("days") or row["days"] == {_row_day(d) for d in _ROW_DAY_RE.finditer(line)}):
                    order = None
                    if (self.platform == "kakaopage" and tag == "li" and len(self._lists) >= 3
                            and self._scope[-2][0] in {"ul", "ol"}):
                        parent, listing = self._lists[-3:-1]
                        if listing.rows == 1:
                            order = listing, parent
                        listing.lines.append(line)
                    self.episode_rows.append((row["start"], line, row.get("numbers"), order))
                if row["blocked"] or row["owned"] or row.get("secondary"):
                    # 소유가 확인됐거나 거부된 행을 정밀도가 낮은 일반 텍스트 파서로 다시 해석하지 않는다.
                    del self.visible[row["start"]:]
                    self.visible.append("\n")
            self._scope.pop()
            self._lists.pop()
        if tag == "script":
            self._open = None
            self._script = False
        if tag in self._BLOCK:
            self.visible.append("\n")

    def handle_data(self, data):
        if self._hidden:
            if self._placeholder and data.strip():
                self._row["blocked"] = True
            return
        if self._open is not None:
            self._open[1].append(data)
        elif not self._script:
            self.visible.append(data)
            self.visible.append(" ")


def _url_product_id(url: str) -> str:
    parts = urlsplit(canonical_official_url(url) or str(url or ""))
    numbers = re.findall(r"\d+", parts.path + "?" + parts.query)
    return numbers[-1] if numbers else ""


def _first_published_from_page_data(html_text: str, url: str) -> list[tuple[str, str]]:
    """페이지에 내장된 JSON의 (날짜, 출처) 후보. 모두 이 상품에 묶인 것만 받는다. 페이지 자체를 설명하는
    JSON-LD, 상품 자신의 ID를 가진 객체, 또는 상품의 첫 회차다."""
    url = canonical_official_url(url)
    product_id = _url_product_id(url)
    if not product_id:
        return []
    found: list[tuple[str, str]] = []
    reader = _PageDataScripts(url)
    unavailable = False
    try:
        reader.feed(str(html_text or ""))
        reader.close()
    except (AssertionError, ValueError):
        return found

    def days(node, keys, source):
        for key, value in node.items():
            name = _key_name(key)
            if name in keys and not _NOT_FIRST_KEY_RE.search(name) and not isinstance(value, (dict, list)):
                day = publication_date_iso(value)
                if day:
                    found.append((day, f"{source}:{key}"))

    def first_episode(node) -> bool:
        if any(_contradicts_first(_episode_ordinals(v)) for k, v in node.items()
               if _key_name(k) in _EPISODE_TITLE_KEYS and isinstance(v, str)):
            return False
        numbered = [value for key, value in node.items() if _key_name(key) in _EPISODE_NUMBER_KEYS]
        if numbered:
            return all(str(value).strip() == "1" for value in numbered)
        bare = [value for key, value in node.items() if _key_name(key) == "no" and not isinstance(value, (dict, list, bool))]
        titles = [str(value) for key, value in node.items() if _key_name(key) in _EPISODE_TITLE_KEYS and isinstance(value, str)]
        return bool(bare and str(bare[0]).strip() == "1" and any(_FIRST_EPISODE_TITLE_RE.search(t) for t in titles))

    def page_links(node):
        for key in ("url", "@id", "mainEntityOfPage", "canonicalUrl", "productUrl"):
            if key in node:
                value = node[key]
                if isinstance(value, dict):
                    value = value.get("@id") or value.get("url")
                yield canonical_official_url(urljoin(url, value)) if isinstance(value, str) and value.strip() else ""

    def roles(node):
        return {_key_name(v) for k, value in node.items() if _key_name(k) in {"type", "role", "objecttype", "typename"}
                for v in (value if isinstance(value, list) else [value]) if isinstance(v, str)}

    def walk(node, depth=0, *, field="", owner=False, episodes=False):
        nonlocal unavailable
        if depth > 40:
            return
        if isinstance(node, list):
            for item in node[:400]:
                walk(item, depth + 1, field=field, owner=owner, episodes=episodes)
            return
        if not isinstance(node, dict):
            return
        types = roles(node)
        if any(_OTHER_TREE.search(t) for t in types) or any(
                _key_name(k) in {"commentid", "commentno", "eventid", "eventno", "reviewid", "replyid"} for k in node):
            return
        if types - _PRODUCT_ROLES and not (owner and episodes and types <= {"episode", "chapter", "volume", "round", "serial"}):
            return
        product_role = field in _PRODUCT_ROLES or bool(types & _PRODUCT_ROLES)
        ids = {str(v).strip() for k, v in node.items() if _key_name(k) in _PRODUCT_ID_KEYS
               and (_key_name(k) != "id" or product_role)}
        links = set(page_links(node))
        if ids - {product_id} or links - {url}:
            return
        is_product = product_role and (ids == {product_id} or links == {url})
        if product_role and not is_product:
            return
        if _unreleased(node):
            if is_product or (owner and episodes and first_episode(node)):
                unavailable = True
            return
        if is_product:
            days(node, _START_KEYS | _REGISTRATION_KEYS, "page_data")
        elif owner and episodes and first_episode(node):
            explicit = any(_key_name(key) in _PUBLISHED_KEYS for key in node)
            days(node, _PUBLISHED_KEYS if explicit else _EPISODE_DAY_KEYS, "first_episode")
        for key, value in node.items():
            child = _key_name(key)
            if _OTHER_TREE.search(str(key)):
                continue
            episode_list = bool(_EPISODE_TREE.fullmatch(child))
            trusted_wrapper = child in {"props", "pageprops", "page", "state", "dehydratedstate", "queries", "query",
                                        "data", "result", "detail", "contenthomeoverview"}
            # 결속된 작품에서 그 작품의 회차 모음으로만 내려간다.
            if owner or is_product:
                if episode_list:
                    walk(value, depth + 1, field=child, owner=True, episodes=True)
                elif episodes and child in {"items", "nodes", "edges", "node"}:
                    walk(value, depth + 1, field=child, owner=True, episodes=True)
            elif trusted_wrapper or child in _PRODUCT_ROLES or (
                    isinstance(value, dict) and roles(value) and roles(value) <= _PRODUCT_ROLES):
                walk(value, depth + 1, field=child)

    def about_this_page(node) -> bool:
        kinds = roles(node)
        return bool(kinds and kinds <= _PRODUCT_ROLES and set(page_links(node)) == {url})

    for kind, chunks in reader.blocks:
        raw = "".join(chunks).strip()
        if not raw or len(raw) > _PAGE_SCRIPT_MAX:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if kind == "jsonld":
            roots = data if isinstance(data, list) else [data]
            roots = [g for root in roots if isinstance(root, dict) and not roles(root) - _PRODUCT_ROLES
                     for g in (root["@graph"] if isinstance(root.get("@graph"), list) else [root])]
            for root in roots:
                if isinstance(root, dict) and about_this_page(root):
                    if _unreleased(root):
                        unavailable = True
                    else:
                        days(root, _START_KEYS, "json_ld")
        else:
            walk(data)
    visible = "".join(reader.visible)
    section = _SECONDARY_HEADING.search(visible)
    cutoff = len(reader.visible)
    if section:
        cutoff = next((i for i, end in enumerate(accumulate(map(len, reader.visible))) if end > section.start()), cutoff)
        visible = visible[:section.start()]
    found.extend(first_published_from_text(visible))
    for start, line, numbers, order in reader.episode_rows:
        if start >= cutoff:
            break
        # 첫 회차가 아닌 번호가 명시돼 있으면 직접 추론과 오름차순 목록 추론을 모두 막는다.
        if _contradicts_first(_episode_ordinals(line)) or _contradicts_first(numbers or ()):
            continue
        if reader.platform in {"munpia", "kakaopage", "novelpia"} and numbers:
            if reader.platform == "novelpia" and not _OWNED_FIRST_ROW_RE.match(line):
                # 목록에 명시된 번호는 화면의 EP.1 제목과 일치해야 한다.
                line = re.sub(r"^EP\.?\s*0*1(?:\.|\s)\s*(?=[가-힣A-Za-z])", "1화 ", line, flags=re.I)
            if reader.platform == "munpia":
                line = "1화 " + re.sub(r"^1\s*\.\s*", "", line)
                # 조회수 뒤에 짝으로 오는 카운터만 뺀다. 자유 형식 제목이나 그 뒤의 배지는 건드리지 않는다.
                line = re.sub(r"(\s조회(?:수)?\s+\d[\d,]*)\s+좋아요\s+\d[\d,]*\s+글자수\s+\d[\d,]*쪽(?=\s|$)",
                              r"\1", line)
        if reader.platform == "kakaopage":
            # 회차마다 "편"을 붙이는 판매처가 있다. 권·부 번호, 괄호 부제,
            # 범위는 회차 번호로 보지 않는다.
            if re.match(r"^(?:제\s*)?0*1편[.]\s+[가-힣A-Za-z]", line):
                if len(re.findall(r"\d+\s*(?:편|화|회|권|부|장)", line)) != 1:
                    continue
                line = re.sub(r"^(?:제\s*)?0*1편[.]", "1화.", line)
            # 쪽수는 날짜 뒤의 별도 요소에 적힌다. 날짜에 이어진 숫자를
            # 나누거나 두 번째 공개 라벨을 받아들이지 않는다.
            line = re.sub(r"(?<=\d)\s+[1-9]\d{0,2}\s*쪽(?=(?:\s+무료)?$)", "", line)
        ascending = bool(order and order[0].first_ascending(order[1]))
        day = owned_first_episode_day(line, first_of_ascending=ascending)
        if day:
            found.append((day, "owned_first_episode_row"))
            continue
        if reader.platform in {"kakaopage", "munpia", "novelpia"}:
            continue
        if (not re.match(r"^(?:(?:제\s*)?0*1\s*화|첫\s*화)", line)
                or re.search(r"등록|regist|reg[_ -]?(?:date|dt)|저장|저작", line, re.I)):
            continue
        for day, source in first_published_from_text(line):
            if source in {"first_episode_row", "page_label:첫화공개일", "page_label:1화공개일"}:
                found.append((day, "owned_first_episode_row"))
    if unavailable:
        return [(day, source) for day, source in found if not _episode_date(source)]
    return found


_FIRST_DAY_LABEL = (r"(?:(?P<explicit>작품\s*등록일|최초\s*등록일|첫\s*등록일|첫\s*연재일|첫\s*연재|최초\s*연재일|연재\s*시작일|"
                    r"연재\s*시작|연재\s*개시일?|첫\s*화\s*(?:공개|등록)일|1\s*화\s*(?:공개|등록)일|첫\s*공개일|최초\s*공개일)"
                    r"|(?P<bare>등록일))")
_LABEL_DAY = r"((?:19|20)\d{2}\s*(?:[-./]|년)\s*\d{1,2}\s*(?:[-./]|월)\s*\d{1,2})(?!\d)"
_FIRST_DAY_LABEL_RE = re.compile(r"(?<![가-힣A-Za-z0-9])" + _FIRST_DAY_LABEL + r"(?P<gap>\s*[:：|]?\s*)" + _LABEL_DAY)
# 같은 단어라도 이 말들 뒤에 오면 최신 회차, 수정, 개별 댓글이나 공지처럼 다른 사건을 가리킨다.
_OTHER_EVENT_BEFORE_LABEL_RE = re.compile(
    r"(?:최근|최종|최신|마지막|수정|갱신|업데이트|변경|댓글|답글|리뷰|공지|회차|게시글|글|기다무|이벤트|작성자?|회원|"
    r"updated?[_ ]?at|modified|created[_ ]?at)\s*[:：|]?\s*$", re.I)
_UNPUBLISHED_ROW = re.compile(_OWNED_ROW_UNRELEASED_RE.pattern + r"|댓글|답글|리뷰", re.I)
_SECONDARY_HEADING = re.compile(
    r"(?m)^\s*(?:#{1,6}\s*)?(?:추천\s*작품|관련\s*작품|이\s*작품과\s*함께|함께\s*(?:읽으면|보면)\s*좋은\s*(?:작품|책|소설)|"
    r"(?:작품\s*)?(?:댓글|리뷰)(?:\s*(?:목록|쓰기|\d+개?))?|이벤트)\s*[:：]?\s*$")
_FIRST_EPISODE_ROW_RE = re.compile(
    r"^.{0,60}?(?<![\d.])(?:제\s*)?0*1\s*화(?![\d가-힣]).{0,40}?" + _LABEL_DAY + r"\.?\s*$")
_FIRST_EPISODE_ROW_NOISE_RE = re.compile(
    r"총|전체|무료|까지|부터|이벤트|업데이트|최근|최신|최종|수정|갱신|변경|작성|댓글|답글|리뷰|공지|기다무|"
    r"updat|modif|creat|edit|comment|\d\s*(?:부|권|시즌|기)\s|(?<![\d.])(?!0*1\s*화)\d+\s*화", re.I)


_ROW_DAY_RE = re.compile(
    r"(?<![\d.])(?:" + _LABEL_DAY + r"|(\d{2})\s*\.\s*(\d{2})\s*\.\s*(\d{2}))(?!\d|\s*\.\d)(?:\s*\.)?")
_ROW_NUMERIC_CONTINUATION = re.compile(r"\s+(?=\d)(?!\d{1,3}(?:,\d{3})+(?![\d,])|\d+(?:만|건|개))")
_ROW_DAY_LABEL_RE = re.compile(r"(?:공개|등록|연재|발행|출시|발매)\s*일[자시]?\s*[:：|]?\s*")
_ROW_COMPACT_DAY_RE = re.compile(r"\d{8}(?!\d|\.\d)")
_OWNED_FIRST_ROW_RE = re.compile(r"^.{0,60}?(?<![\d.])(?:제\s*)?0*1\s*(?:화|회)(?![\d가-힣])")
_OWNED_ROW_NOISE_RE = re.compile(
    r"총|전체|까지|부터|이벤트|업데이트|최근|최신|최종|수정|갱신|변경|작성|등록|저장|댓글|답글|리뷰|공지|기다무|"
    r"updat|modif|creat|edit|comment|regist|\d\s*(?:부|권|시즌|기)\s|"
    rf"(?<![\d.])(?!0*1\s*(?:화|회))\d+\s*(?!{_NON_UNIT_COMPOUND})(?:화|회)(?!차)", re.I)


_ASCENDING_ORDER_RE = re.compile(r"(?:첫\s*화|1\s*화|처음)\s*부터")


def _row_day(stated):
    if stated[1]:
        return publication_date_iso(stated[1])
    # 띄어 쓴 네 번째 숫자도 모호하다. 전체 날짜가 반복된 경우는 따로 확인한다.
    if stated[0].endswith("."):
        more = _ROW_NUMERIC_CONTINUATION.match(stated.string, stated.end())
        if more and not _ROW_DAY_RE.match(stated.string, more.end()):
            return ""
    day = publication_date_iso(f"20{stated[2]}-{stated[3]}-{stated[4]}")
    return day if day <= datetime.now(_KST).date().isoformat() else ""


def _label_day_constraints(text):
    """공개 라벨은 자기 값에만 연결한다. 같은 행의 뒤쪽 날짜와는 연결하지 않는다."""
    for label in _ROW_DAY_LABEL_RE.finditer(text):
        if not _ROW_DAY_RE.match(text, label.end()):
            # 붙여 쓴 날짜는 라벨 뒤에서만 의미가 있다. 숫자만 있는 카운터는 날짜가 아니다.
            compact = _ROW_COMPACT_DAY_RE.match(text, label.end())
            yield publication_date_iso(compact[0]) if compact else ""


def _row_day_span(line):
    """화면에 보이는 같은 날짜가 바로 이어 반복될 때만 한 구간으로 본다."""
    if len(line) > 200:
        return None
    dates = _ROW_DAY_RE.finditer(line)
    first = next(dates, None)
    if not first or not (day := _row_day(first)) or any(d != day for d in _label_day_constraints(line)):
        return None
    end = first.end()
    for other in dates:
        gap = line[end:other.start()].strip()
        if _row_day(other) != day or (gap and (not _ROW_DAY_LABEL_RE.fullmatch(gap) or _OWNED_ROW_NOISE_RE.search(gap))):
            return None
        end = other.end()
    return day, first.start(), end


def _row_date_constraints(tag, attrs):
    """날짜를 본문과 따로 모아 접근성용으로 반복된 날짜를 두 번째 사건으로 보지 않는다."""
    if tag == "time" and attrs.get("datetime"):
        yield publication_date_iso(attrs["datetime"])
    for key in ("aria-label", "title", "alt"):
        text = attrs.get(key) or ""
        for stated in _ROW_DAY_RE.finditer(text):
            stamp = _DAY_TEXT_RE.match(text, stated.start()) if stated[1] else None
            yield publication_date_iso(stamp[0]) if stamp else _row_day(stated)
        yield from _label_day_constraints(text)


def owned_first_episode_day(line: str, *, first_of_ascending: bool = False) -> str:
    """Wave 40A: 상품 자체 회차 목록의 행에서 읽은 첫 회차의 날짜. 없으면 "".

    행은 뷰어 주소나 상품 목록을 통해 이미 상품에 결속돼 있다. 행은 첫 회차로 시작해야 하고
    (독립적으로 확인한 번호는 DOM reader가 회차 라벨로 바꾼다) 날짜를 정확히 하나만 밝혀야 한다.
    날짜는 네 자리 연도나 `YY.MM.DD` 형식이다. 날짜 앞에는 다른 회차, 수정, 공지, 댓글을 가리키는 말이
    없어야 하고, 행 어디에도 미공개 표시가 없어야 한다. 날짜 뒤에는 카운터와 무료 배지만 올 수 있다.

    `first_of_ascending`: 행이 목록의 첫 항목이고 페이지가 첫 회차부터 순서대로 보여 준다는 뜻이다.
    이때는 장 제목만 있는 회차도 첫 회차로 받아들인다."""
    line = str(line or "")
    if (len(line) > 200 or not (first_of_ascending or _OWNED_FIRST_ROW_RE.match(line))
            or _contradicts_first(_episode_ordinals(line))
            or _OWNED_ROW_UNRELEASED_RE.search(line) or _ROW_EDIT.search(line)):
        return ""
    span = _row_day_span(line)
    if not span:
        return ""
    day, start, end = span
    head = line[:start]
    tail = line[end:].lstrip(". ").strip()
    if _OWNED_ROW_NOISE_RE.search(head) or any(
            not re.fullmatch(r"무료|조회(?:수)?|댓글(?:수)?|\d[\d,]*(?:만|건|개)?", token) for token in tail.split()):
        return ""
    return day


def series_detail_title(value):
    """상세 페이지와 권 목록에 같은 판매처 접미사 규칙을 쓴다."""
    return re.sub(r"\s*[-:：|]\s*네이버\s*시리즈\s*$", "", _plain(value)).strip()


_SERIES_OWNER_KEYS = {"product", "productinfo", "productdetail", "productdata", "parentproduct",
                      "ownerproduct", "seriesproduct", "novelproduct"}
_SERIES_START_KEYS = (_EPISODE_DAY_KEYS - _PUBLISHED_KEYS) | {
    "servicestartdatetime", "startdate", "serialstartdate", "serialstartdt", "serialstartdatetime",
    "firstopendate", "firstopendt",
}


def _series_owner_matches(node, product, shown, starts, *, depth=0):
    """명시된 상품 소유 관계만 따른다. 관련·추천 상품은 별개다."""
    if not isinstance(node, dict) or depth > 5:
        return False
    bound = False
    if starts is not None and _unreleased(node):
        return False
    for key, value in node.items():
        key = _key_name(key)
        if key in _SERIES_OWNER_KEYS:
            if not _series_owner_matches(value, product, shown, starts, depth=depth + 1):
                return False
            bound = True
        elif key in _PRODUCT_ID_KEYS and (depth or key != "id") and value is not None:
            if str(value) != product:
                return False
            bound = True
        elif key == "productname" or (depth and key in {"name", "title"}):
            if not isinstance(value, str) or re.sub(r"\s+", "", series_detail_title(value)) != shown:
                return False
            bound = True
        elif starts is not None:
            if (key == "producttypecode" and value != "NOVEL" or key == "sortordertype" and value != "ASC"
                    or key == "serial" and value is not True):
                return False
            if key in _SERIES_START_KEYS and value is not None:
                day = publication_date_iso(value)
                if not day:
                    return False
                starts.append(day)
    return not depth or bound


class _SeriesDetail(HTMLParser):
    """JavaScript를 실행하지 않고 상세 페이지 자체의 카탈로그 번호와 title_no를 읽는다."""

    def __init__(self):
        super().__init__()
        self.canonical = []
        self.products = []
        self.script = False
        self.inert = 0
        self.invalid = False

    def handle_starttag(self, tag, attrs):
        if tag in {"noscript", "template"}:
            self.inert += 1
        if self.inert:
            return
        if tag in {"link", "script"} and len({key for key, _ in attrs}) != len(attrs):
            self.invalid = True
            return
        attrs = dict(attrs)
        self.script = tag == "script" and attrs.get("type") == "text/javascript" and "src" not in attrs
        if tag == "link" and attrs.get("rel") == "canonical":
            self.canonical.append(attrs.get("href"))

    def handle_endtag(self, tag):
        if tag in {"noscript", "template"}:
            self.inert = max(0, self.inert - 1)
        self.script = False

    def handle_data(self, data):
        if self.script and (block := re.match(
                r"\s*(?://[^\n]*\n\s*)?var\s+ghtProductInfo\s*=\s*\{([^{}]{1,4096})\}\s*;", data)):
            self.products.append(block[1])

    def parent(self, html, url, product):
        if not html or len(html) > _PAGE_SCRIPT_MAX:
            return ""
        try:
            self.feed(html)
            self.close()
        except (AssertionError, ValueError):
            return ""
        if self.invalid or self.canonical != [url] or len(self.products) != 1:
            return ""
        block = self.products[0]
        if (any(block.count(key) != 1 for key in ("sService", "nProductNo", "originalProductId"))
                or re.findall(r"""["']sService["']\s*:\s*["'](\w+)["']""", block) != ["novel"]
                or re.findall(r"""["']nProductNo["']\s*:\s*(\d+)\s*(?=,|$)""", block) != [product]):
            return ""
        originals = re.findall(r"""["']originalProductId["']\s*:\s*["']([1-9]\d*)["']""", block)
        return originals[0] if len(originals) == 1 else ""


def _series_volume_owner(node, parent, product, ordinal, seen):
    """Level 2 productNo는 권을 가리킨다. 그 상위 상품이 상세 페이지의 originalProductId와 같아야 한다."""
    child = node.get("productNo")
    if (not parent or node.get("productLevel") != 2 or str(node.get("upperProductNo")) not in {"0", product}
            or node.get("upperOriginalProductId") != parent or type(child) is not int or child <= 0
            or str(child) == product or child in seen or node.get("seriesYn") != "Y"
            or str(node.get("volumeNo")) != str(ordinal) or str(node.get("seriesNo")) != str(ordinal)
            or node.get("originalProductId") != str(ordinal)
            or node.get("detailPCPageUrlByNstoreKey") !=
            f"https://series.naver.com/novel/volumeDetail.series?productNo={child}"):
        return None
    seen.add(child)
    # 이 두 필드만 권 범위다. 그 밖의 ID, 중첩된 소유자, 거부 조건은 그대로 적용한다.
    owner = {k: v for k, v in node.items() if k not in {"productNo", "originalProductId"}}
    # 실제 DTO는 주문 가능한 무료 회차에서도 null인 serviceYn을 service=false로 내보낸다.
    # 명시된 N, 빠진 플래그, 다른 필드의 부정 상태는 예외로 인정하지 않는다.
    if (node.get("service") is False and "serviceYn" in node and node["serviceYn"] is None
            and node.get("freeYn") == "Y" and any(
                node.get(k) is True and node.get(k + "Yn") == "Y" for k in ("salePossible", "lendingPossible"))):
        del owner["service"]
    return owner


def _series_orderable(row):
    """값이 쌍으로 있으면 긍정인 쌍이 필요하다. 예전 목록에는 Y/N 플래그만 있다."""
    pairs = []
    for key in ("salePossible", "lendingPossible"):
        if key not in row or key + "Yn" not in row:
            continue
        flag = row[key + "Yn"]
        if flag not in ("Y", "N") or row[key] is not (flag == "Y"):
            return False
        pairs.append(row[key])
    return any(pairs) if pairs else row.get("salePossibleYn") == "Y" or row.get("lendingPossibleYn") == "Y"


def _series_first_label(row, child_product):
    label = str(row.get("volumnNameText") or "").strip()
    other = row.get("volumeName")
    if other is not None and (
            not isinstance(other, str) or _OWNED_ROW_NOISE_RE.search(other) or _ROW_EDIT.search(other)
            or _OWNED_ROW_UNRELEASED_RE.search(other)
            or any(not re.fullmatch(r"0*1", m[1] or m[2]) for m in _ACCESSIBLE_ORDINAL.finditer(other))):
        return False
    if re.fullmatch(r"(?:제\s*)?0*1\s*(?:화|회)", label):
        return True
    # Level 2 회차는 두 이름 필드에 번호가 붙은 부제 전체를 반복할 수 있다.
    # 앞에 회차 번호가 없으면 장 접미사 "(1)"을 회차로 올려 읽지 않는다.
    return (child_product and other == label
            and bool(re.fullmatch(r"1화[.:]?\s+[가-힣A-Za-z][가-힣A-Za-z ]{0,48}(?:\s*\(1\))?", label)))


def _series_volume_dates(url, payload, detail_title, detail_html=""):
    """보조 목록을 검증된 제목에 묶고, 제공된 상품 ID가 하나라도 충돌하면 거절한다."""
    product = _url_product_id(canonical_official_url(url))
    shown = re.sub(r"\s+", "", series_detail_title(detail_title))
    if not shown or shown == "네이버시리즈" or official_product_platform(url) != "naver_series" or not product:
        return None
    if isinstance(payload, (str, bytes)):
        try:
            payload = json.loads(payload)
        except ValueError:
            return None
    if not isinstance(payload, dict):
        return None
    rows = payload.get("resultData")
    if not isinstance(rows, list) or not rows:
        return None
    # 하위 상품 endpoint는 resultCode 없이 정확히 {"resultData": [...]}만 반환한다.
    children = set(payload) == {"resultData"}
    if not children and payload.get("resultCode") != "SUCCESS":
        return None
    parent = _SeriesDetail().parent(detail_html, url, product) if children else ""
    seen = set()
    starts = []
    if not _series_owner_matches(payload, product, shown, starts):
        return None
    for index, node in enumerate(rows):
        # 뒤 회차도 이 상품에 속해야 하지만, 그 서비스 기간으로 첫 회차의 날짜를 정하지 않는다.
        if not isinstance(node, dict) or not node.get("productName"):
            return None
        owner = _series_volume_owner(node, parent, product, index + 1, seen) if children else node
        if not _series_owner_matches(owner, product, shown, starts if index == 0 else None):
            return None
        if index == 0:
            row = owner
    if (str(row.get("volumeNo")) != "1" or row.get("sortOrderType") != "ASC"
            or _contradicts_first(v for part in _row_objects(row) for k, v in part.items()
                                  if _key_name(k) in _EPISODE_NUMBER_KEYS)
            or row.get("productTypeCode") != "NOVEL" or row.get("serial") is not True
            or not _series_first_label(row, children)
            or not _series_orderable(row)
            or _unreleased(row)):
        return None
    updated = publication_date_iso(row.get("lastVolumeUpdateDate"))
    start = max(starts, default="")
    release = (start, "first_episode:serviceStartDate")
    # 첫 회차 자체의 공개일만 공개 시점을 늦출 수 있다. 뒤 권의 날짜는 쓰지 않는다.
    for key, value in row.items():
        if _key_name(key) in _PUBLISHED_KEYS and value is not None:
            day = publication_date_iso(value)
            if not day:
                return None, updated
            if day > release[0]:
                release = day, f"first_episode:{key}"
    return release if release[0] else None, updated


def series_first_volume_day(url: str, payload, *, detail_title="") -> str:
    dates = _series_volume_dates(url, payload, detail_title)
    return dates[0][0] if dates and dates[0] else ""


def series_modification_fields(meta):
    """예전 v14 receipt를 포함해 1권의 수정일을 따로 전달한다."""
    for field in ("modified_date", "first_episode_published", "first_published"):
        if is_series_modification_source(meta.get(field + "_source")):
            day = publication_date_iso(meta.get(field if field == "modified_date" else field + "_at"))
            if day:
                return {"modified_date": day, "modified_date_source": SERIES_VOLUME_MODIFIED_SOURCE}
    return {}


def first_published_from_text(text: str) -> list[tuple[str, str]]:
    """페이지에 보이는 텍스트의 (날짜, 출처) 후보. 작품 등록이나 연재 시작을 나타내는 라벨에 붙은 날짜,
    또는 날짜가 있는 첫 회차 행이다."""
    found: list[tuple[str, str]] = []
    body = _SECONDARY_HEADING.split(str(text or ""), maxsplit=1)[0]
    for match in _FIRST_DAY_LABEL_RE.finditer(body):
        if _OTHER_EVENT_BEFORE_LABEL_RE.search(body[max(0, match.start() - 12):match.start()]):
            continue
        prefix = body[body.rfind("\n", 0, match.start()) + 1:match.start()]
        line_end = body.find("\n", match.end())
        if _UNPUBLISHED_ROW.search(prefix + body[match.start():line_end if line_end >= 0 else len(body)]):
            continue
        if match["bare"] and ("\n" in match["gap"] or prefix.strip(" \t*#|:-")):
            continue
        day = publication_date_iso(match[match.lastindex])
        if day:
            label = re.sub(r"\s+", "", match["explicit"] or match["bare"])
            found.append((day, f"page_label:{label}"))
    for line in body.splitlines():
        line = _line_text(line)
        row = _FIRST_EPISODE_ROW_RE.match(line) if len(line) <= 140 else None
        if row and not _FIRST_EPISODE_ROW_NOISE_RE.search(line) and not _UNPUBLISHED_ROW.search(line):
            day = publication_date_iso(row[1])
            if day:
                found.append((day, "first_episode_row"))
    return found


def extract_first_published_at(url: str, *, html_text: str = "", text: str = "") -> tuple[str, str]:
    """상품 페이지가 밝힌 가장 이른 명시적 최초 공개일과 그 출처. 없으면 ("", "")."""
    fields = page_publication_fields(url, html_text=html_text, text=text)
    return fields.get("first_published_at", ""), fields.get("first_published_source", "")


def episode_publication_source(source):
    kind, _, key = source.partition(":")
    return source == "owned_first_episode_row" or (kind == "first_episode" and _key_name(key) in _EPISODE_DAY_KEYS)


def _episode_date(source):
    return (episode_publication_source(source) or source == "first_episode_row"
            or source.startswith(("page_label:첫화", "page_label:1화"))
            or _key_name(source.partition(":")[2]) in {"firstepisodedate", "firstepisodedt"})


def _publication_fields(found):
    if not found:
        return {}
    episodes = [(d, s) for d, s in found if episode_publication_source(s)]
    if episodes:
        explicit = [(d, s) for d, s in episodes if _key_name(s.partition(":")[2]) in _PUBLISHED_KEYS]
        # 같은 첫 회차를 두고 진술이 엇갈리면 더 이른 공개일을 확정할 수 없다.
        release = max(explicit or episodes)
        found = [(d, s) for d, s in found if not _episode_date(s)] + [release]
    day, source = min(found)
    fields = {"first_published_at": day, "first_published_source": source,
              "first_published_parser": PUBLICATION_PARSER_VERSION}
    if episodes:
        fields["first_episode_published_at"], fields["first_episode_published_source"] = release
    return fields


def page_publication_fields(url, *, html_text="", text="", volume_list=None, detail_title="", series_detail_html=""):
    if not canonical_official_url(url):
        return {}
    found = _first_published_from_page_data(html_text, url) if html_text else first_published_from_text(text)
    modified = {}
    if volume_list is not None:
        if not detail_title and (match := re.search(r"<title[^>]*>([^<]+)</title>", html_text, re.I)):
            detail_title = match[1]
        if dates := _series_volume_dates(url, volume_list, detail_title, series_detail_html or html_text):
            release, updated = dates
            if release:
                found.append(release)
            if updated:
                modified = {"modified_date": updated, "modified_date_source": SERIES_VOLUME_MODIFIED_SOURCE}
    return {**_publication_fields(found), **modified}


def verified_publication_dates(meta):
    """예전 receipt는 추천 항목이나 수정일을 선택한 상품의 것으로 잘못 기록했을 수 있다."""
    found = []
    if meta.get("first_published_parser") != PUBLICATION_PARSER_VERSION:
        return found
    for prefix in ("first_published", "first_episode_published"):
        day = publication_date_iso(meta.get(prefix + "_at"))
        source = meta.get(prefix + "_source")
        if not day or not isinstance(source, str) or is_series_modification_source(source):
            continue
        kind, _, key = source.partition(":")
        valid = (source in {"first_episode_row", "owned_first_episode_row"} or kind == "page_label" and re.fullmatch(_FIRST_DAY_LABEL, key)
                 or _key_name(key) in {"json_ld": _START_KEYS, "first_episode": _EPISODE_DAY_KEYS,
                                       "page_data": _START_KEYS | _REGISTRATION_KEYS}.get(kind, ()))
        if valid and (prefix == "first_published" or episode_publication_source(source)):
            found.append((day, source))
    return found


ID_ORDER_WINDOW = 25
ID_ORDER_MIN_NEIGHBOURS = 9
ID_ORDER_MIN_PRODUCTS = 1000
ID_ORDER_BLOCK = 200


def sequential_registration(ids, days) -> bool:
    """이웃 상품 진단에 쓰려고 블록별 등록일 중앙값의 추세를 확인한다."""
    if len(ids) < ID_ORDER_MIN_PRODUCTS or len(ids) != len(days):
        return False
    medians = [publication_day(sorted(days[i:i + ID_ORDER_BLOCK])[(min(ID_ORDER_BLOCK, len(days) - i) - 1) // 2])
               for i in range(0, len(days), ID_ORDER_BLOCK)]
    if any(day is None for day in medians):
        return False
    highest, breaks = medians[0], 0
    for day in medians[1:]:
        if (highest - day).days > 7:
            breaks += 1
        highest = max(highest, day)
    return breaks <= len(medians) // 100


def id_order_existence_day(ids, days, product_id: int):
    """뒤에 번호를 받은 상품들의 등록일에서 구한 하위 중앙값. 감사용으로만 쓴다."""
    at = bisect_right(ids, product_id)
    later = sorted(days[at:at + ID_ORDER_WINDOW])
    if len(later) < ID_ORDER_MIN_NEIGHBOURS:
        return None
    return publication_day(later[(len(later) - 1) // 2])


def official_product_platform(url: str) -> str:
    return PLATFORM_HOST_MAP.get((urlsplit(url).hostname or "").lower(), "")


_POST_URL_RE = re.compile(r"""(?:^|(?<=[\s(<\["'“]))(https?://[^\s<>"'”]+)""", re.I)


def authored_official_urls(fields) -> set[str]:
    """글쓴이가 제목이나 본문에 직접 붙인 정규 상품 주소."""
    text = "\n".join(fields.get(k) or "" for k in ("title", "body"))
    urls = set()
    for match in _POST_URL_RE.finditer(text):
        raw = match[1]
        try:
            parts = urlsplit(raw)
        except ValueError:
            continue
        if parts.netloc.lower() != "link-page.kakao.com":
            if url := canonical_official_url(raw.rstrip(".,!?)]")):
                urls.add(url)
            continue
        if parts.path not in ("/open/content", "/open/content/") or "#" in raw:
            continue
        query = parts.query
        opener = text[match.start(1) - 1] if match.start(1) else ""
        if opener in ("(", "[") and raw.endswith({"(": ")", "[": "]"}[opener]):
            query = query[:-1]
        params = parse_qs(query, keep_blank_values=True)
        ids = params.get("series_id", [])
        if (len(ids) == 1 and re.fullmatch(r"[0-9]+", ids[0])
                and not any(re.search(r"https?://", value, re.I) for values in params.values() for value in values)):
            urls.add(f"https://page.kakao.com/content/{ids[0]}")
    return urls


OCR_PLATFORM_PATTERNS = [
    ("kakaopage", re.compile(r"\bKAKAOPAGE\b|카카오\s*페이지", re.I)),
    ("novelpia", re.compile(r"\bNOVELPIA\b|노벨피아", re.I)),
    ("munpia", re.compile(r"\bMUNPIA\b|문피아", re.I)),
    ("naver_series", re.compile(r"NAVER\s*SERIES|네이버\s*시리즈", re.I)),
    ("ridibooks", re.compile(r"\bRIDIBOOKS\b|리디북스", re.I)),
]

_AUTHOR_CONJUNCTIVE_END_RE = (
    r"(?<!던데)(?<!는데)(?<!인데)(?<!은데)(?<!한데)(?<!지만)(?<!니까)(?<!면서)"
    r"(?<!어서)(?<!아서)(?<!해서)(?<!다가)(?<!더니)(?<!라서)(?<!었는데)(?<!았는데)"
)
EXPLICIT_AUTHOR_PATTERNS = [
    re.compile(r"작가(?:명)?\s*[:：]\s*([가-힣A-Za-z0-9_]{2,16})"),
    re.compile(r"([가-힣A-Za-z0-9_]{2,14})" + _AUTHOR_CONJUNCTIVE_END_RE + r"\s*작가(?:님|가|는|의|도|라|쪽)"),
]


# Wave 38A: 작가 카드가 없으면 페이지 reader는 "작가" 라벨 뒤의 토큰을 가져온다. 이 토큰은 이름이 아니라
# 메뉴("작가 목록")나 문장의 나머지("작가님이 ...", "작가입니다")인 경우도 그만큼 잦다.
_AUTHOR_UI_TOKENS = frozenset({
    "목록", "메뉴", "전체", "전체보기", "공지", "공지사항", "이전", "다음", "더보기", "접기", "펼치기", "닫기", "홈",
    "검색", "로그인", "회원가입", "정보", "소개", "작품", "작품목록", "작품소개", "작품정보", "작가", "작가님",
    "작가명", "작가소개", "작가의말", "작가홈", "글작가", "원작", "저자", "필명", "한마디", "후기", "댓글", "리뷰",
    "구독", "선호", "선호작", "신고", "공유", "공유하기", "후원", "후원하기", "프로필", "블로그", "연재", "완결",
    "휴재", "첫화", "첫화보기", "최신화", "회차", "보기", "랭킹", "이벤트", "설정", "알림", "확인", "취소",
    "unknown", "none", "null", "undefined",
})
_AUTHOR_LABEL_RESIDUE_RE = re.compile(
    r"(?:님|분|쌤|들)?(?:들)?"
    r"(?:이|가|은|는|의|도|를|을|께|께서|에게|한테|이랑|랑|과|와|로|으로|로서|만|까지|부터|보다|처럼|"
    r"이다|입니다|이며|이고|이신|이라|이라서|인데|임|이네|이야|이에요|예요)?"
)


_EXPLICIT_AUTHOR_SOURCES = {"official_card", "author_meta"}
_EXPLICIT_AUTHOR_CONTROLS = {
    "목록", "메뉴", "전체보기", "공지사항", "이전", "다음", "더보기", "접기", "펼치기", "닫기", "로그인",
    "회원가입", "공유하기", "후원하기", "작품목록", "작가", "작가님", "작가명", "글작가", "저자", "unknown", "none", "null", "undefined",
}


def plausible_author_name(name: Any, source: str = "") -> str:
    """저자 표기를 그대로 반환한다. 토큰이 페이지 장식이거나 문장 꼬리면 ""."""
    text = _plain(name)
    key = norm_compact(text)
    if source in _EXPLICIT_AUTHOR_SOURCES:
        return text if key and key not in _EXPLICIT_AUTHOR_CONTROLS else ""
    if len(key) < 2 or key in _AUTHOR_UI_TOKENS or _AUTHOR_LABEL_RESIDUE_RE.fullmatch(key):
        return ""
    return text


def _plain(s: Any) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]{1,150}>", " ", str(s or "")))).strip()


def _line_text(s: str) -> str:
    s = re.sub(r"!?\[([^\]]{0,250})\]\([^)]+\)", r"\1", s)
    return _plain(re.sub(r"^#{1,6}\s+|^\s*[-*]\s+|\*\*|__", "", s)).strip()


def _clean_page_title(s: Any) -> str:
    t = _plain(s)
    t = re.sub(r"^" + SITES_RE + r"\s*[-|:]\s*", "", t).strip()
    t = re.sub(
        r"\s+[-|:]\s*(?:소설\s*e북|웹소설|판타지\s*e북|로맨스\s*e북|로판\s*e북|" + SITES_RE + r")(?:\s*[-|:].*)?$",
        "",
        t,
    ).strip()
    return (
        t
        if (
            2 <= len(t) <= 150
            and re.sub(r"\W+", "", t.casefold()) not in GENERIC_TITLES_COMPACT
            and not ERROR_OR_BANNER_TITLE_RE.search(t)
            and not PAGE_FAILURE_RE.search(t)
        )
        else ""
    )


def _novelpia_header(host: str, lines: list[str], title: str):
    if host not in {"novelpia.com", "book.novelpia.com"}:
        return None
    pos = next(
        (
            i
            for i, line in enumerate(lines)
            if title
            and exact_title_integrity_match(line, title)
            and any(re.match(r"^작가(?:명)?\s*[:：]?\s*\S", s) for s in lines[i + 1 : i + 4])
        ),
        None,
    )
    if pos is None and host == "book.novelpia.com":
        pos = next(
            (
                i
                for i in range(1, len(lines) - 1)
                if re.match(r"^(?:연재본|단행본)\s*[>〉]", lines[i - 1])
                and re.match(r"^작가", lines[i + 1])
                and _clean_page_title(lines[i])
            ),
            None,
        )
    if pos is None:
        return None
    header = lines[pos : pos + 45]
    title = _clean_page_title(header[0])
    if not title:
        return None
    author = next(
        (m.group(1).strip() for s in header[1:4] if (m := re.match(r"^작가(?:명)?(?:\s*[:：]\s*|\s+)(\S.{0,29})$", s))),
        "",
    )
    episode_pos = next((i for i, s in enumerate(header) if re.fullmatch(r"회차\s*[\d,]+\s*(?:회차)?", s)), None)
    if episode_pos is None:
        return None
    count = int(re.search(r"[\d,]+", header[episode_pos]).group().replace(",", ""))
    upper = header[: episode_pos + (5 if host == "book.novelpia.com" else 1)]
    tags = list(dict.fromkeys(t for s in upper for t in re.findall(r"#([가-힣A-Za-z0-9_]{1,20})", s)))[:8]
    status = next(
        (
            m.group(1).replace(" ", "")
            for s in upper
            if (m := re.search(r"(?<![가-힣])(연재\s*중단|연재\s*중|완결|휴재\s*중|휴재)(?![가-힣])", s))
        ),
        "",
    )
    narrative: list[str] = []
    for s in header[episode_pos + 1 :]:
        if re.match(
            r"^(?:첫\s*화\s*(?:무료\s*)?보기|프롤로그\s*(?:만화|웹툰)?\s*보기|첫화부터|회차\s*\(|채팅\s*추천|[+]더보기|공유하기|선호\s*[\d,]+|우수\s*리뷰|작품\s*목록|알림\s*설정)",
            s,
        ):
            break
        if re.match(r"^(?:완결|연재\s*중|휴재|[+]나만의태그|출판사\s*[:：]?)$", s) or s.startswith("#"):
            continue
        if NAV_RE.match(s) or MARKETING_RE.match(s):
            break
        if re.match(r"^[※★*[(]*\s*(?:표지|팬아트|연재\s*(?:시간|요일|일정)|문의\s*[:：]|공지\s*[:：])", s):
            break
        if s in narrative:
            break
        narrative.append(s)
        if len(" ".join(narrative)) >= 280:
            break
    return title, author, count, tags, status, _plain(" ".join(narrative))[:280]


def _other_platform_header(host: str, lines: list[str], title: str):
    if host == "ridibooks.com":
        for index, category in enumerate(lines[:45]):
            if not re.fullmatch(r"(?:[가-힣A-Za-z ]{1,16}\s+)?(?:웹소설|소설 e북)(?:[가-힣A-Za-z /·]{1,18})?", category):
                continue
            region = lines[index + 1:index + 20]
            if not region:
                continue
            name = _clean_page_title(region[0])
            if not name or (title and not exact_title_integrity_match(name, title)):
                continue
            author = next((m[1].strip() for line in region[1:] if (m := re.fullmatch(r"(.{1,40}?)\s+저자", line))), "")
            count = next((int(m[1].replace(",", "")) for line in region[1:] if (m := EPISODES_RE.fullmatch(line))), None)
            if not author or count is None:
                continue
            status = next((line for line in region if STATUS_RE.fullmatch(line)), "")
            if "이 작품의 키워드" in lines:
                start = lines.index("이 작품의 키워드") + 1
                for tag in lines[start:start + 16]:
                    if not tag.startswith("#"):
                        break
                    if tag in {"#연재완결", "#연재중", "#휴재"}:
                        status = {"#연재완결": "완결", "#연재중": "연재 중", "#휴재": "휴재"}[tag]
                        break
            return name, author, count, [category], status, ""
        return None

    if host == "page.kakao.com":
        media_at = next(
            (
                i
                for i, s in enumerate(lines)
                if re.fullmatch(r"(?:웹소설[가-힣 /·]{0,18}|책\s*(?:국내|외국)소설)", s)
                and i
                and any(re.search(r"첫\s*화\s*보기", t) for t in lines[i + 1 : i + 10])
            ),
            None,
        )
        if media_at is None:
            return None
        header = lines[media_at - 1]
        product_area = lines[media_at : media_at + 35]
        start = next((i for i, s in enumerate(product_area) if s == "첫화부터"), None)
        if start is None:
            return None
        found: dict[str, set[str]] = {}
        for s in product_area[start + 1 : start + 8]:
            match = re.match(r"^(.+?)\s+(?:\d+권\s*[-:]\s*)?(\d+)\s*화(?=\D|$)", s)
            if match and header.startswith(match.group(1)):
                found.setdefault(match.group(1), set()).add(match.group(2))
        names = [name for name, episodes in found.items() if len(episodes) >= 2]
        # 번호가 붙은 부제에는 작품명이 아예 없을 수 있다. 소설 서가, 첫 화 보기
        # 버튼, 상품 제목, 문서 제목이 모두 한 카드를 가리켜야 한다.
        if title and header.startswith(title) and not names and any(
            re.fullmatch(r"전체\s*[\d,]+", line) for line in product_area[:start]
        ):
            names = [title]
        if len(names) != 1 or (title and not exact_title_integrity_match(names[0], title)):
            return None
        name = names[0]
        author = re.sub(r"^\s*\[(?:완결|연재)\]\s*", "", header[len(name) :]).strip()
        if not re.fullmatch(r"[\w가-힣·. /,]{1,35}", author):
            return None
        count = next(
            (int(m.group(1).replace(",", "")) for s in product_area[:start] if (m := re.fullmatch(r"전체\s*([\d,]+)", s))),
            None,
        )
        status = next((s for s in product_area[:start] if STATUS_RE.fullmatch(s)), "")
        genre = lines[media_at][3:].strip()
        return name, author, count, [genre] if genre else [], status, ""

    if host not in ("www.munpia.com", "series.naver.com") or not title:
        return None
    pos = next((i for i, s in enumerate(lines) if exact_title_integrity_match(s, title)), None)
    if pos is None:
        return None
    region = lines[pos : pos + 85]
    author = ""
    tags: list[str] = []
    status = ""
    count = None
    synopsis: list[str] = []
    if host == "www.munpia.com":
        for i, s in enumerate(region[:8]):
            if s == "글" and i + 1 < len(region):
                author = region[i + 1]
        if pos and re.fullmatch(r"[가-힣A-Za-z ]{2,12}(?:,\s*[가-힣A-Za-z ]{2,12}){0,3}", lines[pos - 1]):
            tags.extend(t.strip() for t in lines[pos - 1].split(","))
        begin = next((i for i, s in enumerate(region) if INTRO_RE.match(s)), None)
        if begin is not None:
            for s in region[begin + 1 : begin + 16]:
                if NAV_RE.match(s) or re.match(r"^(?:작품추천|작가공지|구매|회차당|첫화|추천평|전체\s*\d|이용안내)", s):
                    break
                if s.startswith("#"):
                    tags.extend(re.findall(r"#([\w가-힣]{2,20})", s))
                else:
                    synopsis.append(s)
    else:
        for i, s in enumerate(region[:25]):
            if s.startswith("글") and i + 1 < len(region) and region[i + 1].startswith("출판사"):
                author = s[1:].strip()
                if i and re.fullmatch(r"[가-힣A-Za-z]{2,12}", region[i - 1]):
                    tags.append(region[i - 1])
        begin = next((i for i, s in enumerate(region[:28]) if re.fullmatch(r"(?:전체|\d+\s*세)\s*이용가", s)), None)
        if begin is not None:
            for s in region[begin + 1 : begin + 25]:
                if re.match(r"^(?:이용안내|가격정보|공지|대여/구매|총\s*[\d,]+\s*화)", s) or NAV_RE.match(s):
                    break
                if s.endswith("더보기"):
                    synopsis.clear()
                    continue
                synopsis.append(re.sub(r"\s*접기$", "", s))
                if s.endswith("접기"):
                    break
    for s in region:
        found = EPISODES_RE.fullmatch(s)
        if found:
            count = int(found.group(1).replace(",", ""))
            break
    for s in region[:18]:
        s = s.lstrip("* ").strip()
        if STATUS_RE.fullmatch(s):
            status = s
            break
    return title, author, count, list(dict.fromkeys(tags))[:8], status, _plain(" ".join(synopsis))[:280]


def extract_official_page_metadata(url: str, response: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """MCPClient.fetch() 응답에서 검증된 공식 소설 메타데이터를 추출한다."""
    if not isinstance(response, dict) or not response.get("text"):
        return "empty_fetch", {}
    info = response.get("structured_info") or {}
    transport = response.get("fetch_transport_provenance") or response.get("official_detail_transport_provenance") or {}
    final = response.get("final_url") or transport.get("final_url") or response.get("url")
    if not final or canonical_official_url(str(final)) != url:
        return "different_product_or_viewer", {}
    status_code = response.get("status_code") or transport.get("status_code")
    if status_code is not None and (not str(status_code).isdigit() or not 200 <= int(status_code) < 300):
        return "bad_http", {}
    method = str(info.get("fetch_method") or transport.get("method") or "").lower()
    if (
        response.get("fallback")
        or info.get("fallback_source")
        or response.get("restricted_domain")
        or "search" in method
        or "searx" in method
        or "snippet" in method
    ):
        return "search_fallback_unverified", {}
    if info.get("kakao_head_conflict"):
        return "kakao_head_conflict", {}
    status = str(info.get("content_status") or "").lower()
    if status not in ("", "active", "deleted"):
        return "non_detail_response", {}
    if info.get("page_type") in ("webtoon_page", "community_post", "listing", "episode", "viewer", "wiki", "blog"):
        return "non_novel_page", {}
    text = str(response["text"])
    if (PAGE_FAILURE_RE.search(text[:550]) or re.search(
            r"(?m)^\s*(?:(?:해당|요청하신|이)\s*)?(?:작품|소설|페이지|콘텐츠)(?:이|가|은|는)\s*삭제\s*(?:되었습니다|됐습니다|됨)[.!]?\s*$",
            text[:550])):
        return "error_or_sale_stopped", {}

    lines = [_line_text(s) for s in text.splitlines() if _line_text(s)]
    title = _clean_page_title(info.get("title"))
    if not title:
        title = next(
            (_clean_page_title(m.group(1)) for m in re.finditer(r"(?m)^#\s+(.{2,150})$", text) if _clean_page_title(m.group(1))),
            "",
        )
    host = urlsplit(url).hostname or ""
    if host == "page.kakao.com" and re.search(r"\s+-\s+(?:책|국내소설|외국소설)\s*\|\s*카카오페이지$", str(info.get("title") or "")):
        title = _clean_page_title(re.sub(r"\s+-\s+(?:책|국내소설|외국소설)\s*\|\s*카카오페이지$", "", info["title"]))
    card = _novelpia_header(host, lines, title) or _other_platform_header(host, lines, clean_platform_title(title, url))
    if status == "deleted" and not (info.get("page_type") == "novel_page" and card
                                    and card[0] and card[1] and (card[2] or 0) > 0):
        return "non_detail_response", {}
    if card:
        title = card[0]
    title = recover_tagged_header(clean_platform_title(title, url), text)
    if not title or len(text.strip()) < 40:
        return "display_title_unverified", {}
    if host == "ridibooks.com" and any(
        re.fullmatch(r"(?:[가-힣A-Za-z ]{1,16}\s+)?(?:웹툰|만화)(?:[가-힣A-Za-z /·]{1,18})?", line)
        and i + 1 < len(lines) and exact_title_integrity_match(lines[i + 1], title)
        for i, line in enumerate(lines[:45])
    ):
        return "other_medium", {}
    if host in ("page.kakao.com", "ridibooks.com") and not (
        card
        or info.get("page_type") == "novel_page"
        or re.search(r"웹소설|소설\s*[eE]북|소설\s*[>〉]|(?:판타지|로맨스)\s*(?:소설|e북)", _plain(info.get("title")), re.I)
    ):
        return "medium_unverified", {}
    if re.search(r"^(?:웹툰|만화)(?:\s*[-|>〉]|\s*$)|(?:웹툰|만화)\s*[|>〉]\s*" + re.escape(title), text[:800], re.M):
        return "other_medium", {}

    raw_info_author = str(info.get("author") or "").strip()
    source = "official_card"
    author = plausible_author_name(card[1], source) if card else ""
    if not author:
        source = str(info.get("author_source") or "text_label")
        if (source in _EXPLICIT_AUTHOR_SOURCES or
                (norm_compact(raw_info_author) not in GENERIC_TITLES_COMPACT
                 and norm_compact(raw_info_author) in norm_compact(text))):
            author = plausible_author_name(raw_info_author, source)
    episode_count = card[2] if card else info.get("episode_count")
    tags = card[3] if card else list(info.get("tags") or [])[:8]
    serialization_status = card[4] if card else str(info.get("serialization_status") or "").strip()
    synopsis = card[5] if card else _plain(info.get("description") or "")[:280]

    # Wave 39A: 상품이 처음 열린 날. 브리지가 읽은 페이지 데이터와 페이지 자체 라벨에서 가져온다.
    # 최신 회차일과 수정일은 이 날짜로 읽지 않는다.
    opened = verified_publication_dates(info)
    if info.get("first_published_html_parser") != PUBLICATION_PARSER_VERSION:
        opened.extend(first_published_from_text(text))
    dates = _publication_fields(opened)

    metadata = {
        "official_url": url,
        "verified_display_title": title,
        "author": author,
        "author_source": source if author else "",
        "episode_count": episode_count if type(episode_count) is int else None,
        "serialization_status": serialization_status,
        "tags": list(tags)[:8],
        "synopsis": synopsis[:280],
        "first_published_at": "",
        "first_published_source": "",
        "first_published_parser": PUBLICATION_PARSER_VERSION,
        **dates,
        **series_modification_fields(info),
        "source_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }
    return "verified", metadata


class OfficialMetaCache:
    """스레드 안전한 공식 페이지 메타데이터 캐시. JSON 파일 저장은 선택 사항이다."""

    def __init__(self, cache_path: Optional[Path | str] = None, *, writable: bool = False):
        self.cache_path = Path(cache_path) if cache_path else None
        self.writable = bool(writable and self.cache_path is not None)
        self._lock = threading.Lock()
        self._pages: dict[str, dict] = {}
        self._live_urls: set[str] = set()
        if self.cache_path and self.cache_path.is_file():
            try:
                raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
                self._pages.update({key: entry for raw_key, entry in (raw.get("pages") or {}).items()
                                    if (key := canonical_official_url(raw_key))
                                    and not (official_product_platform(key) == "kakaopage"
                                             and entry.get("status") == "display_title_unverified")})
            except Exception:
                pass
        for entry in self._pages.values():
            self._clean_author(entry)
        self._reference_pages = self._pages.copy()
        self._date_reads: dict[str, Future] = {}
        self._page_reads: dict[str, Future] = {}

    @staticmethod
    def _clean_author(entry: Any) -> Any:
        """Wave 38A 이전 항목에는 작가 자리에 메뉴 단어가 있을 수 있다. 읽을 때 비운다."""
        meta = entry.get("metadata") if isinstance(entry, dict) else None
        if isinstance(meta, dict) and meta.get("author"):
            meta["author"] = plausible_author_name(meta["author"], str(meta.get("author_source") or ""))
        return entry

    def reference_verifies(self, url: str, title: str) -> bool:
        """이번 실행의 U1 fetch와 독립적으로 상품을 입증할 수 있는 것은 입력 캐시뿐이다."""
        key = canonical_official_url(url)
        entry = self._reference_pages.get(key) or {}
        meta = entry.get("metadata") or {}
        return (bool(key and meta.get("verified_display_title")) and entry.get("status") == "verified"
                and canonical_official_url(meta.get("official_url")) == key
                and snapshot_matches_live_title(title, meta.get("verified_display_title"), key))

    def reference_metadata(self, url: str, title: str) -> dict:
        if self.reference_verifies(url, title):
            return dict(self._reference_pages[canonical_official_url(url)]["metadata"])
        return {}

    def live_receipt(self, url: str, entry: Optional[dict]) -> Optional[dict]:
        key = canonical_official_url(url)
        with self._lock:
            if key not in self._live_urls or entry is self._reference_pages.get(key):
                return None
        meta = (entry or {}).get("metadata") or {}
        if ((entry or {}).get("status") == "verified" and meta.get("verified_display_title")
                and canonical_official_url(meta.get("official_url")) == key):
            receipt = {"verified_display_title": meta["verified_display_title"], "author": meta.get("author"),
                       "official_url": key}
            # Wave 39A: 페이지가 밝힌 최초 공개일을 receipt에 함께 싣는다.
            receipt.update(_publication_fields(verified_publication_dates(meta)))
            receipt.update(series_modification_fields(meta))
            return receipt
        return None

    def first_published(self, raw_url: str, mcp_client: Optional[MCPClient] = None, *, expected_title="") -> dict:
        """Wave 39A: 상품 자체 페이지가 밝힌 최초 공개일을
        `{"official_url", "first_published_at", "first_published_source"}`로 반환한다. 없으면 {}.

        캐시된 페이지를 먼저 본다. 날짜를 읽기 전에 검증된 페이지(해당 필드가 없음)나 가져온 적 없는 상품은
        `mcp_client`로 한 번 읽는다. 날짜를 이미 읽은 페이지는 결과가 없었더라도 다시 가져오지 않는다.
        읽기에 실패하면 캐시된 페이지를 그대로 둔다."""
        url = canonical_official_url(raw_url)
        if not url:
            return {}

        def stated(entry) -> dict:
            meta = (entry or {}).get("metadata") or {}
            dates = _publication_fields(verified_publication_dates(meta))
            if (dates and (entry or {}).get("status") == "verified" and canonical_official_url(meta.get("official_url")) == url
                    and (not expected_title or snapshot_matches_live_title(expected_title, meta.get("verified_display_title"), url))):
                return {"official_url": url, **dates}
            return {}

        with self._lock:
            entry = self._pages.get(url)
            known = stated(entry)
            meta = (entry or {}).get("metadata") or {}
            if known:
                return known
            pending = self._date_reads.get(url)
            if pending is None and (mcp_client is None or (entry and entry.get("status") != "verified")
                                    or (meta.get("first_published_parser") == PUBLICATION_PARSER_VERSION
                                        and (not meta.get("first_published_at") or series_modification_fields(meta)))):
                return {}
            if pending is None:
                self._date_reads[url] = future = Future()
        if pending is not None:
            return stated(pending.result())
        result = None
        try:
            if entry is None:
                result = self.get_or_fetch(url, mcp_client)
            else:
                status, metadata = extract_official_page_metadata(url, mcp_client.fetch(url))
                with self._lock:
                    entry = self._pages[url]
                    old = entry.get("metadata") or {}
                    if (status == "verified" and entry.get("status") == "verified"
                            and snapshot_matches_live_title(old.get("verified_display_title"), metadata["verified_display_title"], url)):
                        date_keys = ("first_published", "first_episode_published", "modified_date")
                        merged = {k: v for k, v in old.items() if not k.startswith(date_keys)}
                        merged.update({k: v for k, v in metadata.items() if k.startswith(date_keys)})
                        merged["first_published_read_at_utc"] = datetime.now(timezone.utc).isoformat()
                        self._pages[url] = result = {**entry, "metadata": merged}
                        if self.writable:
                            self._persist_locked()
        except Exception:
            result = None
        finally:
            future.set_result(result)
        return stated(result)

    def get_or_fetch(self, raw_url: str, mcp_client: Optional[MCPClient] = None, *, current_run: bool = False) -> Optional[Dict[str, Any]]:
        url = canonical_official_url(raw_url)
        if not url:
            return None
        with self._lock:
            if url in self._pages and (not current_run or url in self._live_urls):
                return self._clean_author(self._pages[url])
            if mcp_client is None:
                return None
            pending = self._page_reads.get(url)
            if pending is None:
                self._page_reads[url] = future = Future()
        if pending is not None:
            return pending.result()

        entry = None
        try:
            entry = self._fetch_page(url, mcp_client)
            return entry
        finally:
            with self._lock:
                future.set_result(entry)
                del self._page_reads[url]

    def _fetch_page(self, url, mcp_client):
        t0 = perf_counter()
        try:
            resp = mcp_client.fetch(url)
            status, metadata = extract_official_page_metadata(url, resp)
            entry = {
                "status": status,
                "metadata": metadata,
                "error": "" if status == "verified" else status,
                "elapsed_seconds": round(perf_counter() - t0, 4),
                "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
            }
        except Exception as exc:
            entry = {
                "status": "fetch_error",
                "metadata": {},
                "error": f"{type(exc).__name__}: {exc}",
                "elapsed_seconds": round(perf_counter() - t0, 4),
                "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
            }

        with self._lock:
            self._pages[url] = entry
            self._live_urls.add(url)
            if self.writable and self.cache_path is not None:
                self._persist_locked()
        return entry

    def _persist_locked(self) -> None:
        if self.cache_path is None:
            return
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema": "hybrid_m3_official_meta_cache_v1",
            "pages": {k: self._pages[k] for k in sorted(self._pages)},
        }
        tmp = self.cache_path.with_suffix(self.cache_path.suffix + ".partial")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
            os.replace(tmp, self.cache_path)
        finally:
            tmp.unlink(missing_ok=True)


def clean_platform_title(title: str, url: str) -> str:
    """작품과 판본을 나타내는 표지는 보존하고 상품 페이지 장식만 제거한다."""
    original = str(title or "").strip()
    display = TRAILING_SITE_SLOGAN_RE.sub("", original).strip()
    host = urlsplit(canonical_official_url(url)).hostname
    if host == "ridibooks.com":
        display = RIDI_GENRE_SUFFIX_RE.sub("", display).strip()
    elif host == "www.munpia.com":
        display = re.sub(r"\s*\[D\]\s*$", "", display).strip()
    return display or original


def recover_tagged_header(title: str, page_text: str) -> str:
    """전체 제목에 작품 태그가 있으면 처음 일치하는 상품 제목을 우선한다."""
    if not title or parse_title_integrity_parts(title).identity_components:
        return title
    for line in page_text.splitlines()[:12]:
        heading = _line_text(line)
        if not heading.startswith(("[", "【")):
            continue
        parts = parse_title_integrity_parts(heading)
        if parts.identity_components and exact_title_integrity_match(parts.base_display, title):
            return heading
    return title


def clean_official_display_title(raw_title: str) -> str:
    """앞의 작품 태그는 남기고 끝의 사이트 문구, 한자 괄호, 판본 괄호를 제거한다."""
    s = str(raw_title or "").strip()
    if not s:
        return ""
    prev = None
    while prev != s:
        prev = s
        s = TRAILING_SITE_SLOGAN_RE.sub("", s).strip()
        s = TRAILING_EDITION_RE.sub("", s).strip()
        s = TRAILING_HANJA_RE.sub("", s).strip()
    return re.sub(r"\s+", " ", s).strip()


_DISPLAY_GENRE = re.compile(r"^\[(?:TS|GL|BL|로판|현판|판타지|무협|로맨스)\]", re.I)
_DISPLAY_EDITION = re.compile(
    r"\[\s*(?:독점|완결|단행본|개정판|연재본?|19금|선공개|무료|합본|전자책|e북|15세|전연령)\s*\]", re.I)
_DISPLAY_STORE_SUFFIX = re.compile(r"\s*\[(?:연재|개정판\s*[-·]\s*(?:단독)?선공개)\]$")
_TITLE_SYMBOLS = re.compile(r"^[^\w\s\[\]【】]+")


def _display_parts(title: str) -> tuple[list[str], str]:
    marks = []
    rest = title.strip()
    while match := _DISPLAY_GENRE.match(rest) or _TITLE_SYMBOLS.match(rest):
        marks.extend([match[0].casefold()] if match[0].startswith("[") else list(match[0]))
        rest = rest[match.end():].lstrip()
    return marks, rest


def _without_store_badges(title: str, url: str) -> str:
    title = clean_platform_title(title, url)
    # 작품을 구별하는 장르 태그의 앞뒤나 사이에 배지가 끼어 있을 수 있다.
    leading = re.match(r"^(?:\[[^\]\n]+\]\s*)+", title)
    if leading:
        title = _DISPLAY_EDITION.sub("", leading[0]).lstrip() + title[leading.end():]
    while suffix := TRAILING_EDITION_RE.search(title) or _DISPLAY_STORE_SUFFIX.search(title):
        title = title[:suffix.start()].rstrip()
    return title


def headline_title_base(title: str) -> str:
    return _display_parts(title)[1]


def restore_snapshot_display_title(current: str, url: str, products: list[dict]) -> str:
    """이 상품 URL의 모호하지 않은 제목을 근거로 빠진 식별 표지를 복원한다."""
    canonical = canonical_official_url(url)
    titles = {r["title"].strip() for r in products if r.get("title") and canonical
              and canonical_official_url(r.get("url")) == canonical}
    if len(titles) != 1:
        return current
    official = _without_store_badges(titles.pop(), canonical)
    marks, base = _display_parts(official)
    before, previous_base = _display_parts(_without_store_badges(current, canonical))
    hanja = TRAILING_HANJA_RE.search(base)
    previous_hanja = TRAILING_HANJA_RE.search(previous_base)
    if previous_hanja and (not hanja or previous_hanja[0].strip() != hanja[0].strip()):
        return current
    remaining_marks = iter(marks)
    if ((len(marks) > len(before) or (hanja and not previous_hanja))
            and all(mark in remaining_marks for mark in before)
            and norm_compact(base) and norm_compact(edition_text(base)) == norm_compact(edition_text(previous_base))):
        return official
    return current


def snapshot_matches_live_title(snapshot_title: str, live_title: str, url: str) -> bool:
    stored = clean_platform_title(snapshot_title, url)
    live = clean_platform_title(live_title, url)
    if exact_title_integrity_match(stored, live):
        return True
    # 끝의 한자 병기는 한쪽에만 더 있을 수 있다. 서로 충돌하는 독음,
    # 앞의 원작 태그, 판본 표지는 구분해서 남긴다.
    left = TRAILING_HANJA_RE.sub("", stored)
    right = TRAILING_HANJA_RE.sub("", live)
    return (left != stored) != (right != live) and exact_title_integrity_match(left, right)


def _new_derivative_title(original: str, live: str) -> bool:
    if re.match(r"^\s*[\[【]", original):
        return False
    tagged = re.match(r"^\s*[\[【]([^\]】]+)[\]】]\s*(.+)$", live)
    if not tagged:
        return False
    return (not exact_title_integrity_match(original, tagged[2])
            and not re.fullmatch(r"(?:단행본|연재본|개정판|완결|독점|무료)", tagged[1].strip()))


def refresh_verified_display_title(
    candidate_title: str,
    verified_url: str,
    page_entry: Optional[Dict[str, Any]],
) -> Tuple[str, bool, str]:
    """정확히 그 상품 URL의 실시간 공식 페이지가 검증되면 표시 제목을 갱신한다."""
    url = canonical_official_url(verified_url)
    original = str(candidate_title or "").strip()
    candidate = clean_platform_title(original, url)
    normalized = candidate != original
    if not page_entry or page_entry.get("status") != "verified":
        return candidate, normalized, ""
    meta = page_entry.get("metadata") or {}
    if not url or canonical_official_url(meta.get("official_url")) != url:
        return candidate, normalized, ""
    raw_vtitle = str(meta.get("verified_display_title") or "").strip()
    verified_display = clean_platform_title(raw_vtitle, url)
    orig_clean = clean_official_display_title(candidate)
    clean_vtitle = clean_official_display_title(verified_display)
    if _new_derivative_title(candidate, verified_display):
        return candidate, normalized, raw_vtitle
    if not clean_vtitle or norm_compact(clean_vtitle) == norm_compact(orig_clean):
        return candidate, normalized, raw_vtitle
    old_parts = parse_title_integrity_parts(orig_clean)
    new_parts = parse_title_integrity_parts(clean_vtitle)
    if old_parts.identity_components and old_parts.identity_components != new_parts.identity_components:
        return candidate, normalized, raw_vtitle
    if (old_parts.base_normalized == new_parts.base_normalized
            and old_parts.suffix_identity_components
            and old_parts.suffix_identity_components != new_parts.suffix_identity_components):
        return candidate, normalized, raw_vtitle
    return clean_vtitle, True, raw_vtitle


def _author_matches(mentioned: str, official_author: str) -> bool:
    a = norm_compact(mentioned)
    b = norm_compact(official_author)
    if not a or not b:
        return True
    return a == b or (len(a) >= 2 and a in b) or (len(b) >= 2 and b in a)


def _extract_ocr_max_episode(ocr_text: str) -> Optional[int]:
    nums: list[int] = []
    for m in EPISODE_CITE_RE.finditer(ocr_text):
        n = int(m.group(1))
        if 1 <= n <= 5000:
            nums.append(n)
    for line in str(ocr_text or "").splitlines():
        if _OCR_COMMUNITY_HEADER_RE.search(line):
            continue
        for m in OCR_EPISODE_BAR_RE.finditer(line):
            n = int(m.group(1))
            if 20 <= n <= 5000:
                nums.append(n)
    return max(nums) if nums else None


def verified_episode_count(metadata):
    """검증된 상세·캐시 회차 수를 읽는다. 누락된 값이나 boolean을 0으로 바꾸지 않는다."""
    for key in ("episode_count", "chapter_count"):
        value = metadata.get(key)
        if type(value) is int and value >= 0:
            return value
    return None


def check_metadata_conflict(
    post_fields: Dict[str, str],
    candidate_title: str,
    verified_url: str,
    page_entry: Optional[Dict[str, Any]],
    *,
    snapshot_zero_with_alternative: bool = False,
    snapshot_authors=(),
    pinned_product: bool = False,
) -> Tuple[bool, str, Dict[str, Any]]:
    """공식 메타데이터의 명백한 모순을 결정론적으로 찾는다(정답 손실 0건)."""
    diag: dict[str, Any] = {}
    store, promo = platform_attribution(post_fields)
    if promo and store != official_product_platform(verified_url):
        return True, "explicit_platform_promo_mismatch", {"requested_platform": store}
    url = canonical_official_url(verified_url)
    meta = (page_entry or {}).get("metadata") or {}
    verified = bool(page_entry and page_entry.get("status") == "verified"
                    and (not meta.get("official_url") or canonical_official_url(meta["official_url"]) == url))
    count = verified_episode_count(meta) if verified else None
    # 선택한 상품 페이지에서 읽은 회차 수는 명시된 값이다. 일부 카탈로그는 누락된 회차 수를 0으로
    # 넣으므로, 스냅샷에만 있는 0은 회차가 있는 같은 제목의 대안이 있어야 근거가 된다.
    if pinned_product and count == 0:
        return True, "meta_zero_episode_stub", {"official_episodes": 0}
    if not pinned_product and (count == 0 or (count is None and snapshot_zero_with_alternative)):
        authored = "\n".join(post_fields.get(k) or "" for k in ("title", "body"))
        authors = author_credits([meta.get("author")] if verified and meta.get("author") else snapshot_authors)
        if url not in authored_official_urls(post_fields) and not surface_spans(authored, authors):
            return True, "meta_zero_episode_stub", {"official_episodes": 0, "snapshot_alternative": snapshot_zero_with_alternative}
    if not verified:
        return False, "", diag

    meta = page_entry.get("metadata") or {}
    author = str(meta.get("author") or "").strip()
    ep_count = count
    ser_status = str(meta.get("serialization_status") or "").strip()
    raw_vtitle = str(meta.get("verified_display_title") or "").strip()
    clean_vtitle = clean_official_display_title(raw_vtitle)
    clean_ctitle = clean_official_display_title(candidate_title)

    title_txt = str(post_fields.get("title") or "")
    body_txt = str(post_fields.get("body") or "")
    ocr_txt = str(post_fields.get("ocr") or "")
    comments_txt = str(post_fields.get("comments") or "")
    full_post = "\n".join(x for x in (title_txt, body_txt, ocr_txt) if x)
    full_all = "\n".join(x for x in (title_txt, body_txt, ocr_txt, comments_txt) if x)
    url_plat = official_product_platform(str(verified_url or ""))

    diag.update({
        "official_title": clean_vtitle,
        "official_author": author,
        "official_episodes": ep_count,
        "url_platform": url_plat,
    })

    if (canonical_official_url(meta.get("official_url")) == canonical_official_url(verified_url)
            and canonical_official_url(verified_url)
            and _new_derivative_title(clean_platform_title(candidate_title, verified_url),
                                      clean_platform_title(raw_vtitle, verified_url))):
        return True, "metadata_fanfic_url_mismatch", diag

    if isinstance(ep_count, int) and ep_count == 1:
        title_diverges = bool(clean_vtitle and clean_ctitle and norm_compact(clean_vtitle) != norm_compact(clean_ctitle))
        if title_diverges and (MULTI_EP_CUE_RE.search(full_all) or len(ocr_txt.strip()) >= 35):
            return True, "meta_single_ep_parody_mismatch", diag

    if isinstance(ep_count, int) and ep_count >= 0 and "단행본" not in ser_status and ocr_txt.strip():
        ocr_ep = _extract_ocr_max_episode(ocr_txt)
        if ocr_ep is not None and ocr_ep >= 25 and ep_count < int(ocr_ep * 0.55):
            diag["ocr_max_episode"] = ocr_ep
            return True, "meta_ocr_episode_impossibility", diag

    if url_plat and ocr_txt.strip():
        ocr_plats = [plat for plat, pat in OCR_PLATFORM_PATTERNS if pat.search(ocr_txt)]
        if ocr_plats and url_plat not in ocr_plats:
            author_in_post = bool(author and norm_compact(author) in norm_compact(full_all))
            if not author_in_post and isinstance(ep_count, int) and ep_count <= 20:
                diag["ocr_platforms"] = ocr_plats
                return True, "meta_ocr_platform_and_low_ep_conflict", diag

    if clean_vtitle and clean_ctitle and norm_compact(clean_vtitle) != norm_compact(clean_ctitle):
        c_grades = {m.group(1).upper() for m in GRADE_TOKEN_RE.finditer(clean_ctitle)}
        v_grades = {m.group(1).upper() for m in GRADE_TOKEN_RE.finditer(clean_vtitle)}
        if c_grades and v_grades and c_grades.isdisjoint(v_grades):
            if norm_compact(clean_ctitle) in norm_compact(full_post) or any(
                g in {m.group(1).upper() for m in GRADE_TOKEN_RE.finditer(full_post)} for g in c_grades
            ):
                diag["candidate_grades"] = sorted(c_grades)
                diag["official_grades"] = sorted(v_grades)
                return True, "meta_title_grade_contradiction", diag

    if author and ocr_txt.strip():
        for pat in EXPLICIT_AUTHOR_PATTERNS:
            for m in pat.finditer(ocr_txt):
                mentioned = m.group(1).strip()
                if len(mentioned) >= 2 and not _author_matches(mentioned, author):
                    diag["ocr_mentioned_author"] = mentioned
                    return True, "meta_ocr_explicit_author_conflict", diag

    return False, "", diag
