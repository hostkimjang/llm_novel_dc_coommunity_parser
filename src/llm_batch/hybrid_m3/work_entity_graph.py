"""작품 → 판본 → 플랫폼을 잇는 읽기 전용 카탈로그. 공개나 네트워크 부작용이 없다."""

from __future__ import annotations

import itertools
import json
import re
import sqlite3
import threading
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .catalog import canonical_official_url

APPLICATION_ID = 0x55365747
SCHEMA_VERSION = 1

_MISSING = {
    "unknown",
    "anonymous",
    "null",
    "none",
    "na",
    "미상",
    "작자미상",
    "작가미상",
    "저자미상",
    "익명",
    "무명",
    "작가",
    "저자",
    "관리자",
    "테스트",
}
_WRAPPERS = " \t\r\n()[]{}<>\"'“”‘’《》〈〉「」『』【】"
_CREATOR = re.compile(r"^(?:글\s*/\s*그림|글|원작|작가|저자|스토리|집필)\s*[:：·-]\s*")
_ARTIST = re.compile(r"^(?:그림|일러스트|일러|표지|디자인|만화|작화|번역|옮김)\s*[:：·-]")
_BADGE = re.compile(r"\[([^\]]{1,48})\]|\(([^)]{1,48})\)|【([^】]{1,48})】")
_EDITION = {
    "side_story": re.compile(
        r"(?:특별)?(?:외전|스핀오프|번외편?|에필로그|애프터스토리)(?:단행본|연재|완결)?"
    ),
    "revised": re.compile(
        r"(?:12세|15세|19세|19금|성인)?(?:개정(?:증보|특별)?판|외전증보판|증보판|완전판|무삭제(?:판|연재본)?|클린(?:버전|판)|합본판?|리마스터판?|재정비판|삽화본)(?:단행본|연재|완결)?"
    ),
    "volume": re.compile(r"(?:단행본?|e-?book|e북|전자책|(?:전권|특별판|합본)?세트|전권|분권판?)"),
    "serial": re.compile(r"(?:연재본?|연재판)"),
}
_DECORATION = re.compile(
    r"(?:이용권|대여권|소장권|(?:단독)?선공개|단독|독점|기다무|무료|외전포함|외전선공개|체험판|단편|완결|완|完|미완결|연중|휴재|출간삭제|가제|(?:12|15|19)세(?:이용가)?|19금?|19n|r-?19|성인판?|노블|일반판|bl|gl|ts|백합|할리퀸|로맨스(?:판타지)?|로판|판타지|현판|현대판타지|신?무협|퓨전(?:판타지)?|겜판|게임(?:판타지)?|(?:대체)?역사|스포츠|라이트노벨|라노벨|밀리터리|sf|공포|미스터리|스릴러|추리)"
)
_SUFFIX = re.compile(
    r"\s+(특별\s*외전|외전|번외편?|개정판|개정증보판|외전증보판|완전판|무삭제판|합본판?|클린버전|단행본|전권\s*세트|합본\s*세트|연재본|연재판)$"
)
_HANJA = re.compile(r"\s*[\[(]([\u3400-\u9fff\s·:：-]+)[])]$")


def _compact(text: str) -> str:
    return "".join(c for c in text if c.isalnum())


def author_keys(authors: Sequence[str]) -> frozenset[str]:
    """필명 안의 문장부호는 보존한다. 자리표시자와 집필 외 참여자 표기는 무시한다."""
    if isinstance(authors, str):
        authors = [authors]
    keys = set()
    for author in authors:
        if not isinstance(author, str):
            continue
        raw = unicodedata.normalize("NFKC", author).strip(_WRAPPERS).casefold()
        raw = re.sub(r"(?<!\w)n\s*/\s*a(?!\w)", "", raw)
        raw = re.sub(r"글\s*/\s*그림\s*[:·-]", "글:", raw)
        nonwriting_credit = False
        for part in re.split(r"[,/;\n]|\s+&\s+", raw):
            part = part.strip(_WRAPPERS)
            if _ARTIST.match(part):
                nonwriting_credit = True
                continue
            if _CREATOR.match(part):
                nonwriting_credit = False
            if nonwriting_credit:
                continue
            key = "".join(_CREATOR.sub("", part).strip(_WRAPPERS).split())
            if _compact(key) and _compact(key) not in _MISSING:
                keys.add(key)
    return frozenset(keys)


def edition_and_title(raw: str) -> tuple[str, str, str]:
    """형식, 정규화한 기본 제목, 표시용 기본 제목을 반환한다. 모르는 원작 표지는 남긴다."""
    title = unicodedata.normalize("NFKC", raw or "").strip()
    kinds = set()

    def strip_badge(match):
        value = "".join(next(v for v in match.groups() if v is not None).casefold().split())
        for name, pattern in _EDITION.items():
            if pattern.fullmatch(value):
                kinds.add(name)
                return " "
        return " " if _DECORATION.fullmatch(value) else match[0]

    base = " ".join(_BADGE.sub(strip_badge, title).split())
    while match := _SUFFIX.search(base):
        value = "".join(match[1].split())
        kinds.update(name for name, pattern in _EDITION.items() if pattern.fullmatch(value))
        base = base[: match.start()].rstrip()
    hanja = _HANJA.search(base)
    if hanja and len(re.findall("[가-힣]", base[: hanja.start()])) >= 2:
        base = base[: hanja.start()].rstrip()
    return next((k for k in _EDITION if k in kinds), "serial"), _compact(base.casefold()), base


@dataclass(frozen=True, slots=True)
class WorkEntityRecord:
    canonical_work_id: str
    display_title: str
    norm_base_title: str
    norm_authors: tuple[str, ...]
    primary_synopsis: str
    merged_tags: tuple[str, ...]
    l1_aliases: tuple[str, ...]
    l1_characters: tuple[str, ...]
    total_views: int
    listing_count: int
    platform_count: int


@dataclass(frozen=True, slots=True)
class PlatformListingRecord:
    canonical_work_id: str
    edition_id: str
    edition_format: str
    platform: str
    product_id: str
    canonical_url: str
    raw_title: str
    authors: tuple[str, ...]
    views: int
    chapter_count: int
    finish_state: str | None
    age_grade: str | None
    category: str | None


@dataclass(frozen=True, slots=True)
class ListingResolutionResult:
    listing: PlatformListingRecord | None
    reason: str
    switched: bool

    @property
    def selected_url(self) -> str:
        return self.listing.canonical_url if self.listing else ""


_PLATFORM = re.compile(
    r"네이버\s*시리즈|(?<![가-힣])시리즈|카카오\s*페이지|카카페|문피아|노벨피아|노피아|조아라"
)
_PLATFORM_IDS = {
    "네이버시리즈": "naver_series",
    "시리즈": "naver_series",
    "카카오페이지": "kakaopage",
    "카카페": "kakaopage",
    "문피아": "munpia",
    "노벨피아": "novelpia",
    "노피아": "novelpia",
    "조아라": "joara",
}
_REALIZED = re.compile(
    r"^\s*(?:쪽)?(?:에서(?:도|만)?|에(?:도|만)?|(?:으)?로(?:도)?|는)?\s*"
    r"(?:(?:지금|현재|드디어|정식으로|정식|새로|오늘|이제|다시)\s*)*"
    r"(?:와서|왔|옮겼|옮겨왔|넘어왔|넘어갔|나왔|올라왔|올라와|들어왔|오픈(?:했|함)|"
    r"(?:입점|런칭|론칭|출시|이적)(?:\s*(?:했|됐|되었|완료|함|됨|중)|\s*$)|"
    r"(?:연재|서비스|판매)\s*(?:중|시작|한다|하는\s*중|하고\s*있)|읽었|봤다|보는\s*중)"
)
_BLOCK = re.compile(
    r"시절|예전|옛날|과거|이전엔|당시|철수|종료|중단|내려갔|내렸|떠났|없|아님|아닌|아니|않|못\s*|안\s*(?:왔|와|함|했|되|나|하|들어|갈|가|옴)|말고|아직|예정|희망|기원|가정|제발|언제|설마|혹시|계획|소문|려나|할까|인가|나요|냐|할\s*(?:듯|수|예정)|(?:하|되|오|가|있으)면|(?:했|왔|됐|있|하)으면|겠"
)
_CLAUSE = re.compile(r"[^.!?。！？,，;\n]+[!?！？]?")
_INLINE_URL = re.compile(r"https?://[^\s<>\"'()\[\]]+", re.IGNORECASE)
_FORMAT_CUE = re.compile(
    r"(?<![가-힣])(?:특별\s*외전|외전|개정판|완전판|무삭제판|단행본|전자책|연재본|연재판)(?=$|[\s.,!?으로은는이가을를에도만])"
)
_UNAVAILABLE = {"철수", "판매종료", "서비스종료", "삭제", "연재중단"}

_STORE_FEATURE = {
    "naver_series": r"쿠키",
    "kakaopage": r"기다무|삼다무|소장권|캐시",
    "munpia": r"골드|선작|유료",
    "novelpia": r"플러스",
}
_NONCURRENT_USE = re.compile(
    r"시절|예전|옛날|과거|당시|철수|판매\s*종료|서비스\s*종료|이탈|내려갔|떠났|예정|계획|언제|"
    r"나올|나오면|나온다면|온다면|입점할|연재하면|(?:봤|보았|읽었|썼|했)었|"
    r"(?:결제|대여|소장|이용|연재|판매)\s*(?:불가|종료|중단|안\s*[됨되돼]|못)|"
    r"(?:쿠키|캐시|골드)(?:를|가)?\s*(?:못|안\s*[됨되돼])|(?:할|될|일|쓸|볼)\s*(?:수\s*있을지|거라면)|"
    r"(?:읽고|보고)\s*싶|(?:구매|결제|대여|소장)\s*(?:하면|한다면|했다면|할\s*경우|할\s*수\s*있다면)"
    r"|(?:되|된다|옮기|나오|한|한다)면|(?:아니|않|없)(?:아|어|다|음|네|는|던|다고)"
)
_STORE_COMPARE = re.compile(r"비교|차이|어느\s*쪽|어디가\s*더|어느\s*(?:서점|플랫폼)|(?:말고|대신)")


def current_use_platform(text: str) -> str:
    mentions = list(_PLATFORM.finditer(text))
    stores = {_PLATFORM_IDS["".join(m[0].split())] for m in mentions}
    if len(stores) != 1 or _NONCURRENT_USE.search(text) or _STORE_COMPARE.search(text):
        return ""
    store = stores.pop()
    feature = _STORE_FEATURE.get(store)
    for match in mentions:
        before = text[:match.start()]
        if match[0] == "시리즈" and re.search(r"(?:영화|게임|애니|만화|소설|작품)\s*$", before):
            continue
        tail = text[match.end():]
        if re.match(r"(?:에서(?:도|만)?|로)\s*(?:(?:지금|바로|전부)\s*)?(?:구매|결제|대여|소장|보고|읽고|보는데|읽는데)", tail):
            return store
        if feature and re.match(rf"(?:에서(?:도|만)?|에|의|는|로)?\s*(?:{feature})(?![A-Za-z])", tail):
            return store
        # 결제 질문이 먼저 나오고 판매처 설명("...라서")이 따로 뒤에 올 수 있다.
        if feature and re.match(r"(?:라서|여서|이어서|니까)", tail) and re.search(
            rf"(?:{feature})(?:를|로)?\s*(?:쓸|써|결제|구매|지불|대여|소장)", before[-180:]
        ):
            return store
    return ""


_current_use_platform = current_use_platform

# Wave 39A: 한 판매처에서 작품 성적이 어떤지 알리는 글은 그 판매처의 상품에 관한 글이다.
_STORE_PLACE = r"(?:에서(?:도|는|만)?|에선|쪽(?:에서(?:도|는)?|에선)?)"
_RECEPTION_ADVERB = r"(?:(?:지금|요즘|요새|진짜|ㄹㅇ|완전|엄청|되게|꽤|벌써|이미|드디어|바로|오늘|어제|이번에?)\s*)*"
_RECEPTION = (
    r"(?:(?:흥행|반응|매출|성적|순위|랭킹|차트|조회수|별점)(?:이|가|은|는|도)?\s*" + _RECEPTION_ADVERB
    + r"(?:(?:개|존나|ㅈㄴ)?\s*(?:좋|잘|대박|미쳤|높|올랐|떡상|폭발|터졌|괜찮|나오|찍|상위|[0-9]+\s*위|일\s*위)))"
    r"|(?:개|존나|ㅈㄴ)?\s*잘\s*(?:됐|되네|되는|되고|나가|나오|나왔|팔리|팔렸)"
    r"|흥행\s*(?:함|했|중|하네|하는\s*중|하고\s*있|작(?:이|임|됨))"
    r"|(?:랭킹|차트|순위|투베|투데이\s*베스트|골드\s*베스트|골베|베스트|밀리언(?:\s*페이지)?)(?:에|을|를|도|까지)?\s*"
    + _RECEPTION_ADVERB + r"(?:[0-9]+\s*위|일\s*위|진입|들어[갔감왔옴]|올라[갔감왔옴]|올랐|찍[었음네]|달성|입성|등극|갔|감(?=$|[\s.!~ㅋㅎ])|땄|먹[었음])"
    r"|(?:[0-9]+|일)\s*위\s*(?:찍|함|했|달성|임|네|다|까지|로)"
    r"|떡상(?:함|했|중|하네)?|대박\s*(?:났|남|침|쳤|터)"
)
_STORE_RECEPTION = re.compile(r"\s*(?:" + _STORE_PLACE + r")?\s*" + _RECEPTION_ADVERB + r"(?:" + _RECEPTION + r")")
_STORE_RECEPTION_PLACED = re.compile(r"\s*" + _STORE_PLACE + r"\s*" + _RECEPTION_ADVERB + r"(?:" + _RECEPTION + r")")
# 아직 일어나지 않은 일, 스타일을 뜻하는 판매처 이름, 다른 작품의 판매처는 상품을 지정하지 않는다.
_UNREALIZED_RECEPTION = re.compile(
    r"(?:할|될|갈|올|칠|날|낼|찍을|들어갈|나올|먹을)\s*(?:듯|것|거|까|지|수|만|텐)|[하되가오나]면|(?:했|됐|갔|왔|났)으면|려나|ㄹ까|"
    r"겠|예정|기원|가즈아|가자|바람|희망|언제|아직|못\s|안\s*(?:됐|되|나|찍|들)|없|"
    r"기(?:를|만|는)?\s*(?:빈다|빌|바라|바란|바랐|원한)|(?:\d+|몇|수)\s*(?:년|개월|달)\s*전|"
    r"(?:다른|딴)\s*(?:책|작품|소설)\s*(?:의\s*)?(?:얘기|이야기|성적|말)|"
    r"(?:책|작품|소설)(?:들)?\s*보다")
_STORE_AS_STYLE = re.compile(r"^\s*(?:에서(?:도|는|만)?|에선|쪽)?\s*(?:감성|스타일|풍|식|류|스러|같|유행작|유행|인기작|대표작|출신|작품들|소설들|독자|"
                             r"아재|틀딱|취향)")
_RECEPTION_QUALIFIER = re.compile(
    r"^\s*(?:길\s*(?:바라|바란|바랐|빈다|빌|원한)|"
    r"(?:았|었)?(?:다는|단|던|다고\s*한)\s*(?:건|게|것[은이]?|말[은이]?)?\s*"
    r"(?:(?:거짓말|거짓)(?:이다|이야|입니다|임|이었다|이었다고|[.!?\s]*$)|사실[이은]?\s*아니|"
    r"(?:작년|재작년|지난해|지난달|예전|그때)(?:의)?\s*(?:이야기|얘기|일)))")


def store_reception_platform(text: str, names) -> str:
    """글이 이 작품의 판매·순위·반응을 전하는 유일한 판매처.

    작품명이 판매처 바로 앞에 오거나("X 시리즈에서 잘됐네") 같은 절에서 뒤따라야 한다
    ("문피아에서 X 투베 찍었네"). "X 시리즈"는 작품군 이름이기도 하므로 `시리즈`만 쓰였으면 장소 조사가
    필요하다. 판매처가 둘이거나, 과거·미래의 입점이거나, 비교하는 글은 어느 판매처도 지정하지 않는다."""
    # 글쓴이가 거짓이라는 말을 명시적으로 부정해 결과를 긍정할 수 있다.
    text = re.sub(r"((?:다는|단|던)\s*(?:건|것은|말은|게)\s*)거짓(?:말)?(?:이|은)?\s*아니다", r"\1사실이다", text)
    mentions = list(_PLATFORM.finditer(text))
    stores = {_PLATFORM_IDS["".join(m[0].split())] for m in mentions}
    keys = sorted({_compact(n) for n in names if n and len(_compact(n)) >= 2}, key=len, reverse=True)
    if len(stores) != 1 or not keys or _NONCURRENT_USE.search(text) or _STORE_COMPARE.search(text):
        return ""
    store = stores.pop()
    for match in mentions:
        start = max((text.rfind(ch, 0, match.start()) for ch in ".!?。！？;\n"), default=-1) + 1
        ends = [i for ch in ".!?。！？;\n" if (i := text.find(ch, match.end())) >= 0]
        end = min(ends) if ends else len(text)
        before, tail = text[start:match.start()], text[match.end():end]
        if match[0] == "시리즈" and re.search(r"(?:영화|게임|애니|만화|소설|작품)\s*$", before):
            continue
        if _STORE_AS_STYLE.match(tail) or _UNREALIZED_RECEPTION.search(before + tail):
            continue
        lead = _compact(re.sub(r"(?:은|는|이|가|도|요즘|요새|지금)?\s*$", "", before))
        named_before = any(lead.endswith(key) for key in keys)
        cue = (_STORE_RECEPTION_PLACED if match[0] == "시리즈" else _STORE_RECEPTION).match(tail)
        if named_before and cue and not _RECEPTION_QUALIFIER.match(tail[cue.end():]):
            return store
        placed = re.match(r"\s*" + _STORE_PLACE + r"\s*(.{2,40}?)(?:은|는|이|가|도)?\s+" + _RECEPTION_ADVERB
                          + r"(?:" + _RECEPTION + r")", tail)
        if placed and not before.strip() and _compact(placed[1]) in keys and not _RECEPTION_QUALIFIER.match(tail[placed.end():]):
            return store
    return ""


def names_purchase_target(text: str, title: str, aliases, store: str, rivals=()) -> bool:
    """여러 작품이 나오는 글에서는 선택한 작품이 구매·읽기 단서 바로 앞에 있어야 한다."""
    parts = title.split()
    names = {title, *aliases}
    if len(parts) > 2 and len(_compact("".join(parts[:2]))) >= 4:
        names.add(" ".join(parts[:2]))
        stem = re.sub(r"(?<=[가-힣])[이가은는을를]$", "", parts[1])
        if len(stem) >= 2:
            names.add(parts[0] + " " + stem)
    cue = _STORE_FEATURE.get(store, r"(?!)")
    for name in names:
        if len(_compact(name)) < 2:
            continue
        pattern = r"(?<!\w)" + r"\s*".join(map(re.escape, name.split())) + r"(?:을|를|에|는|은)?\s+"
        for match in re.finditer(pattern + rf"(?:(?:{_PLATFORM.pattern})(?:에서|로)?\s*)?(?:{cue}|결제|대여|소장|읽고|보는데)", text):
            # 언급된 경쟁작 이름 끝에 있는 짧은 제목은 더 긴 제목에 속한다.
            prefix = _compact(text[:match.start()] + name)
            if not any(len(_compact(r)) > len(_compact(name)) and prefix.endswith(_compact(r)) for r in rivals):
                return True
    return False


def _preferences(text: str) -> tuple[set[str], set[str]]:
    platforms, formats = set(), set()
    for clause in _CLAUSE.findall(text):
        if clause.endswith(("?", "？")):
            continue
        mentions = list(_PLATFORM.finditer(clause))
        for i, match in enumerate(mentions):
            tail = clause[match.end() : mentions[i + 1].start() if i + 1 < len(mentions) else len(clause)]
            context = tail if i else clause[: match.start()] + tail
            if (
                match[0] == "시리즈"
                and clause[: match.start()].strip()
                and re.search(r"읽었|봤다|보는\s*중", tail)
            ):
                continue
            if _REALIZED.match(tail) and not _BLOCK.search(context):
                platforms.add(_PLATFORM_IDS["".join(match[0].split())])
        if _BLOCK.search(clause):
            continue
        for match in _FORMAT_CUE.finditer(clause):
            word = "".join(match[0].split())
            formats.add(next(k for k, pat in _EDITION.items() if pat.fullmatch(word)))
    return platforms, formats


def _available(item: PlatformListingRecord) -> bool:
    return "".join((item.finish_state or "").split()) not in _UNAVAILABLE


def _rank(item: PlatformListingRecord) -> tuple:
    return (
        not _available(item),
        item.edition_format != "serial",
        not (item.views or item.chapter_count),
        -item.views,
        -item.chapter_count,
        item.canonical_url,
    )


class _ReadIndex:
    """UTF-8 payload를 압축된 형태로 두고, 호출자에게 반환할 레코드만 디코딩한다."""

    def __init__(self, connection: sqlite3.Connection):
        self.records = []
        self.by_title_author = {}
        self.additional_matches = {}
        self.by_url = {}
        self.listings = {}
        by_id = {}
        rows = connection.execute("""SELECT canonical_work_id, norm_base_title, norm_authors_json,
            CAST(json_array(canonical_work_id,display_title,norm_base_title,norm_authors_json,
                primary_synopsis,merged_tags_json,l1_aliases_json,l1_characters_json,total_views,
                listing_count,platform_count) AS BLOB)
            FROM work_entity""")
        for wid, title, authors, packed in rows:
            index = len(self.records)
            by_id[wid] = index
            self.records.append(packed)
            for author in json.loads(authors):
                key = (title, author)
                if self.by_title_author.setdefault(key, index) != index:
                    self.additional_matches.setdefault(key, []).append(index)
        rows = connection.execute("""SELECT p.canonical_work_id,p.canonical_url,
            CAST(json_array(p.edition_id,e.edition_format,p.platform,p.product_id,p.raw_title,
                p.authors_json,p.views,p.chapter_count,p.finish_state,p.age_grade,p.category) AS BLOB)
            FROM platform_listing p JOIN edition_entity e ON p.edition_id=e.edition_id
            ORDER BY p.canonical_work_id,p.canonical_url""")
        for wid, group in itertools.groupby(rows, key=lambda r: r[0]):
            index = by_id[wid]
            entries = []
            for _, url, packed in group:
                self.by_url[url] = index
                entries.append((url, packed))
            self.listings[wid] = tuple(entries)

    def decode_listings(self, wid: str) -> tuple[PlatformListingRecord, ...]:
        result = []
        for url, packed in self.listings.get(wid, ()):
            edition_id, fmt, platform, pid, title, authors, *metadata = json.loads(packed)
            result.append(
                PlatformListingRecord(
                    wid, edition_id, fmt, platform, pid, url, title, tuple(json.loads(authors)), *metadata
                )
            )
        return tuple(result)


class WorkEntityGraph:
    """불변 스냅샷. None이면 조회를 끈다. 명시한 파일이 없거나 호환되지 않으면 예외를 던진다.

    기본값은 작은 조회 색인을 한 번에 적재해 병렬 배치의 지연을 줄인다.
    preload=False는 잠금을 건 읽기 전용 SQLite 연결과 크기가 제한된 캐시를 쓴다.
    다른 스냅샷으로 바꾸려면 새 인스턴스를 만든다.
    """

    def __init__(self, db_path: str | Path | None, *, preload: bool = True):
        self._lock = threading.RLock()
        self._closed = False
        self._conn = None
        self._index = None
        self._disabled = db_path is None
        if db_path is not None:
            path = Path(db_path).resolve(strict=True)
            conn = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True, check_same_thread=False)
            try:
                conn.execute("PRAGMA query_only=ON")
                if (
                    conn.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID
                    or conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION
                ):
                    raise ValueError("Incompatible work entity graph schema")
                if preload:
                    self._index = _ReadIndex(conn)
                    conn.close()
                else:
                    self._conn = conn
            except BaseException:
                conn.close()
                raise
        self._lookup_url = lru_cache(maxsize=4096)(self._work_for_url)
        self._lookup_title = lru_cache(maxsize=1024)(self._works_for_title)
        self._lookup_listings = lru_cache(maxsize=2048)(self._listings)
        self._decode_work = lru_cache(maxsize=4096)(self._indexed_work)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            for cache in (self._lookup_url, self._lookup_title, self._lookup_listings, self._decode_work):
                cache.cache_clear()
            self._index = None
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _rows(self, sql: str, key: str) -> list:
        with self._lock:
            self._require_open()
            return self._conn.execute(sql, (key,)).fetchall() if self._conn is not None else []

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("WorkEntityGraph is closed")

    @staticmethod
    def _work(row: tuple) -> WorkEntityRecord:
        wid, title, base, authors, synopsis, tags, aliases, people, views, count, platforms = row
        return WorkEntityRecord(
            wid,
            title,
            base,
            tuple(json.loads(authors)),
            synopsis,
            tuple(json.loads(tags)),
            tuple(json.loads(aliases)),
            tuple(json.loads(people)),
            views,
            count,
            platforms,
        )

    def _work_for_url(self, url: str) -> WorkEntityRecord | None:
        index = self._index
        if index is not None:
            n = index.by_url.get(url)
            return self._decode_work(n) if n is not None else None
        rows = self._rows(
            "SELECT w.* FROM platform_listing p JOIN work_entity w USING(canonical_work_id) "
            "WHERE p.canonical_url=?",
            url,
        )
        return self._work(rows[0]) if rows else None

    def _indexed_work(self, n: int) -> WorkEntityRecord:
        index = self._index
        if index is None:
            raise RuntimeError("WorkEntityGraph is closed")
        return self._work(json.loads(index.records[n]))

    def _works_for_title(self, base: str) -> tuple[WorkEntityRecord, ...]:
        return tuple(
            self._work(r)
            for r in self._rows(
                "SELECT * FROM work_entity WHERE norm_base_title=? ORDER BY canonical_work_id", base
            )
        )

    def _listings(self, wid: str) -> tuple[PlatformListingRecord, ...]:
        index = self._index
        if index is not None:
            return index.decode_listings(wid)
        rows = self._rows(
            """SELECT p.canonical_work_id,p.edition_id,e.edition_format,p.platform,p.product_id,
            p.canonical_url,p.raw_title,p.authors_json,p.views,p.chapter_count,p.finish_state,p.age_grade,p.category
            FROM platform_listing p JOIN edition_entity e ON e.edition_id=p.edition_id
            WHERE p.canonical_work_id=? ORDER BY p.canonical_url""",
            wid,
        )
        return tuple(PlatformListingRecord(*r[:7], tuple(json.loads(r[7])), *r[8:]) for r in rows)

    def resolve_by_url(self, canonical_url: str) -> WorkEntityRecord | None:
        self._require_open()
        url = canonical_official_url(canonical_url)
        return self._lookup_url(url) if url else None

    def resolve_by_title_author(self, title: str, authors: Sequence[str]) -> list[WorkEntityRecord]:
        self._require_open()
        keys = author_keys(authors)
        base = edition_and_title(title)[1]
        index = self._index
        if index is not None:
            ids = set()
            for author in keys if base else ():
                key = (base, author)
                if (n := index.by_title_author.get(key)) is not None:
                    ids.add(n)
                    ids.update(index.additional_matches.get(key, ()))
            return sorted((self._decode_work(n) for n in ids), key=lambda w: w.canonical_work_id)
        return (
            [w for w in self._lookup_title(base) if keys.intersection(w.norm_authors)]
            if keys and base
            else []
        )

    def get_listings(self, canonical_work_id: str) -> tuple[PlatformListingRecord, ...]:
        self._require_open()
        return self._lookup_listings(canonical_work_id)

    def cross_platform_urls(self, canonical_url_or_work_id: str) -> tuple[str, ...]:
        key = canonical_url_or_work_id
        if not key.startswith("work_"):
            record = self.resolve_by_url(key)
            if record is None:
                return ()
            key = record.canonical_work_id
        return tuple(r.canonical_url for r in self.get_listings(key))

    def select_best_listing(
        self,
        canonical_work_id: str,
        *,
        post_title: str = "",
        post_body: str = "",
        current_url: str = "",
        explicit_direct_url: str = "",
    ) -> ListingResolutionResult:
        listings = self.get_listings(canonical_work_id)
        if not listings:
            return ListingResolutionResult(
                None, "graph_disabled" if self._disabled else "work_not_found", False
            )
        urls = {x.canonical_url: x for x in listings}
        current = canonical_official_url(current_url)
        text = post_title + "\n" + post_body

        def resolved(item, reason):
            return ListingResolutionResult(item, reason, bool(current_url and current != item.canonical_url))

        direct = canonical_official_url(explicit_direct_url)
        if direct in urls:
            return resolved(urls[direct], "direct_url")
        links = {
            canonical_official_url(u.rstrip(".,;:!？。")) for u in _INLINE_URL.findall(text)
        } & urls.keys()
        if links:
            item = urls[current] if current in links else min((urls[url] for url in links), key=_rank)
            return resolved(item, "direct_url")
        if not any(_available(item) for item in listings):
            return ListingResolutionResult(None, "no_available_listing", False)
        text = unicodedata.normalize("NFKC", _INLINE_URL.sub(" ", text))
        for title in sorted({edition_and_title(r.raw_title)[2] for r in listings}, key=len, reverse=True):
            if title:
                text = text.replace(title, " ")
        platforms, formats = _preferences(text)
        pool = listings
        reason = ""
        existing = urls.get(current)
        use = current_use_platform(text)
        if existing and _STORE_COMPARE.search(text) and (
            len({_PLATFORM_IDS["".join(m.split())] for m in _PLATFORM.findall(text)}) > 1 or len(formats) > 1
        ):
            return resolved(existing, "kept_current")
        if use and existing and not formats and not platforms:
            if use == existing.platform:
                return resolved(existing, "kept_current")
            matches = [item for item in listings if item.platform == use and _available(item)
                       and item.edition_format == existing.edition_format
                       and author_keys(existing.authors) & author_keys(item.authors)]
            if len(matches) == 1:
                return resolved(matches[0], "current_platform_use")
            return resolved(existing, "kept_current")
        if len(platforms) == 1:
            matches = tuple(x for x in pool if x.platform in platforms and _available(x))
            if matches:
                pool, reason = matches, "realized_platform"
        if len(formats) == 1:
            matches = tuple(x for x in pool if x.edition_format in formats and _available(x))
            if matches:
                pool, reason = matches, reason or "explicit_edition"
        if existing in pool and existing.edition_format == "serial" and _available(existing):
            populated_alternative = any(
                x.edition_format == "serial" and _available(x) and (x.views or x.chapter_count) for x in pool
            )
            if existing.views or existing.chapter_count or not populated_alternative:
                return resolved(existing, reason or "kept_current")
        best = min(pool, key=_rank)
        return resolved(
            best, reason or ("default_serial" if best.edition_format == "serial" else "default_listing")
        )
