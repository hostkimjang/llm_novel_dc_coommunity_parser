"""Hybrid M3 카탈로그 검색, 작품 묶기, 표기 근거 확인, 공개 판정 투영.

M2.5의 CatalogV2 검색기와 Adapter v3.5 가드를 외부 의존 없이 운영용으로 옮겼다.
병렬 worker(--parallel 12)가 함께 써도 안전하며 다음을 강제한다.
  - 공개하려면 검증된 공식 URL이 있어야 한다.
  - 인용문은 UTF-8 바이트 단위로 원문과 일치해야 한다.
  - 댓글 탈선, 웹툰 OCR, 낚시글, 비교 비유, 팬픽 괄호 표기를 가드로 막는다.
  - 도메인 규칙: 별칭·작품 근거가 분명하면 '갤'/'갤러리' 표기(예: 아생갤)를 디시 갤러리로 보고
    무조건 버리지 않는다.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import threading
import unicodedata
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

from .. import promotion_gate as gate

VERSION = "hybrid-m3-v1"
FIELDS = ("title", "body", "comments", "ocr")

TRUSTED_HOSTS = {
    "novelpia.com",
    "book.novelpia.com",
    "novel.munpia.com",
    "munpia.com",
    "www.munpia.com",
    "series.naver.com",
    "page.kakao.com",
    "ridibooks.com",
    "www.joara.com",
    "joara.com",
}

PLATFORM_TRUST_ORDER = {
    "novelpia.com": 0,
    "book.novelpia.com": 1,
    "novel.munpia.com": 2,
    "www.munpia.com": 2,
    "munpia.com": 2,
    "series.naver.com": 3,
    "page.kakao.com": 4,
    "ridibooks.com": 5,
    "www.joara.com": 6,
    "joara.com": 6,
}

NEGATIVE_ROLES = {
    "comparison_reference",
    "illustration_example",
    "author_other_work",
    "real_community",
    "contextual_mention",
}

CHOSEONG = (
    "ㄱ", "ㄲ", "ㄴ", "ㄷ", "ㄸ", "ㄹ", "ㅁ", "ㅂ", "ㅃ", "ㅅ",
    "ㅆ", "ㅇ", "ㅈ", "ㅉ", "ㅊ", "ㅋ", "ㅌ", "ㅍ", "ㅎ",
)
CHO_SET = set(CHOSEONG)

WORD_SPLIT_RE = re.compile(r"[^가-힣a-zA-Z0-9]+")
PARTICLE_SUFFIX_RE = re.compile(
    r"(?:으로|부터|까지|처럼|보다|한테|에게|에서|은|는|이|가|을|를|의|도|에|서|로|와|과|야|아|임|들|만)$"
)
ALIAS_ENDING_RE = re.compile(r"(?:왔음|인가요|이네|옴|임|보다보니(?:까)?|보면서|읽다보니(?:까)?)$")
DERIVATIVE_RIVAL = re.compile(
    r"^\s*\[|패러디|팬\s*(?:픽|소설)|2차\s*창작|스핀\s*오프|외전(?:\s|$)"
    r"|(?<!\w)(?:연재\s*)?공지(?:사항)?(?!\w)"
    r"|연재\s*기원|수정\s*전|화수\s*모음|모음집|X\s*파일", re.I,
)
STORE_DECORATION_RE = re.compile(
    r"\s+[-|·–—]\s*(?:네이버\s*시리즈|NAVER(?:\s+SERIES)?|문피아(?:\s*웹소설)?|Munpia|"
    r"노벨피아|Novelpia|카카오페이지|리디북스?|조아라)\s*$", re.I,
)
MAX_T1_CANDIDATES = 5
RESERVED_ALIAS_LIMIT = 4096  # v8에는 74쌍이 들어 있다. 상한은 메모리 사용만 제한한다.
TRAILING_HANJA_PAREN_RE = re.compile(
    r"\s*[\(\[（]([\u4e00-\u9fff]{2,})[\)\]）](?=\s*(?:[\[\(][^\]\)]+[\]\)]|$))"
)
TRAILING_SITE_SUFFIX_RE = re.compile(
    r"\s*(?:[-|·–—]\s*(?:웹소설|노벨피아|문피아|카카오페이지|네이버\s*시리즈|리디북스?|연재|소설)\s*)+$",
    re.IGNORECASE,
)
LEADING_BRACKET_RE = re.compile(r"^\s*[\[【]([^\]】]{1,48})[\]】]\s*(.+)$")
EDITION_TAG_RE = re.compile(
    r"^(?:완결|연재본?|단행본|개정판?|선공개|독점|무료|체험판|외전|특전|합본|e북|전자책|무협|판타지|현판|로판|19금|성인|BL|GL|TS|노블레스|플러스|PLUS|챌린지)$",
    re.IGNORECASE,
)
EDITION_BRACKET_RE = re.compile(
    r"[\[\(（](?:완결|연재본?|단행본|개정판?|선공개|독점|무료|체험판|외전|특전|합본|e북|전자책|[^\]]*판)[\]\)）]",
    re.IGNORECASE,
)
FANFIC_CUE_RE = re.compile(
    r"(팬픽|패러디|2차\s*창작|크로스오버|합작|노벨피아\s*패러디|조아라\s*패러디|ts팬픽)",
    re.IGNORECASE,
)
WEBTOON_OCR_RE = re.compile(
    r"(?:kakao\s*webtoon|naver\s*webtoon|카카오\s*웹툰|네이버\s*웹툰|레진코믹스|봄툰|탑툰)",
    re.IGNORECASE,
)
NOVEL_OCR_RE = re.compile(
    r"(?:노벨피아|문피아|네이버\s*시리즈|조아라|작가명|회차\s*\d+|\d+화\s+작가)",
    re.IGNORECASE,
)
SIMILE_RE = re.compile(r"(?:이거\s*주인공이|주인공이).{0,25}(?:느낌|생각나|닮았)")
AUTHOR_NEW_WORK_RE = re.compile(
    r"(?:[가-힣a-zA-Z0-9]{2,8}\s*(?:신작|차기작|후속작)|작가\s*(?:공모전|복귀|신작|차기작|근황|연중))"
)
READING_CUE_RE = re.compile(
    r"(?:\d+화|완결|연재|하차|명작|재밌|꿀잼|전개|주인공|필력|정주행|찍먹|분량|표지|일러|최신화|연참)"
)
NOISE_TITLE_RE = re.compile(
    r"^(?:ㅎㅇ|하이|안녕|출첵|자러감|잘자|심심|배고파|점메추|저메추|ㅋㅋ+|ㅎㅎ+|ㅠㅠ+|ㅇㅇ|\?+|!+|\.+)$"
)
TITLE_QUESTION_RE = re.compile(
    r"(?:제목|ㅈㅁ|뭐임|뭔지|알려|찾는|찾아|궁금|작품명|기억|이름\s*뭐|소설\s*찾|(?:무슨|어느)\s*(?:소설|작품))"
)
BAIT_COMMENT_RE = re.compile(r"(?:날\s*낚았어|낚시글|낚였네|어그로|완장)")
RECOMMENDATION_REQUEST_RE = re.compile(
    r"추천\s*(?:좀|부탁|받(?:을|고\s*싶|습니다|아요|[?？]|\s*$)|알려|해\s*(?:줘|주세요|주실|줄|봐|[?？]|$))"
    r"|(?:소설|작품)\s*추천(?:\s*(?:좀|부탁|가능|바람)|[?？]|\s*$)|(?:소설|작품)\s*없나"
    r"|(?:무슨|어떤)\s*(?:소설|작품)\s*(?:볼까|읽을까)", re.M
)
GENRE_FRAME_RE = re.compile(r"(?:비슷한|유사한)\s*(?:소설|작품)|무슨\s*맛으로\s*봄")
WORK_QUIZ_RE = re.compile(r"(?:첫\s*문장|장면|대사|줄거리|소설|작품|제목).{0,18}(?:맞[혀히추춰]|퀴즈)|퀴즈.{0,24}(?:첫\s*문장|소설|작품|제목)")
STORY_CONTEXT_RE = re.compile(
    r"\d+\s*(?:화|회차|부|권)|(?:이번|지난|최신|오늘)\s*(?:화|회차|에피)"
    r"|(?:주인공|쥔공|등장인물|악역|주역|현지인|소꿉친구|세계관|권능|나레이션|복선|반전|분기점|갈등|회차|에피소드|가독성|문체)"
)
_INITIAL_TITLE_REQUEST = r"(?<!\w)ㅈㅁ(?:\s*(?:뭐(?:임|야)?|뭔가요|머임|좀|[?？]))(?!\w)"
SINGLE_TITLE_REQUEST_RE = re.compile(
    r"(?:제목|작품명|소설명|(?:책|작품)\s*이름)(?:이|을|은)?\s*(?:뭐|뭔|뭘|머|좀|알|찾|기억|궁금|아는|아시)"
    r"|(?:무슨|어느|어떤)\s*(?:소설|작품)|이\s*(?:소설|작품)(?:은|이)?\s*(?:뭐|뭔|머)"
    r"|(?:어디|어느\s*작품)(?:에|서)?\s*나오|(?:소설|작품|책)(?:을)?\s*찾(?:습니다|아요|아\s*줘)"
    + "|" + _INITIAL_TITLE_REQUEST
)
SCENE_CLUE_RE = re.compile(r"주인공|등장인물|캐릭터|장면|대사|줄거리|표지|삽화|이\s*짤|옛날에\s*(?:본|읽)")
CLUE_REQUEST_RE = re.compile(r"찾아\s*(?:줘|주)|찾습니다|알려\s*(?:줘|주)")
MULTIPLE_TITLE_REQUEST_RE = re.compile(
    r"(?:두|세|여러|[2-9])\s*(?:편|개|작품|소설|권)(?:의)?[^.!?\n]{0,18}(?:제목|작품명|찾아|찾습)"
    r"|(?:작품|소설|책)들(?:의)?\s*(?:제목|이름)|각각(?:의)?\s*(?:제목|작품명)"
)
POLITICAL_NEWS_OCR_RE = re.compile(
    r"(?:대장동|쌍방울|국회의원|대통령|검찰|사외이사|주주|분양업자|건설업자)"
)
WEBTOON_OR_VIEWER_BLOCK_RE = re.compile(
    r"(?:/comic/|/webtoon/|/novel/viewer/|toptoon|lezhin|bomtoon|웹만화\s*전용)",
    re.IGNORECASE,
)

GALLERY_ROLES = {"장붕이", "장빙이", "개장빙", "장붕", "장빙", "장갤러", "고닉", "유동", "파딱", "주딱", "완장"}
GENERIC_ENTITY_NAMES = GALLERY_ROLES | {
    "주인공", "여주", "남주", "히로인", "성녀", "마왕", "용사", "황제", "황녀",
    "공작", "영애", "천마", "아빠", "엄마", "선생", "선생님", "작가", "고닉", "유동",
    "이유", "사람", "남자", "여자", "친구", "노예", "기사", "마법사", "대장",
}
GENERIC_STOP_ABBREV = {
    "아카데미", "회귀자", "헌터물", "판타지", "로맨스", "마법사", "주인공", "히로인",
    "소꿉친구", "살아남기", "되었다", "이야기", "사용법", "생활기", "생존기",
}
COMMUNITY_TERMS = {
    "나작소", "장르소설", "장갤", "웹소설", "웹툰", "노벨피아", "문피아", "카카페",
    "카카오페이지", "시리즈", "리디", "리디북스", "조아라", "독자", "작가", "연재", "완결", "인방", "버튜버",
}
COMMON_ADVERBS = set("이리 저리 그리 여기 거기 저기 어디 모두 자주 매우 아마 이미 아직 다시 정말 진짜".split())
GENERIC_2CHAR_WORDS = COMMUNITY_TERMS | GALLERY_ROLES | COMMON_ADVERBS | {
    "소설", "작품", "장르", "추천", "제목", "웹툰", "만화", "애니", "게임",
    "작가", "주인", "주인공", "여주", "남주", "현대", "판타", "판타지", "무협",
    "회귀", "회귀자", "빙의", "환생", "아카", "아카데미", "기사", "천마", "헌터",
    "마법", "마법사", "마법소녀", "대장장이", "성녀", "성녀님", "하남자", "핑챙",
    "하렘", "고아", "북부", "공작", "황녀", "아이", "생활", "이야", "세계",
    "최강", "마왕", "용사", "신작", "전작", "차기작", "후속작",
    "살아남기", "되었다", "이야기", "사용법", "생활기", "생존기",
}


# --- Wave 31 (U2/U3): 화자 스레드·제목 질문·토큰화 공용 함수 ---
# 프롬프트 직렬화가 댓글 앞에 붙이는 역할 태그. 예: "[C2→C1 · 글쓴이(확인)] ".
COMMENT_THREAD_TAG_RE = re.compile(r"\[C\d{1,3}(?:→C\d{1,3})? · [^\]\n]{1,16}\] ?")
# 누구나 쓸 수 있는 닉네임. IP까지 일치하지 않으면 글쓴이로 보지 않는다.
ANON_NICKS = frozenset({"", "ㅇㅇ", "ㅇ", "ㅇㅇㅇ", "익명", "유동"})
# Wave 31B: 이 글에 나온 한 작품이 무엇인지 묻는 질문만 받는다. 명사가 질문을 끝맺어야 하므로("뭔 소설임",
# "무슨 작품?") 평서문("무슨 작품이든 ...")이나 무엇을 읽는지 묻는 설문은 해당하지 않는다.
_TITLE_QUERY_NOUN = r"(?:책|소설|작품|웹소설?|겜|게임|작(?!품|가|중|업|성|화))"
_TITLE_QUERY_TAIL = r"(?=\s*(?:$|[?？]|임|이야|이냐|이에요|이죠|이지|인가|인지|인데|입니까|냐|얘기|이름|제목))"
COMMENT_TITLE_QUERY_RE = re.compile(
    r"(?:제목|작품\s*명|작품\s*이름)(?:이|은|도)?\s*(?:[?？]|뭐|뭔|머|먼|좀|알려|궁금|$)"
    r"|^\s*(?:제목|작품\s*명)\s*[!~.ㄱ]+\s*$"
    r"|ㅈㅁ(?:[?？]|\s|$)"
    r"|^\s*(?:(?:이거|이건|이게|그거|저거)\s*)?뭔데\s*[?？]*\s*$"
    r"|(?:이거|이건|이게|그거|저거|짤|본문)\s*뭐\s*(?:읽|보)는"
    r"|(?:무슨|뭔|먼|어느)\s*" + _TITLE_QUERY_NOUN + _TITLE_QUERY_TAIL
)
_TITLE_QUERY_EXCLUDE_RE = re.compile(
    r"추천|비슷한|유사한|같은\s*(?:소설|작품)|무슨\s*맛|다들|요즘|요새|너네|니들|님들|여러분|보통")
_WHICH_WORK = r"(?:무슨|뭔|먼)\s*(?:작품|소설|웹소설?|책)"
# 등록된 표기 바로 뒤에 회차나 연번이 붙은 꼴: "회귀썰24)", "괴담텔120화", "약먹마300".
_ATTACHED_COUNTER_RE = re.compile(
    r"^([가-힣]{2,12})(\d{1,4})(화|편|권|회|부|장)?(?:까지|부터|에서|째|쯤|은|는|이|가|을|를|도|에)?$")
RARE_SUFFIX_MAX_DF = 10
NESTED_FICTION_RE = re.compile(
    r"(?:소설|작품|게임|만화|웹툰|드라마|영화|작)\s*(?:속|중|내)\s*(?:의\s*)?(?:원작|소설|작품|게임|만화|웹툰|드라마|영화|책|극)"
    r"|작중작|극중극|액자\s*(?:식|소설)"
)
_EVIDENCE_SENTENCE_RE = re.compile(r"[.!?。！？;\n]+")


def comment_title_query(text: str) -> bool:
    """어떤 작품인지 묻는 댓글. 추천 요청은 여기에 해당하지 않는다."""
    text = str(text or "")
    return bool(COMMENT_TITLE_QUERY_RE.search(text)) and not _TITLE_QUERY_EXCLUDE_RE.search(text)


def counter_stem(token: str, context: Optional[str] = None, *, search: bool = False) -> str:
    """붙어 있는 회차·연번 앞의 한글 표기를 반환한다. 없으면 ''.

    회차 단위("120화", "3권")가 붙으면 항상 인정한다. 숫자만 있으면("365") 제품 버전이나 연도일 수도 있다.
    그래서 후보 검색(`search=True`)이 아닐 때는 `context`가 연재 머리글처럼 숫자를 닫거나("68)")
    읽기·이야기 단서를 담고 있어야 센다."""
    match = _ATTACHED_COUNTER_RE.match(token or "")
    if not match:
        return ""
    if match[3] or search:
        return match[1]
    if not context:
        return ""
    header = re.search(re.escape(match[1]) + r"\s*" + match[2] + r"\s*[)\]】〕>]", context)
    return match[1] if header or READING_CUE_RE.search(context) or STORY_CONTEXT_RE.search(context) else ""


def nested_fiction_lead(lead) -> bool:
    """검색 발췌의 한 문장이 글쓴이의 단서 전체를 제안 작품 속 작중작으로 설명하면 True."""
    if not isinstance(lead, dict):
        return False
    clue = norm_compact(lead.get("post_clue") or "")
    if not clue:
        return False
    for sentence in _EVIDENCE_SENTENCE_RE.split(str(lead.get("web_evidence") or "")):
        for marker in NESTED_FICTION_RE.finditer(sentence):
            after = norm_compact(sentence[marker.end():])
            if 0 <= after.find(clue) <= 24:
                return True
            # Wave 31B: 어순이 반대인 "<clue>은 <work>의 작중작이다". 표지가 절을 끝맺는다.
            before = norm_compact(sentence[:marker.start()])
            if clue in before and (len(after) <= 6 or _NESTED_PREDICATE_RE.match(after)):
                return True
    return False


_NESTED_PREDICATE_RE = re.compile(r"(?:이다|입니다|임|이며|이고|이자|이라|으로|로서|로등장|중하나|의하나)")
_TRACKING_PARAM_RE = re.compile(r"^(?:utm_\w+|fbclid|gclid|igshid|mc_[a-z]+|ref|ref_src|source|share|spm|from|si)$", re.I)


def source_identity(url: str) -> str:
    """링크 형태가 달라도 같은 웹 페이지를 하나로 본다. 추적 매개변수, fragment, scheme, 끝 슬래시를 뺀다."""
    parts = urlsplit(str(url or "").strip())
    if not parts.netloc:
        return str(url or "").strip()
    query = "&".join(sorted(pair for pair in parts.query.split("&")
                            if pair and not _TRACKING_PARAM_RE.match(pair.split("=", 1)[0])))
    host = parts.netloc.casefold().removeprefix("www.").removeprefix("m.")
    return host + parts.path.rstrip("/") + ("?" + query if query else "")


def digest_json(obj: Any) -> str:
    return sha256(
        json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def norm_compact(text: str) -> str:
    return re.sub(r"[^가-힣ㄱ-ㅎㅏ-ㅣa-z0-9]+", "", str(text or "").casefold())


def author_credits(names):
    result = {}
    if isinstance(names, str):
        names = [names]
    for raw in names or ():
        display = str(raw or "").strip()
        while len(display) >= 2 and (display[0], display[-1]) in {
                ("[", "]"), ("(", ")"), ("【", "】"), ("（", "）")}:
            display = display[1:-1].strip()
        stripped = "".join(c for c in display if not unicodedata.category(c).startswith("S"))
        normalized = "".join(c for c in unicodedata.normalize("NFKC", stripped).casefold() if c.isalnum())
        if normalized and normalized not in {"null", "none", "미상", "작자미상"}:
            result[normalized] = display
    return result


def strip_trailing_hanja_paren(title: str) -> str:
    s = (title or "").strip()
    cleaned = TRAILING_SITE_SUFFIX_RE.sub("", s).strip()
    cleaned = TRAILING_HANJA_PAREN_RE.sub("", cleaned).strip()
    return cleaned if cleaned else s


def edition_text(title: str) -> str:
    t = strip_trailing_hanja_paren(title)
    t = EDITION_BRACKET_RE.sub(" ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t or title


def canonical_official_url(raw_url: str) -> str:
    """한국 웹소설 플랫폼의 공식 작품 상세 URL을 정규화한다."""
    u = str(raw_url or "").strip()
    if not u or WEBTOON_OR_VIEWER_BLOCK_RE.search(u):
        return ""
    try:
        p = urlsplit(u)
        if p.username or p.password or p.port or p.scheme not in ("http", "https"):
            return ""
        host = (p.hostname or "").lower()
        path = p.path or ""
        qs = parse_qs(p.query, keep_blank_values=True)
        if any(
            k.lower() in {"episode", "episodeid", "episode_no", "episodeno", "viewer", "viewno", "volumeid", "volume_no"}
            for k in qs
        ):
            return ""
        if host in ("m.novelpia.com", "www.novelpia.com", "novelpia.com"):
            m = re.fullmatch(r"/novel/([0-9]+)/?", path)
            if m:
                return f"https://novelpia.com/novel/{m.group(1)}"
            return ""
        if host == "book.novelpia.com":
            m = re.fullmatch(r"/novel/([0-9]+)/?", path)
            if m:
                return f"https://book.novelpia.com/novel/{m.group(1)}"
            return ""
        if host in ("m.munpia.com", "munpia.com", "www.munpia.com", "novel.munpia.com"):
            m = re.fullmatch(r"/(?:novel/detail/)?([0-9]+)/?", path)
            if m:
                return f"https://www.munpia.com/novel/detail/{m.group(1)}"
            return ""
        if host in ("m.series.naver.com", "series.naver.com"):
            if re.fullmatch(r"/novel/detail(?:\.series)?/?", path):
                pno = (qs.get("productNo") or [""])[0]
                if len(qs.get("productNo", [])) == 1 and pno.isascii() and pno.isdigit():
                    return f"https://series.naver.com/novel/detail.series?productNo={pno}"
            return ""
        if host in ("page.kakao.com", "m.page.kakao.com"):
            m = re.fullmatch(r"/content/([0-9]+)/?", path)
            if m:
                return f"https://page.kakao.com/content/{m.group(1)}"
            legacy = re.fullmatch(r"/home/([^/]+)/([0-9]+)/?", path)
            if legacy:
                slug, product = unquote(legacy[1]), legacy[2]
                if (slug not in (".", "..") and not re.search(r"[/\\?#%\x00-\x1f]", slug)
                        and not re.search(r"^(?:fan[-_ ]?art|ranking|viewer|episode|webtoon|comic|팬아트|랭킹|뷰어|회차|웹툰)$", slug, re.I)):
                    return f"https://page.kakao.com/content/{product}"
            if path in {"/home", "/home/"}:
                sid = (qs.get("seriesId") or [""])[0]
                if len(qs.get("seriesId", [])) == 1 and sid.isascii() and sid.isdigit():
                    return f"https://page.kakao.com/content/{sid}"
            return ""
        if host in ("ridibooks.com", "www.ridibooks.com", "m.ridibooks.com"):
            m = re.fullmatch(r"/books/([0-9]+)/?", path)
            if m:
                return f"https://ridibooks.com/books/{m.group(1)}"
            return ""
        if host in ("www.joara.com", "joara.com", "m.joara.com"):
            m = re.fullmatch(r"/book/([0-9]+)/?", path)
            if m:
                return f"https://www.joara.com/book/{m.group(1)}"
            return ""
        return ""
    except Exception:
        return ""


def official_urls_in_text(text: str) -> set[str]:
    return {url for raw in re.findall(r"https?://[^\s<>]+", text)
            if (url := canonical_official_url(raw.rstrip(".,!?)]")))}


def _hangul_initials(text: str) -> str:
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if 0xAC00 <= code <= 0xD7A3:
            out.append(CHOSEONG[(code - 0xAC00) // 588])
        elif ("ㄱ" <= ch <= "ㅎ") or ("a" <= ch.casefold() <= "z") or ("0" <= ch <= "9"):
            out.append(ch.casefold())
    return "".join(out)


def _is_ordered_subseq(sub: str, seq: str) -> Optional[List[int]]:
    if not sub or not seq or len(sub) > len(seq):
        return None
    pos: list[int] = []
    i = 0
    for idx, ch in enumerate(seq):
        if ch == sub[i]:
            pos.append(idx)
            i += 1
            if i == len(sub):
                return pos
    return None


def _strip_particles(ntok: str) -> List[str]:
    out = [ntok]
    if len(ntok) >= 3:
        s1 = PARTICLE_SUFFIX_RE.sub("", ntok)
        if len(s1) >= 2 and s1 != ntok:
            out.append(s1)
            s2 = PARTICLE_SUFFIX_RE.sub("", s1)
            if len(s2) >= 2 and s2 != s1:
                out.append(s2)
    return out


def observed_l1_alias_forms(row: dict) -> set[str]:
    """충돌 색인은 경쟁작이 될 수 있는 후보만 알려 준다. 실제로 관측한 이름은 L1 행에서 가져온다."""
    if (row.get("source_partition") in {"official_platform_snapshot", "hybrid_m3_live_t2_verified"}
            or str(row.get("match_type") or "").startswith("t2_")):
        return set()
    title = norm_compact(edition_text(row.get("title") or ""))
    forms = {title} if 1 <= len(title) <= 4 else set()
    for entry in row.get("aliases") or ():
        for alias in re.split(r"[,/]+", entry):
            words = [norm_compact(w) for w in alias.split()]
            forms.add("".join(words))
            forms.add("".join(_strip_particles(w)[-1] for w in words))
    return forms - {""} - GALLERY_ROLES


def headline_prefix_clue(title, fields, corroborating_names, product_urls):
    """홀로 놓인 두 단어짜리 머리 구절은 작품을 특정하지 못해도 작품군은 알려 줄 수 있다."""
    words = re.findall(r"[가-힣A-Za-z0-9]+", edition_text(title))
    if len(words) < 3:
        return ""
    prefix = PARTICLE_SUFFIX_RE.sub("", norm_compact("".join(words[:2])))
    if not 2 <= len(prefix) <= 4 or not surface_spans(fields.get("title") or "", {prefix}):
        return ""
    names = {work_title_key(title), *corroborating_names}
    names.update(w for word in words[2:] if len(w := norm_compact(word)) >= 2
                 and w not in GENERIC_2CHAR_WORDS | GENERIC_STOP_ABBREV)
    for ch in ("title", "body", "ocr", "comments"):
        text = fields.get(ch) or ""
        if surface_spans(text, names) or official_urls_in_text(text) & product_urls:
            return ""
    return prefix


def surface_spans(text: str, surfaces, *, particles_only: bool = False) -> list[tuple[int, int, str]]:
    """온전한 단어·구절과 문법 어미를 맞춘다. 같은 위치에서는 가장 긴 표기를 먼저 본다."""
    tokens = re.findall(r"[가-힣ㄱ-ㅎㅏ-ㅣa-z0-9]+", text.casefold())
    compact = "".join(tokens)
    starts, ends = set(), set()
    offset = 0
    for word in tokens:
        starts.add(offset)
        forms = [word] if particles_only else _strip_particles(word)
        # 제목이 한 음절 단어로 끝나고 그 뒤에 조사가 붙을 수 있다.
        if short_stem := PARTICLE_SUFFIX_RE.sub("", word):
            forms.append(short_stem)
        if not particles_only:
            stem = ALIAS_ENDING_RE.sub("", word)
            if len(stem) >= 3:
                forms.append(stem)
        if numbered := counter_stem(word, text):
            forms.append(numbered)
        ends.update(offset + len(form) for form in forms)
        offset += len(word)
    matches = []
    for key in surfaces:
        start = compact.find(key) if key else -1
        while start >= 0:
            end = start + len(key)
            if start in starts and end in ends:
                matches.append((start, end, key))
            start = compact.find(key, start + 1)
    return sorted(matches, key=lambda m: (m[0], -m[1]))


def _norm_with_index_map(raw: str) -> Tuple[str, List[int]]:
    chars: list[str] = []
    idx_map: list[int] = []
    for i, ch in enumerate(raw):
        low = ch.casefold()
        if ("가" <= low <= "힣") or ("ㄱ" <= low <= "ㅎ") or ("ㅏ" <= low <= "ㅣ") or ("a" <= low <= "z") or ("0" <= low <= "9"):
            chars.append(low)
            idx_map.append(i)
    return "".join(chars), idx_map


def verify_quote_span(fields: Dict[str, str], source: str, quote: str) -> Dict[str, Any]:
    """인용문을 원문 fields[source]와 대조하고 정확한 UTF-8 바이트 오프셋을 반환한다."""
    if source not in FIELDS:
        return {
            "grounded": False,
            "match_kind": "invalid_source" if source != "none" else "none_source",
            "source": source,
            "raw_quote": "",
            "byte_start": None,
            "byte_end": None,
        }
    raw = fields.get(source) or ""
    q = (quote or "").strip()
    if source == "comments":
        # 프롬프트의 댓글에는 화자 태그가 붙는다. 이 태그는 원문이 아니다.
        q = COMMENT_THREAD_TAG_RE.sub("", q).strip()
    if not q or not raw:
        return {
            "grounded": False,
            "match_kind": "empty",
            "source": source,
            "raw_quote": "",
            "byte_start": None,
            "byte_end": None,
        }

    idx = raw.find(q)
    if idx != -1:
        raw_slice = raw[idx : idx + len(q)]
        b_start = len(raw[:idx].encode("utf-8"))
        b_end = b_start + len(raw_slice.encode("utf-8"))
        return {
            "grounded": True,
            "match_kind": "exact",
            "source": source,
            "raw_quote": raw_slice,
            "byte_start": b_start,
            "byte_end": b_end,
        }

    norm_q, _ = _norm_with_index_map(q)
    if len(norm_q) < 2:
        return {
            "grounded": False,
            "match_kind": "too_short",
            "source": source,
            "raw_quote": "",
            "byte_start": None,
            "byte_end": None,
        }
    norm_raw, idx_map = _norm_with_index_map(raw)
    hits: list[tuple[int, int]] = []
    pos = 0
    while True:
        found = norm_raw.find(norm_q, pos)
        if found == -1:
            break
        raw_start = idx_map[found]
        raw_end = idx_map[found + len(norm_q) - 1] + 1
        hits.append((raw_start, raw_end))
        pos = found + 1
    if len(hits) == 1:
        raw_start, raw_end = hits[0]
        raw_slice = raw[raw_start:raw_end]
        b_start = len(raw[:raw_start].encode("utf-8"))
        b_end = b_start + len(raw_slice.encode("utf-8"))
        return {
            "grounded": True,
            "match_kind": "unique_normalized",
            "source": source,
            "raw_quote": raw_slice,
            "byte_start": b_start,
            "byte_end": b_end,
        }
    return {
        "grounded": False,
        "match_kind": "ambiguous" if len(hits) > 1 else "not_found",
        "source": source,
        "raw_quote": "",
        "byte_start": None,
        "byte_end": None,
    }


def extract_query_variants(post: Dict[str, str]) -> Tuple[Dict[str, str], Dict[str, set[str]], Dict[str, set[str]]]:
    fields = {f: str(post.get(f) or "") for f in ("title", "body", "ocr", "comments")}
    variants: dict[str, set[str]] = {}
    compact_fields: dict[str, str] = {}

    for fname, raw in fields.items():
        compact_fields[fname] = norm_compact(raw)
        vset: set[str] = set()
        raw_words = [w for w in WORD_SPLIT_RE.split(raw.lower()) if w]
        for w in raw_words:
            nw = norm_compact(w)
            if len(nw) >= 2:
                vset.add(nw)
            stripped = PARTICLE_SUFFIX_RE.sub("", nw)
            if len(stripped) >= 2 and stripped != nw:
                vset.add(stripped)
                stripped2 = PARTICLE_SUFFIX_RE.sub("", stripped)
                if len(stripped2) >= 2:
                    vset.add(stripped2)
            if numbered := counter_stem(nw, search=True):
                vset.add(numbered)
            if len(nw) >= 5 and all("가" <= c <= "힣" for c in nw):
                for k in (3, 4, 5):
                    if k < len(nw):
                        vset.add(nw[:k])
        for n in (2, 3, 4):
            for i in range(0, max(0, len(raw_words) - n + 1)):
                joined = "".join(norm_compact(raw_words[j]) for j in range(i, i + n))
                if 3 <= len(joined) <= 28:
                    vset.add(joined)
                    sj = PARTICLE_SUFFIX_RE.sub("", joined)
                    if 3 <= len(sj) <= 28:
                        vset.add(sj)
        variants[fname] = vset

    token_channels: dict[str, set[str]] = defaultdict(set)
    for fname, vset in variants.items():
        for tok in vset:
            token_channels[tok].add(fname)

    return compact_fields, variants, token_channels


def author_title_lines(fields):
    for channel in ("title", "body"):
        for line in (fields.get(channel) or "").splitlines():
            line = re.sub(r"https?://\S+", " ", line)
            # 비교 접미사는 한국어 제목에 바로 붙는다("B급이면").
            yield re.sub(r"(?<=[가-힣A-Za-z0-9])(?=급이면|유니버스면)", " ", line)


def author_named_titles(fields, local_names, official_names, selected_title="", selected_names=()):
    """두 색인에서 서로 독립된 제목·별칭 구간을 작품마다 한 번씩만 센다."""
    selected = work_title_key(selected_title)
    selected_forms = {norm_compact(t) for t in (selected_title, *selected_names) if t}
    works = {}
    for line in author_title_lines(fields):
        # 같은 구간이 두 색인에 모두 나오거나 서로 무관한 두 상품을 가리킬 수 있다.
        hits = sorted(set(surface_spans(line, local_names) + surface_spans(line, official_names)),
                      key=lambda hit: (-(hit[1] - hit[0]), hit[0]))
        covered = []
        for start, end, surface in hits:
            if any(start < right and end > left for left, right in covered):
                continue
            covered.append((start, end))
            owners = {work_title_key(t): t for names in (local_names, official_names)
                      for t in names.get(surface, ())}
            if len(owners) == 1 and (selected in owners or not any(surface in f for f in selected_forms)):
                works.update(owners)
    return sorted(works.values())


class HybridCatalog:
    """여러 스레드가 함께 쓰는 소설 카탈로그. SQLite FTS5와 별칭·인물·posting 역색인을 쓴다."""

    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self._fts_lock = threading.Lock()
        self.db = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.items: dict[int, dict] = {}
        self.by_title: dict[str, list[dict]] = defaultdict(list)
        self.alias_exact: dict[str, set[int]] = defaultdict(set)
        self.person_exact: dict[str, list[tuple[int, str]]] = defaultdict(list)
        self.postings: dict[tuple[str, str], set[int]] = defaultdict(set)
        self.title_compact: dict[int, str] = {}
        self.alias_compact: dict[int, list[str]] = defaultdict(list)
        self._named_works: dict[str, set[str]] = defaultdict(set)
        self._title_tails: dict[str, set[str]] = defaultdict(set)
        self._has_meta = bool(self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone())

        for no, ctitle, data_json in self.db.execute("SELECT id, normalized_title, data FROM work"):
            item = json.loads(data_json)
            if item.get("excluded_unverified_no_url") or not (item.get("binding_verified") or (item.get("url") or "").strip()):
                continue
            # Sanitizer v8 필드는 선택 사항이다. v7 카탈로그에는 아예 없다.
            seen = (item.get("existence_provenance") or {}).get("post_count")
            if isinstance(seen, int) and not isinstance(seen, bool):
                item["l1_post_count"] = seen
            self.items[no] = item
            self.title_compact[no] = ctitle
            self.by_title[ctitle].append(item)
            if len(ctitle) >= 5 and re.fullmatch(r"[가-힣]{3}", ctitle[-3:]):
                self._title_tails[ctitle[-3:]].add(ctitle)
            title = edition_text(item["title"])
            if item.get("binding_verified") and canonical_official_url(item.get("url")):
                for surface in [title, *(part for a in item.get("aliases") or () for part in re.split(r"[,/]+", a))]:
                    key = norm_compact(surface)
                    if len(key) >= 2 and key not in GENERIC_2CHAR_WORDS | GENERIC_STOP_ABBREV:
                        self._named_works[key].add(title)
            for al in item.get("aliases") or ():
                for sub_al in re.split(r"[,/]+", str(al)):
                    cal = norm_compact(sub_al)
                    if len(cal) >= 2 and cal not in GALLERY_ROLES:
                        self.alias_exact[cal].add(no)
                        self.alias_compact[no].append(cal)

        for no, kind, name in self.db.execute("SELECT work_no, kind, name FROM person"):
            cname = norm_compact(name)
            if no in self.items and len(cname) >= 2 and cname not in GENERIC_ENTITY_NAMES:
                self.person_exact[cname].append((no, kind))

        for kind, key, no in self.db.execute("SELECT kind, key, work_no FROM posting"):
            if no in self.items:
                self.postings[(kind, key)].add(no)

        # 검증되지 않은 행이 남긴 별칭 가운데 공식 판매처가 해당 제목군을 판매하는 것.
        self._reserved_alias_families: dict[str, set[str]] = {}
        self._reserved_alias_urls: dict[str, set[str]] = {}
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reserved_alias'").fetchone():
            for alias, family, url in self.db.execute(
                    "SELECT alias_norm, target_family, target_url FROM reserved_alias LIMIT ?", (RESERVED_ALIAS_LIMIT,)):
                if alias and family:
                    self._reserved_alias_families.setdefault(str(alias), set()).add(str(family))
                    if canonical := canonical_official_url(url):
                        self._reserved_alias_urls.setdefault(str(alias), set()).add(canonical)

    def reserved_alias_families(self, alias_norm: str) -> frozenset[str]:
        """검색 가능한 행에는 없지만 공식적으로 그 별칭을 가진 제목군. v7에서는 비어 있다."""
        return frozenset(self._reserved_alias_families.get(norm_compact(alias_norm), ()))

    def reserved_alias_urls(self, alias_norm: str) -> frozenset[str]:
        """그 제목군의 공식 상품 페이지. 같은 작품의 다른 판본을 경쟁작으로 보지 않으려고 쓴다."""
        return frozenset(self._reserved_alias_urls.get(norm_compact(alias_norm), ()))

    def close(self) -> None:
        with self._fts_lock:
            self.db.close()

    def lookup_character(self, name: str) -> List[Dict[str, Any]]:
        entries = self.person_exact.get(norm_compact(name), ())
        return [self.items[no] for no, kind in entries if kind == "characters"]

    def has_registered_author(self, name: str) -> bool:
        return any(kind == "authors" and self.items[no].get("binding_verified")
                   for no, kind in self.person_exact.get(norm_compact(name), ()))

    def shared_alias_products(self, surface: str) -> list[str]:
        if not self._has_meta:
            return []
        with self._fts_lock:
            entry = self.db.execute("SELECT value FROM meta WHERE key=?",
                                    ("official_shared_aliases/" + norm_compact(surface),)).fetchone()
        if not entry:
            return []
        labels = json.loads(entry[0])
        return [v for v in labels if isinstance(v, str)] if isinstance(labels, list) else []

    def author_work_mentions(self, fields: Dict[str, str], official_names=None, selected_title="", selected_names=()) -> list[str]:
        """순위를 매기거나 후보를 자르기 전에 L1 색인 전체에서 독립된 등록 이름을 찾는다."""
        return author_named_titles(fields, self._named_works, official_names or {}, selected_title, selected_names)

    def search(self, post: Dict[str, str], limit: int = 15) -> List[Dict[str, Any]]:
        if limit <= 0:
            return []
        fields = {f: str(post.get(f) or "") for f in ("title", "body", "ocr", "comments")}
        compact_fields, variants, token_channels = extract_query_variants(fields)
        all_tokens = set(token_channels.keys())
        compact_tbo = "\n".join(compact_fields[c] for c in ("title", "body", "ocr"))

        scores: dict[int, float] = defaultdict(float)
        match_info: dict[int, tuple[str, str]] = {}

        def record_hit(no: int, pts: float, mtype: str, surface: str) -> None:
            scores[no] += pts
            if no not in match_info:
                match_info[no] = (mtype, surface)

        # 1. 제목 완전 일치
        ch_weights = {"title": 135.0, "ocr": 120.0, "body": 105.0, "comments": 75.0}
        for no, ctitle in self.title_compact.items():
            if len(ctitle) < 2:
                continue
            item_bv = bool(self.items[no].get("binding_verified"))
            unverified_penalty = 0.45 if (not item_bv and len(ctitle) <= 3) else 1.0
            for ch in ("title", "ocr", "body", "comments"):
                if len(ctitle) >= 3 and ctitle in compact_fields[ch]:
                    record_hit(no, (ch_weights[ch] + min(len(ctitle), 20)) * unverified_penalty, "exact_title", self.items[no]["title"])
                    break
                elif len(ctitle) == 2 and ctitle in variants[ch]:
                    record_hit(no, ch_weights[ch] * 0.65 * unverified_penalty, "exact_2char_title", self.items[no]["title"])
                    break

        # 2. 별칭 완전 일치
        alias_channels = {tok: set(chs) for tok, chs in token_channels.items() if tok in self.alias_exact}
        for channel, text in fields.items():
            for word in WORD_SPLIT_RE.split(text.lower()):
                stem = ALIAS_ENDING_RE.sub("", word)
                if stem != word and len(stem) >= 3 and stem in self.alias_exact:
                    alias_channels.setdefault(stem, set()).add(channel)
        for tok, chs in alias_channels.items():
            best_ch = min(chs, key=lambda c: ("title", "ocr", "body", "comments").index(c))
            pts = 115.0 if best_ch in ("title", "ocr") else (95.0 if best_ch == "body" else 70.0)
            if len(tok) == 2:
                pts *= 0.72
            for no in self.alias_exact[tok]:
                record_hit(no, pts, "exact_alias", tok)

        # 3. 등장인물·작가 이름
        compact_title_ch = compact_fields["title"]
        entity_hits_per_work: dict[int, list[tuple[str, str, bool]]] = defaultdict(list)
        for cname, entries in self.person_exact.items():
            in_title_ch = cname in compact_title_ch and (
                len(cname) >= 3
                or cname in variants["title"]
                or bool(re.search(rf"{re.escape(cname)}(?:님|씨|군|양|이|는|은|가|을|를)", fields["title"]))
            )
            if (len(cname) >= 3 and cname in compact_tbo) or (
                len(cname) == 2 and (in_title_ch or cname in (variants["body"] | variants["ocr"]))
            ):
                for no, kind in entries:
                    entity_hits_per_work[no].append((kind, cname, bool(in_title_ch)))

        for no, ents in entity_hits_per_work.items():
            distinct_names = {n for _, n, _ in ents}
            has_author = any(k == "authors" for k, _, _ in ents)
            any_in_title = any(it for _, _, it in ents)
            if len(distinct_names) >= 2 or has_author:
                pts = 85.0 + 18.0 * min(len(distinct_names), 4) + (25.0 if has_author else 0.0)
                record_hit(no, pts, "author_or_multi_entity", ",".join(sorted(distinct_names)[:3]))
            elif len(distinct_names) == 1:
                cname = next(iter(distinct_names))
                pts = 72.0 if any_in_title else (54.0 if len(cname) >= 3 else 36.0)
                record_hit(no, pts, "single_entity_hint", cname)

        # 4. posting 교집합으로 찾는 순서 보존 부분열·초성·별칭 축약
        cand_posting_tokens: dict[int, set[tuple[str, str]]] = defaultdict(set)
        for tok in all_tokens:
            if not (2 <= len(tok) <= 10) or tok in GENERIC_STOP_ABBREV:
                continue
            if all(c in CHO_SET for c in tok) and len(tok) >= 3:
                cats = [("initial", "title"), ("alias_initial", "alias")]
            elif re.fullmatch(r"[가-힣]+", tok):
                cats = [("syllable", "title"), ("alias_syllable", "alias")]
            else:
                continue

            for pkind, target_kind in cats:
                if len(tok) == 2 and target_kind == "title":
                    if not (token_channels[tok] & {"title", "body", "ocr"}):
                        continue
                sets = [self.postings.get((pkind, ch), set()) for ch in set(tok)]
                if not sets or any(not s for s in sets):
                    continue
                inter = set.intersection(*sets)
                if len(inter) > 60:
                    continue
                for no in inter:
                    cand_posting_tokens[no].add((target_kind, tok))

        for no, ptoks in cand_posting_tokens.items():
            ctitle = self.title_compact[no]
            title_words = [norm_compact(w) for w in WORD_SPLIT_RE.split(self.items[no]["title"]) if norm_compact(w)]
            title_word_starts = set()
            acc = 0
            for w in title_words:
                title_word_starts.add(acc)
                acc += len(w)

            best_sub_pts = 0.0
            best_sub_surf = ""
            best_sub_kind = "abbrev"
            for tkind, tok in ptoks:
                if tkind == "title":
                    pos = _is_ordered_subseq(tok, ctitle)
                    if pos is not None:
                        starts_hit = sum(1 for p in pos if p in title_word_starts)
                        in_title_or_ocr = bool(token_channels[tok] & {"title", "ocr"})
                        if tok in ctitle and (len(tok) >= 4 or pos[0] == 0):
                            p_score = 62.0 + len(tok) * 6.0 + (18.0 if in_title_or_ocr else 6.0)
                        elif starts_hit >= 2 and pos[0] == 0:
                            p_score = 52.0 + len(tok) * 5.0 + starts_hit * 6.0 + (16.0 if in_title_or_ocr else 4.0)
                        elif starts_hit >= 2 or (pos[0] == 0 and len(tok) >= 3):
                            p_score = 34.0 + len(tok) * 4.0 + (10.0 if in_title_or_ocr else 0.0)
                        else:
                            p_score = 0.0
                        if len(tok) == 2 and starts_hit < 2:
                            p_score *= 0.35
                        sub_kind = "title_abbrev"
                        if (p_score == 0.0 and rare_title_suffix(tok, ctitle)
                                and len(self._title_tails.get(tok, ())) <= 3
                                and token_channels[tok] & {"title", "body", "ocr"}):
                            # 드문 3음절 꼬리는 작품을 후보로만 올린다. 근거 확인 단계에서 다시 보고 약한 근거로 표시한다.
                            p_score = 40.0 + (10.0 if in_title_or_ocr else 0.0)
                            sub_kind = "title_suffix_abbrev"
                        if p_score > best_sub_pts:
                            best_sub_pts = p_score
                            best_sub_surf = tok
                            best_sub_kind = sub_kind
                elif tkind == "alias":
                    for cal in self.alias_compact[no]:
                        in_t = bool(token_channels[tok] & {"title", "ocr"})
                        if len(tok) >= 4 and (tok in cal or cal in tok):
                            p_score = 72.0 + len(tok) * 5.0 + (18.0 if in_t else 0.0)
                            if p_score > best_sub_pts:
                                best_sub_pts = p_score
                                best_sub_surf = tok
                                best_sub_kind = "alias_substr"
                        elif len(tok) >= 3 and in_t and tok in cal and cal.startswith(tok[0]):
                            p_score = 78.0 + len(tok) * 5.0
                            if p_score > best_sub_pts:
                                best_sub_pts = p_score
                                best_sub_surf = tok
                                best_sub_kind = "alias_substr"
                        else:
                            pos = _is_ordered_subseq(tok, cal)
                            if pos is not None and cal.startswith(tok[0]) and len(tok) >= 3:
                                p_score = 48.0 + len(tok) * 4.0 + (12.0 if in_t else 0.0)
                                if p_score > best_sub_pts:
                                    best_sub_pts = p_score
                                    best_sub_surf = tok
                                    best_sub_kind = "alias_abbrev"
            if best_sub_pts > 0:
                record_hit(no, best_sub_pts, best_sub_kind, best_sub_surf)

        # 5. FTS5 BM25 보조 검색(스레드 안전)
        fts_words = sorted(
            (w for w in all_tokens if 2 <= len(w) <= 14 and w not in GENERIC_STOP_ABBREV),
            key=lambda w: (-len(w), w),
        )[:160]
        if fts_words:
            expr = " OR ".join('"' + w.replace('"', "") + '"' for w in fts_words if w.replace('"', ""))
            if expr:
                try:
                    with self._fts_lock:
                        rows_fts = self.db.execute(
                            "SELECT rowid FROM terms WHERE terms MATCH ? ORDER BY bm25(terms,6,4,2),rowid",
                            (expr,),
                        )
                        for rank_idx, no in enumerate(no for no, in rows_fts if no in self.items):
                            record_hit(no, max(8.0, 32.0 - rank_idx * 0.9), "fts_bm25", "fts")
                            if rank_idx == 29:
                                break
                except sqlite3.OperationalError:
                    pass

        out: list[dict] = []
        for no, total_score in scores.items():
            if total_score < 20.0:
                continue
            item = self.items[no]
            mtype, msurf = match_info[no]
            adj_score = round(
                total_score + (6.0 if item.get("binding_verified") else 0.0) + min(len(item.get("aliases") or ()), 3),
                4,
            )
            out.append({
                **item,
                "score": adj_score,
                "match_type": mtype,
                "matched_surface": msurf,
            })

        best: dict[tuple[str, str], dict] = {}
        for row in sorted(
            out,
            key=lambda x: (-float(x.get("score") or 0), not bool(x.get("binding_verified")), str(x.get("source_id") or "")),
        ):
            key = (norm_compact(row["title"]), str(row.get("url") or ""))
            if key not in best:
                best[key] = row
        located = {k for k, u in best if u}
        result = [row for (k, u), row in best.items() if u or k not in located]
        result.sort(
            key=lambda x: (-float(x.get("score") or 0), not bool(x.get("binding_verified")), x["title"], str(x.get("url") or ""))
        )
        return result[:limit]


@dataclass
class CanonicalWorkGroup:
    cid: str
    group_key: str
    title: str
    raw_titles: Tuple[str, ...]
    work_ids: Tuple[str, ...]
    edition_ids: Tuple[str, ...]
    verified_urls: Tuple[str, ...]
    unverified_urls: Tuple[str, ...]
    work_existence: str
    title_witnesses: Tuple[str, ...]
    binding_conflicts: int
    top_score: float
    aliases: Tuple[str, ...]
    authors: Tuple[str, ...]
    characters: Tuple[str, ...]
    rows: Tuple[Dict[str, Any], ...]
    ambiguous_shared_aliases: dict[str, list[str]] = field(default_factory=dict)
    short_generic_title: bool = False


def _platform_rank(url: str) -> int:
    host = (urlsplit(url).hostname or "").lower()
    return PLATFORM_TRUST_ORDER.get(host, 99)


def candidate_product_urls(group: CanonicalWorkGroup) -> set[str]:
    urls = set(group.verified_urls)
    for row in group.rows:
        if row.get("source_partition") == "official_platform_snapshot":
            url = canonical_official_url(row.get("url"))
            if url:
                urls.add(url)
    return urls


def _best_verified_url(group: CanonicalWorkGroup) -> str:
    return next(iter(group.verified_urls), "")


def work_title_key(title: str) -> str:
    """판매처별 형식은 한 작품 자리를 공유한다. 원작 태그와 외전은 따로 구분한다."""
    marked = re.findall(r"[\[(（](외전|특전|단편|팬픽|패러디)[\])）]", title, re.I)
    tag = LEADING_BRACKET_RE.match(title)
    if tag and not EDITION_TAG_RE.fullmatch(tag[1]):
        return "[" + norm_compact(tag[1]) + "]" + work_title_key(tag[2])
    return norm_compact(edition_text(title)) + "".join(":" + norm_compact(m) for m in marked)


def _content_title_stems(words: Sequence[str]) -> set[str]:
    stems = {_strip_particles(word)[-1] for word in words}
    return {stem for stem in stems if len(stem) >= 2 and stem not in GENERIC_2CHAR_WORDS}


# 제목 단어가 겹치더라도 장르나 흔한 역할을 넘어 작품을 특정해야 한다.
_TROPE_STEMS = _content_title_stems(
    "히로인 비처녀 처녀 주인공 유니콘 아카데미 용사 마왕 성녀 악역 영애 헌터 회귀 빙의 무림 천마 하렘 순애 집착 후회 피폐 착각".split()
)
_GENERIC_JOIN_STEMS = (
    GENERIC_2CHAR_WORDS
    | GENERIC_STOP_ABBREV
    | GENERIC_ENTITY_NAMES
    | _TROPE_STEMS
    | {"교수", "학생", "조교", "황태자", "공녀", "대공", "백작", "후작", "남작", "용병", "길드", "던전", "상태창", "시스템"}
)
_EPISODE_TAG = re.compile(r"^\s*(?:\[[^\]]+\]\s*)?([가-힣a-zA-Z0-9]{2,10}?)\s*\d+\s*화\s*[)\]]")
_HEADER_LABELS = set(
    "ts gl bl 스포 스포일러 강스포 스포주의 후기 리뷰 질문 잡담 감상 정보 공지 연재 무협 판타지 현판 로판 "
    "노피아 노벨피아 문피아 카카페 카카오페이지 시리즈 네이버시리즈 리디 리디북스 조아라".split()
)


# 여러 제목의 끝에 쓰이는 장르·직업·배경 명사. 이런 꼬리는 특정 작품의 축약으로 보지 않는다.
SUFFIX_ALIAS_BLOCKLIST = frozenset(
    "마법사 회귀자 아카데미 헌터 마왕 성녀 용사 황녀 대공 재벌 천재 기사단 연대기 생존기 이야기 일대기 "
    "귀환자 빙의자 환생자 전생자 플레이어 랭커 주인공 히로인 엑스트라 조연 악역 악녀 영애 공녀 황제 황태자 "
    "황후 공작 백작 후작 남작 기사 검사 검성 검신 마검사 마도사 마법 성기사 암살자 네크로맨서 소드마스터 "
    "드래곤 마스터 선생님 선생 교수 의사 배우 아이돌 작가 매니저 사장 회장 막내 아들 딸 남편 아내 누나 "
    "오빠 여동생 망나니 폭군 흑막 판타지 무협 무협지 로맨스 게임 소설 웹소설 세계 이세계 세계관 던전 "
    "탑 학원 학교 왕국 제국 가문 세가 문파 길드 용병 용병단 모험가 모험기 여행기 성장기 육아기 공략기 "
    "관찰기 탈출기 정복기 전생기 회귀기 분투기 체험기 사용법 공략법 방법 일지 일기 기록 전기 전설 신화 "
    "시대 인생 생활 일상 나날 라이프 사정 비밀 사랑 연애 결혼 이혼 복수 계약".split()
)
_SUFFIX_GENERIC_ENDINGS = (
    "물", "소설", "판타지", "로맨스", "장르", "웹툰", "만화", "애니", "작품", "되었다", "됐다", "한다", "했다",
    "입니다", "합니다", "습니다", "는법", "하기", "남기", "이다", "였다", "없다", "있다", "싶다", "된다",
)


_LEADING_BRACKET_RE = re.compile(r"^\s*(?:[\[(【<〈《][^\])】>〉》]{1,40}[\])】>〉》]\s*)+")


def rare_title_suffix(token: str, base: str) -> bool:
    """구조만 검사한다. 더 긴 제목의 3음절 이상 꼬리이면서 장르·직업·배경 명사가 아니어야 한다.
    드문 표기인지는 호출자가 따로 확인한다."""
    if (not re.fullmatch(r"[가-힣]{3,8}", token or "") or len(base) - len(token) < 2 or not base.endswith(token)
            or token.endswith(_SUFFIX_GENERIC_ENDINGS) or token.endswith(_BRIDGE_FUNCTION_ENDINGS)
            or token in GENERIC_STOP_ABBREV | GENERIC_ENTITY_NAMES | COMMUNITY_TERMS | _TROPE_STEMS | _HEADER_LABELS):
        return False
    rest = token
    while rest:
        for word in sorted(SUFFIX_ALIAS_BLOCKLIST, key=len, reverse=True):
            if rest.endswith(word):
                rest = rest[:-len(word)]
                break
        else:
            break
    # 범용 명사를 뺀 나머지도 그 자체로 이름이어야 한다.
    return len(rest) >= 2 and rest not in GENERIC_2CHAR_WORDS and (rest == token or len(rest) >= 3)


def _episode_tag_mismatch(headline, group):
    match = _EPISODE_TAG.match(headline)
    if not match:
        return False
    tag = norm_compact(match[1])
    if tag.isdecimal() or tag in _HEADER_LABELS | GENERIC_2CHAR_WORDS | GENERIC_STOP_ABBREV:
        return False
    words = WORD_SPLIT_RE.split(edition_text(group.title).casefold())
    names = {norm_compact(name) for name in (group.title, edition_text(group.title), *group.characters, *group.authors)}
    names.update(norm_compact(a) for entry in group.aliases for a in re.split(r"[,/]", entry))
    if tag in names or tag in words:
        return False
    # title_wordstart_abbrev와 같은 어두 검사를 적용하되 글의 단어는 빌려 쓰지 않는다.
    words = [w for w in words if w]
    starts = {sum(map(len, words[:i])) for i in range(len(words))}
    expanded = tag.translate(str.maketrans({"겜": "게임", "샘": "선생", "템": "아이템"}))
    for form in {tag, expanded}:
        pos = _is_ordered_subseq(form, "".join(words))
        if pos and pos[0] == 0 and len(starts.intersection(pos)) >= 2:
            return False
    return True


def _prefer_grounded_matches(groups: list[CanonicalWorkGroup], fields: dict, priority: dict) -> None:
    """검색 토큰 하나뿐인 후보보다 글쓴이 문장이 독립적으로 뒷받침하는 경쟁 제목을 우선한다."""
    author_text = (fields.get("title") or "") + " " + (fields.get("body") or "")
    words = [w for w in WORD_SPLIT_RE.split(author_text.lower()) if w]
    grounded_positions = {}
    partial_positions = {}
    for index, group in enumerate(groups):
        title = EDITION_BRACKET_RE.sub(" ", strip_trailing_hanja_paren(group.title))
        stems = _content_title_stems([norm_compact(w) for w in WORD_SPLIT_RE.split(title) if w])
        matches = [{i for i, word in enumerate(words) if stem in word} for stem in stems]
        matches = [positions for positions in matches if positions]
        if not matches:
            continue
        positions = set.union(*matches)
        if len(matches) == 1:
            partial_positions[index] = positions
        elif len({words[i] for i in positions}) >= 2:
            if not _fanfic_bracket_mismatch(group, fields) and candidate_surface_or_entity_grounded(group, fields)[0]:
                grounded_positions[index] = positions

    # 조사가 다르면 같은 원문 단어에서도 어간이 다르게 나올 수 있다.
    # 근거가 있는 경쟁작 하나가 부분 일치 후보의 근거를 모두 포함해야 한다.
    order = [(i, 1, i) for i in range(len(groups))]
    for i, partial in partial_positions.items():
        competitors = [j for j, supported in grounded_positions.items() if j > i
                       and priority[groups[i].group_key] == priority[groups[j].group_key]
                       and partial <= supported]
        if competitors and not candidate_surface_or_entity_grounded(groups[i], fields)[0]:
            for j in competitors:
                order[j] = min(order[j], (i, 0, j))
    groups[:] = [groups[index] for _, _, index in sorted(order)]


def group_canonical_works(
    raw_candidates: List[Dict[str, Any]],
    post_id: str,
    *,
    post_fields: Optional[Dict[str, str]] = None,
) -> Tuple[List[CanonicalWorkGroup], int]:
    """판매처와 형식을 작품 제목으로 묶는다. 상품 결속은 새로 만들지 않는다."""
    from .metadata_gate import clean_platform_title, headline_platform_preference, official_product_platform

    fields = post_fields or {}
    outlet = headline_platform_preference(fields)
    answer_url = direct_comment_answer_url(fields)
    authored_urls = official_urls_in_text((fields.get("title") or "") + "\n" + (fields.get("body") or ""))
    cited_urls = official_urls_in_text("\n".join(fields.get(ch, "") for ch in FIELDS))
    by_title: dict[str, list[dict]] = defaultdict(list)
    displays: dict[str, str] = {}
    for row in raw_candidates:
        title = str(row.get("title") or "").strip()
        url = canonical_official_url(row.get("url"))
        display = clean_platform_title(title, url) if url else title
        if url or row.get("product_id"):
            while (clean := STORE_DECORATION_RE.sub("", display).strip()) != display:
                display = clean
        if display and (base := work_title_key(display)):
            displays[title] = display
            by_title[base].append(row)

    total_conflicts = 0
    groups_unsorted: list[CanonicalWorkGroup] = []
    buckets: dict[str, list[dict]] = defaultdict(list)
    for base, entries in by_title.items():
        # 판매처마다 저자 표기가 다르다는 사실만으로는 부족하다. 유통사나 레이블 이름일 수 있다.
        # 같은 플랫폼에 서로 독립된 별개 상품이 있어야 동명 작품의 근거가 된다.
        by_host: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        for row in entries:
            url = canonical_official_url(row.get("url"))
            if url and (row.get("binding_verified") or row.get("source_partition") == "official_platform_snapshot"):
                names = {norm_compact(a) for a in row.get("authors") or ()} - {"", "null", "none"}
                by_host[urlsplit(url).hostname][url].update(names)
        distinct = any(a and b and a.isdisjoint(b) for products in by_host.values()
                       for i, a in enumerate(products.values()) for b in list(products.values())[i + 1:])
        for row in entries:
            names = sorted({norm_compact(a) for a in row.get("authors") or ()} - {"", "null", "none"})
            discriminator = (names or canonical_official_url(row.get("url")) or "unattributed") if distinct else ""
            buckets[digest_json([base, discriminator])].append(row)

    for gkey, rows in buckets.items():
        snapshot_titles: dict[str, set[str]] = defaultdict(set)
        for r in rows:
            url = canonical_official_url(r.get("url"))
            if r.get("source_partition") == "official_platform_snapshot":
                snapshot_titles[url].add(work_title_key(displays[str(r["title"]).strip()]))
        base = work_title_key(displays[str(rows[0]["title"]).strip()])

        for r in rows:
            if r.get("official_product_titles"):
                snapshot_titles[canonical_official_url(r.get("url"))] = {work_title_key(t) for t in r["official_product_titles"]}
        contradicted = {u for u, keys in snapshot_titles.items() if keys and base not in keys}
        has_alternative = any(canonical_official_url(r.get("url")) not in contradicted
                              for r in rows if canonical_official_url(r.get("url")))

        def product_rank(r: dict) -> tuple:
            url = canonical_official_url(r.get("url"))
            return (bool(authored_urls) and url not in authored_urls,
                    exact_at_outlet and official_product_platform(url) != outlet,
                    bool(cited_urls) and url not in cited_urls, url in contradicted, not bool(url),
                    base not in snapshot_titles.get(url, ()),
                    not r.get("binding_verified"), bool(EDITION_BRACKET_RE.search(displays[str(r["title"]).strip()])),
                    _platform_rank(url), -float(r.get("score") or 0), url)
        exact_at_outlet = any(r.get("headline_match") == "exact" and official_product_platform(r.get("url") or "") == outlet
                              for r in rows) if outlet else False
        rows_sorted = sorted(rows, key=product_rank)
        first = rows_sorted[0]
        best_title = strip_trailing_hanja_paren(displays[str(first["title"]).strip()])
        verified_urls_set: set[str] = set()
        unverified_urls_set: set[str] = set()
        witnesses: set[str] = set()
        aliases: set[str] = set()
        authors: set[str] = set()
        characters: set[str] = set()
        shared_aliases: dict[str, set[str]] = defaultdict(set)
        wids: set[str] = set()
        eids: set[str] = set()
        g_conflicts = 0

        for r in rows_sorted:
            shared = r.get("ambiguous_shared_aliases")
            if isinstance(shared, dict):
                eligible = observed_l1_alias_forms(r)
                for alias, titles in shared.items():
                    if isinstance(alias, str) and norm_compact(alias) in eligible and isinstance(titles, list):
                        shared_aliases[norm_compact(alias)].update(
                            t.strip() for t in titles if isinstance(t, str) and t.strip() and work_title_key(t) != base
                        )
            if r.get("work_id"):
                wids.add(str(r["work_id"]))
            if r.get("edition_id"):
                eids.add(str(r["edition_id"]))
            if r.get("source_hash"):
                witnesses.add(str(r["source_hash"]))
            curl = canonical_official_url(str(r.get("url") or ""))
            if curl and not (curl in contradicted and has_alternative):
                if r.get("binding_verified"):
                    verified_urls_set.add(curl)
                else:
                    unverified_urls_set.add(curl)
            for a in r.get("aliases") or ():
                aliases.update(part.strip() for part in re.split(r"[,/]+", str(a)) if part.strip()
                               and norm_compact(part) not in GALLERY_ROLES)
            for a in r.get("authors") or ():
                if str(a).strip():
                    authors.add(str(a).strip())
            for c in r.get("characters") or ():
                if str(c).strip() and norm_compact(c) not in GALLERY_ROLES:
                    characters.add(str(c).strip())

        rep_url = canonical_official_url(first.get("url"))
        rep_authors = {str(a).strip() for r in rows_sorted if rep_url and canonical_official_url(r.get("url")) == rep_url
                       for a in r.get("authors") or () if norm_compact(a) not in {"", "null", "none"}}
        if rep_authors:
            authors = rep_authors
        top_score = max(float(r.get("score") or 0.0) for r in rows_sorted)
        existence = "verified" if verified_urls_set else "unverified"
        groups_unsorted.append(
            CanonicalWorkGroup(
                cid="",
                group_key=gkey,
                title=best_title,
                raw_titles=tuple(dict.fromkeys(str(r["title"]) for r in rows_sorted)),
                work_ids=tuple(sorted(wids)),
                edition_ids=tuple(sorted(eids)),
                verified_urls=tuple(dict.fromkeys(u for r in rows_sorted if (u := canonical_official_url(r.get("url"))) in verified_urls_set)),
                unverified_urls=tuple(dict.fromkeys(u for r in rows_sorted if (u := canonical_official_url(r.get("url"))) in unverified_urls_set - verified_urls_set)),
                work_existence=existence,
                title_witnesses=tuple(sorted(witnesses)),
                binding_conflicts=g_conflicts,
                top_score=top_score,
                aliases=tuple(sorted(aliases)),
                authors=tuple(sorted(authors)),
                characters=tuple(sorted(characters)),
                rows=tuple(rows_sorted),
                ambiguous_shared_aliases={a: sorted(ts) for a, ts in shared_aliases.items() if ts},
                short_generic_title=any(r.get("short_generic_title") is True for r in rows_sorted),
            )
        )

    priority = {}
    prefix_groups = {
        g.group_key for g in groups_unsorted
        if any(verified_headline_prefix(r, fields) or _crossword_snapshot_prefix(r, fields) for r in g.rows)
    }

    def rank(group: CanonicalWorkGroup) -> tuple:
        # 괄호 표기가 맞지 않는 파생작은 공개할 수 없다. 후보로는 남기되
        # 판정기의 다섯 자리에는 자격 있는 제목을 먼저 넣는다.
        prefix = LEADING_BRACKET_RE.match(group.title)
        tag_only = bool(post_fields and prefix and _fanfic_bracket_mismatch(group, post_fields))
        decoded_phrase = any(r.get("decoded_post_phrase") for r in group.rows)
        cited = bool(cited_urls.intersection(group.verified_urls + group.unverified_urls))
        span = max((len(norm_compact(r["headline_surface"])) for r in group.rows
                    if verbatim_official_headline(r, fields)), default=0)
        authored_url = bool(authored_urls.intersection(group.verified_urls + group.unverified_urls))
        answers_question = answer_url and answer_url in candidate_product_urls(group)
        prefix_hit = group.group_key in prefix_groups
        l1_head = prefix_groups and any(
            surface_spans(fields.get("title") or "", observed_l1_alias_forms(r) | {work_title_key(r["title"])})
            for r in group.rows if r.get("binding_verified") and r.get("source_partition") not in {
                "official_platform_snapshot", "hybrid_m3_live_t2_verified"})
        direct_rank = (not authored_url, not (span and not tag_only), -span if not tag_only else 0,
                       not answers_question, not cited, tag_only, not (prefix_hit or l1_head))
        priority[group.group_key] = direct_rank
        decode_rank = min((r["t2_decode_rank"] for r in group.rows if "t2_decode_rank" in r), default=99)
        return (direct_rank, not decoded_phrase, decode_rank, -group.top_score, not bool(group.verified_urls),
                group.title, group.group_key)

    title_body = norm_compact((fields.get("title") or "") + " " + (fields.get("body") or ""))
    groups_unsorted.sort(key=rank)
    if fields and len(groups_unsorted) > 1:
        _prefer_grounded_matches(groups_unsorted, fields, priority)
    if fields.get("title") and len(groups_unsorted) > MAX_T1_CANDIDATES:
        title_only = {"title": fields["title"]}
        # 본문에서 나온 스냅샷 전용 FTS 결과가 마지막 자리를 차지할 상황이면
        # 유일한 두 단어 머리 구절 후보를 남겨 구분에 쓴다.
        last = MAX_T1_CANDIDATES - 1
        if all(r.get("match_type") == "official_snapshot_fts" for r in groups_unsorted[last].rows):
            for pos, group in enumerate(groups_unsorted[last+1:], last+1):
                if any(r.get("headline_match") == "prefix" and len(r.get("headline_surface", "").split()) >= 2
                       and len(norm_compact(r["headline_surface"])) >= 5
                       and surface_spans(fields["title"], {norm_compact(r["headline_surface"])}) for r in group.rows):
                    groups_unsorted.insert(last, groups_unsorted.pop(pos))
                    break
        for pos, group in enumerate(groups_unsorted):
            local = tuple(r for r in group.rows if r.get("source_partition") != "official_platform_snapshot"
                          and not str(r.get("match_type") or "").startswith("t2_"))
            if not local or _fanfic_bracket_mismatch(group, title_only):
                continue
            local_aliases = tuple(a for r in local for a in r.get("aliases") or ())
            candidate = replace(group, rows=local, aliases=local_aliases)
            _, reason = candidate_surface_or_entity_grounded(candidate, title_only)
            if reason in {"exact_base_title", "exact_2char_title_token", "provenance_alias",
                          "provenance_alias_ending", "title_wordstart_abbrev", "title_initial_abbrev",
                          "title_2char_wordstart_abbrev", "title_intraword_abbrev"}:
                last_slot = groups_unsorted[MAX_T1_CANDIDATES - 1]
                protected = any(verbatim_official_headline(r, fields) for r in last_slot.rows) or (
                    answer_url and answer_url in candidate_product_urls(last_slot))
                if pos >= MAX_T1_CANDIDATES and not protected:
                    groups_unsorted.insert(MAX_T1_CANDIDATES - 1, groups_unsorted.pop(pos))
                break
    out = [replace(group, cid=f"c{idx}") for idx, group in enumerate(groups_unsorted, 1)]
    return out, total_conflicts


def _webtoon_ocr_guard(fields: Dict[str, str]) -> bool:
    ocr = fields.get("ocr") or ""
    if not WEBTOON_OCR_RE.search(ocr):
        return False
    if NOVEL_OCR_RE.search(ocr):
        return False
    return True


def _bait_troll_guard(fields: Dict[str, str]) -> bool:
    return bool(POLITICAL_NEWS_OCR_RE.search(fields.get("ocr") or "") and BAIT_COMMENT_RE.search(fields.get("comments") or ""))


def _comparison_simile_guard(group: CanonicalWorkGroup, fields: Dict[str, str]) -> bool:
    head = (fields.get("title") or "") + "\n" + (fields.get("body") or "")[:300]
    if not SIMILE_RE.search(head):
        return False
    ocr = fields.get("ocr") or ""
    if ocr and norm_compact(edition_text(group.title)) not in norm_compact(ocr):
        return True
    return False


def _author_new_work_guard(group: CanonicalWorkGroup, fields: Dict[str, str]) -> bool:
    ptitle = fields.get("title") or ""
    body = (fields.get("body") or "").strip()
    if not AUTHOR_NEW_WORK_RE.search(ptitle):
        return False
    if re.search(r"(?:신작|차기작|후속작)", group.title):
        return False
    if READING_CUE_RE.search(ptitle) and re.search(
        r"(?:신작|차기작|후속작)\s*['\"《「]?\s*" + re.escape(group.title), ptitle, re.I,
    ):
        return False  # 제목이 새로 읽는 작품을 직접 밝혔다. 그 역할은 U2가 확인한다.
    if len(body) < 40 and not READING_CUE_RE.search(body):
        return True
    return False


def _fanfic_bracket_mismatch(group: CanonicalWorkGroup, fields: Dict[str, str]) -> bool:
    """묶음의 group.title 자체가 괄호 표기 팬픽일 때만 팬픽 후보 '[원작] 부제'를 막는다."""
    post_all = "\n".join(fields.get(f) or "" for f in FIELDS)
    norm_post_all = norm_compact(post_all)
    has_fanfic_cue = bool(FANFIC_CUE_RE.search(post_all))

    m = LEADING_BRACKET_RE.match(group.title or "")
    if not m:
        return False
    tag, subtitle = m.group(1).strip(), m.group(2).strip()
    if EDITION_TAG_RE.match(tag):
        return False
    norm_sub = norm_compact(strip_trailing_hanja_paren(edition_text(subtitle)))
    if len(norm_sub) >= 4 and norm_sub in norm_post_all:
        return False
    if subtitle and subtitle in post_all:
        return False
    raw_sub_words = WORD_SPLIT_RE.split(strip_trailing_hanja_paren(subtitle))
    sub_stems: list[str] = []
    for w in raw_sub_words:
        nw = norm_compact(w)
        if not nw or nw in GENERIC_2CHAR_WORDS:
            continue
        for stem in reversed(_strip_particles(nw)):
            if len(stem) >= 2 and stem not in GENERIC_2CHAR_WORDS:
                sub_stems.append(stem)
                break
    norm_tag = norm_compact(tag)
    if (norm_tag and norm_tag in norm_post_all
            and len(set(sub_stems)) >= 2
            and sum(1 for st in set(sub_stems) if st in norm_post_all) >= 2):
        return False
    return not has_fanfic_cue


def _comment_answer_names_work(group: CanonicalWorkGroup, fields: Dict[str, str], quote: Dict[str, Any]) -> bool:
    if quote.get("source") != "comments":
        return False
    title = norm_compact(edition_text(group.title))
    if len(title) < 3 or title in COMMUNITY_TERMS or title not in norm_compact(quote["raw_quote"]):
        return False
    links = official_urls_in_text(fields.get("comments", ""))
    if links and links.isdisjoint(group.verified_urls + group.unverified_urls):
        return False
    lines = [re.sub(r"\s*-\s*dc (?:official )?App\s*$", "", line).strip()
             for line in fields["comments"].splitlines() if line.strip()]
    for index, line in enumerate(lines):
        if title not in norm_compact(line) or line.endswith(("?", "？")) or norm_compact(quote["raw_quote"]) not in norm_compact(line):
            continue
        previous = lines[index - 1] if index else ""
        following = lines[index + 1] if index + 1 < len(lines) else ""
        if re.fullmatch(r"(?:정답(?:입니다|이에요|이야)?|맞습니다)[.! ]*", following):
            return True
        if re.fullmatch(r"(?:뭐|머|" + _WHICH_WORK + r")\s*(?:읽(?:는데|음|어)|보(?:는데|는\s*중|냐))\s*[?？]*", previous):
            return True
    return False


def candidate_surface_or_entity_grounded(
    group: CanonicalWorkGroup,
    fields: Dict[str, str],
    *,
    title_token_df=None,
    official_catalog=None,
) -> Tuple[bool, str]:
    surface, reason = _grounded_surface(
        group, fields, title_token_df=title_token_df, official_catalog=official_catalog
    )
    return bool(surface), reason


def _other_grounded_work_mentions(groups: Sequence[CanonicalWorkGroup], selected: CanonicalWorkGroup,
                                  fields: Dict[str, str], matched_surface: str) -> list[dict]:
    """실제 T1 후보 목록에서 다른 작품을 가리키는, 위치가 확인된 독립 근거를 찾는다."""
    selected_forms = {norm_compact(x) for x in (*selected.raw_titles, *selected.aliases, matched_surface)}
    selected_people = {norm_compact(x) for x in (*selected.characters, *selected.authors)}
    mentions = []
    for group in groups[:MAX_T1_CANDIDATES]:
        if (group.group_key == selected.group_key or work_title_key(group.title) == work_title_key(selected.title)
                or candidate_product_urls(group) & candidate_product_urls(selected)):
            continue
        for channel in ("title", "body", "ocr", "comments"):
            text = fields.get(channel) or ""
            if not text:
                continue
            # 필드 경계를 넘어 단어가 이어지지 않도록 채널마다 따로 점수를 매긴다.
            surface, reason = _grounded_surface(group, {"title": text})
            if not surface:
                continue
            if reason in {"direct_url_in_post", "url_text_in_post"}:
                linked = official_urls_in_text(text) & (candidate_product_urls(group) - candidate_product_urls(selected))
                if not linked:
                    continue
                surface = min(linked)
            elif reason in {"exact_base_title", "exact_2char_title_token", "provenance_alias", "provenance_alias_ending",
                            "parody_full_subtitle_in_post", "alias_and_entity_in_post"}:
                words = [norm_compact(w) for w in surface.split(",")]
                if not any(w and w not in selected_people and not any(w in form for form in selected_forms)
                           for w in words):
                    continue
                if reason.startswith("provenance_alias") and not any(
                        r.get("binding_verified") and any(norm_compact(part) == words[0]
                        for alias in r.get("aliases") or () for part in re.split(r"[,/]+", alias))
                        for r in group.rows):
                    continue
                if reason.startswith("exact") and not surface_spans(text, {norm_compact(edition_text(group.title))}):
                    continue
            else:
                # 검색 결과가 겹치거나 생성한 축약이 맞는 것은 독립된 언급이 아니다.
                continue
            mentions.append({"title": group.title, "channel": channel, "surface": surface, "reason": reason})
            break
    return mentions


def _author_quote_matches(group: CanonicalWorkGroup, fields: Dict[str, str]) -> list[dict]:
    """글쓴이가 쓴 발췌를 이 작품의 검증된 상품에 등록된 이름과 연결한다."""
    matches = []
    excluded = GENERIC_STOP_ABBREV | GENERIC_2CHAR_WORDS | GENERIC_ENTITY_NAMES | {norm_compact(a) for a in group.authors}
    for field, kind in (("characters", "character"), ("aliases", "alias")):
        registered = {}
        for row in group.rows:
            url = canonical_official_url(row.get("url"))
            if not row.get("binding_verified") or url not in group.verified_urls:
                continue
            for value in row.get(field) or ():
                for name in (re.split(r"[,/]+", value) if kind == "alias" else [value]):
                    key = norm_compact(name)
                    if len(key) >= 2 and key not in excluded:
                        registered.setdefault(key, (name.strip(), url, row.get("source_partition") or "verified_catalog_row"))

        found = set()
        for channel in ("title", "body"):
            original = fields.get(channel) or ""
            for key, (name, url, source) in registered.items():
                if key in found or len(found) >= 4:
                    continue
                spelling = r"\s*".join(re.escape(word) for word in name.split())
                for hit in re.finditer(r"(?<!\w)" + spelling + r"[가-힣a-zA-Z0-9]*(?!\w)", original, re.I):
                    token = norm_compact(hit[0])
                    if key not in _strip_particles(token) and not (
                            kind == "alias" and len(key) >= 3 and ALIAS_ENDING_RE.sub("", token) == key):
                        continue
                    matches.append(dict(kind=kind, name=name, channel=channel, product_url=url, catalog_source=source,
                                        quote=original[max(0, hit.start()-56):hit.end()+72]))
                    found.add(key)
                    break
    return matches


def matched_work_people(authors: Sequence[str], characters: Sequence[str], fields: Dict[str, str]) -> tuple[set[str], set[str]]:
    text = "\n".join(fields.get(ch) or "" for ch in ("title", "body", "ocr"))
    tokens = {v for word in WORD_SPLIT_RE.split(text) for v in _strip_particles(norm_compact(word))}
    author_names = {norm_compact(a) for a in authors}
    matched_authors = {a for a in author_names if len(a) >= 2 and a not in GENERIC_2CHAR_WORDS and a in tokens}
    for name in authors:
        parts = name.split()
        if len(parts) >= 2 and re.search(r"(?<!\w)" + r"\s+".join(map(re.escape, parts))
                                       + r"(?:은|는|이|가|의|도|님)?(?!\w)", text, re.I):
            matched_authors.add(norm_compact(name))
    matched_chars = {c for c in map(norm_compact, characters) if len(c) >= 2 and c in tokens
                     and c not in GENERIC_2CHAR_WORDS and c not in GENERIC_ENTITY_NAMES and c not in author_names}
    return matched_authors, matched_chars


def _single_title_request(text: str) -> bool:
    if MULTIPLE_TITLE_REQUEST_RE.search(text):
        return False
    return bool(SINGLE_TITLE_REQUEST_RE.search(text) or (SCENE_CLUE_RE.search(text) and CLUE_REQUEST_RE.search(text)))


def _comment_initials_answer_context(question: str, authored: str) -> bool:
    return bool(re.fullmatch(_INITIAL_TITLE_REQUEST + r"[?？.! ]*", question)
                and (specific_story_context(authored) or WORK_QUIZ_RE.search(authored)
                     or re.search(r"서재|읽는\s*중|읽고\s*있", authored)))


def specific_story_context(text: str) -> bool:
    # 이야기·회차 단서와 함께 어느 정도의 설명이 있어야 한다.
    match = STORY_CONTEXT_RE.search(text)
    return bool(match and len(norm_compact(text[:match.start()] + text[match.end():])) >= 8)


def verbatim_official_headline(row: dict, fields: dict) -> bool:
    if row.get("headline_match") != "exact":
        return False
    plain = re.sub(r"^(?:\s*\[[^\]]+\]\s*)+", "", edition_text(row["title"]))
    key = norm_compact(plain)
    surface = row.get("headline_surface") or ""
    if row.get("single_title_subject") and row.get("source_partition") == "official_platform_snapshot":
        return len(key) >= 3 and key == norm_compact(surface) and bool(surface_spans(fields.get("title") or "", {key}))
    return (len(plain.split()) >= 2 and len(key) >= 5 and len(surface.split()) >= 2
            and norm_compact(surface) == key and bool(surface_spans(fields.get("title") or "", {key})))


def direct_comment_answer_url(fields: dict) -> str:
    comments = fields.get("comments") or ""
    links = official_urls_in_text(comments)
    if len(links) != 1:
        return ""
    url = next(iter(links))
    text = "\n".join(fields.get(k) or "" for k in ("title", "body"))
    if (MULTIPLE_TITLE_REQUEST_RE.search(text) or GENRE_FRAME_RE.search(text)
            or RECOMMENDATION_REQUEST_RE.search(text) or official_urls_in_text(text) - links):
        return ""
    # 댓글에서 어떤 작품인지 물었고 글쓴이가 정확히 이 링크로 답했다.
    if official_urls_in_text(fields.get("author_title_answer") or "") == links:
        return url
    author_question = _single_title_request(text) or WORK_QUIZ_RE.search(text)
    lines = [line.strip() for line in comments.splitlines() if line.strip()]
    for i, line in enumerate(lines):
        if url not in official_urls_in_text(line):
            continue
        answer = re.sub(r"https?://\S+|\s*-\s*dc (?:official )?App\s*$", "", line, flags=re.I).strip()
        if not re.fullmatch(r"(?:정답|제목|링크|여기|이거|이겁니다|이거임|이 작품)(?:은|는|요|입니다)?[ .:!]*|", answer):
            continue
        prior = lines[i-1] if i else ""
        if (author_question or _comment_initials_answer_context(prior, text) or
                (specific_story_context(text) and re.search(r"제목\s*(?:뭐|머|뭔)|" + _WHICH_WORK, prior))):
            return url
    return ""


def _within_one_edit(a: str, b: str) -> bool:
    if len(a) > len(b):
        a, b = b, a
    if len(b) - len(a) > 1:
        return False
    for i, ch in enumerate(a):
        if ch != b[i]:
            return a[i + (len(a) == len(b)):] == b[i + 1:]
    return True


def shared_alias_review_basis(fields: dict, decision: dict, title: str, rivals: set[str]) -> str:
    target = norm_compact(edition_text(title))
    others = {norm_compact(edition_text(r)) for r in rivals}
    if not target or target in others:
        return ""
    authored = "\n".join(fields.get(k) or "" for k in ("title", "body"))
    if any(surface_spans(authored, {r}) for r in others if r):
        return ""
    # 짧은 표기만으로는 여전히 모호하다. 확인된 퀴즈 정답은 독립된 근거다.
    if WORK_QUIZ_RE.search(authored) or _single_title_request(authored):
        replies = [s.strip() for s in (fields.get("comments") or "").splitlines() if s.strip()]
        if any(norm_compact(s) == target and re.fullmatch(r"(?:정답(?:입니다)?|맞습니다)[.! ]*", nxt)
               for s, nxt in zip(replies, replies[1:])):
            return "confirmed_complete_title"
    if len(target) >= 3 and surface_spans(authored, {target}):
        return "complete_official_title"
    if len(target) >= 5:
        for line in authored.splitlines():
            words = re.findall(r"[가-힣A-Za-z0-9]+", line.lower())
            for i in range(len(words)):
                window = ""
                for word in words[i:]:
                    window += word
                    if len(window) > len(target) + 1:
                        break
                    if (_within_one_edit(window, target) and window != target
                            and not any(_within_one_edit(window, rival) for rival in others)):
                        return "unique_one_edit_title"
    clue = norm_compact(decision.get("matched_surface"))
    if not clue or not surface_spans(authored, {clue}):
        return ""
    history = re.search(r"재독(?:했|중|하|함)|다시\s*읽(?:었|는\s*중)|정주행했|처음\s*(?:읽|본).{0,12}(?:때|시절|학생)", authored)
    duration = re.search(r"(?:\d+|며칠|하루|한\s*달).{0,10}(?:동안|내내).{0,22}(?:읽|봤|봄)", authored)
    other_mentions = any(m.get("channel") in {"title", "body"} for m in decision.get("other_grounded_work_mentions", ()))
    if (history or duration) and not other_mentions and (len(clue) == 2 or target.startswith(clue)):
        return "single_work_reading_history"
    if target.startswith(clue) and len(clue) >= 3 and re.search(
        r"읽으러\s*(?:감|간다)|읽기\s*시작|읽는\s*중|정주행\s*중|완독했", authored
    ):
        return "title_prefix_reading_context"
    return ""


def contextual_l1_alias(fields: dict, decision: dict) -> bool:
    clue = norm_compact(decision.get("matched_surface"))
    if len(clue) < 3 or not decision.get("l1_binding_grounded"):
        return False
    if not any(m["kind"] == "alias" and norm_compact(m["name"]) == clue
               for m in decision.get("author_quote_matches", ())):
        return False
    body = fields.get("body") or ""
    text = (fields.get("title") or "") + "\n" + body
    if (len(clue) >= 4 and not any(m["channel"] in {"title", "body"} for m in decision.get("other_grounded_work_mentions", ())) and
            re.search(r"읽으러\s*(?:감|간다|가야)|읽기\s*시작|정주행\s*(?:간다|시작)|읽어\s*봐야", text)):
        return True
    phrases = {norm_compact(s) for s in re.split(r"[.!?。\n]+", body) if len(norm_compact(s)) >= 7}
    if sum(map(len, phrases)) >= 25 and re.search(
        r"주인공|등장인물|세계관|배경|설정|장면|대사|인물|죽었|죽고|살아남|탈출|갇혀|정체|배신|반전|기억을"
        r"|사람들끼리|해결하는|소설인\s*줄|작중|능력.{0,8}(?:없이|잃)", body
    ):
        return True
    # 같은 줄을 반복한 것만으로는 이어지는 서사의 근거가 되지 않는다.
    return (len(phrases) >= 3 and sum(map(len, phrases)) >= 35 and
            bool(re.search(r"주인공|등장인물|세계관|설정|장면|대사|말하|말했|말하지|이라고|라면서|에게|다가", body)))


_COMMENT_TITLE_REQUEST_LINE_RE = re.compile(
    r"^(?:(?:이거|이건|이게|이거는|저거|이\s*(?:소설|작품))?\s*)?"
    r"(?:제목(?:\s*(?:좀|뭐(?:임|야|냐|에요|예요|가요)?|뭔(?:데|지|가요)?|머(?:임|야)?|알려(?:줘|주|주세요)?))?"
    r"|작품\s*명(?:\s*(?:좀|뭐(?:임|야)?|알려(?:줘|주)?)?)?"
    r"|출처(?:\s*(?:좀|뭐(?:임|야)?)?)?"
    r"|(?:뭔|무슨|어느)\s*(?:소설|작품|작)(?:\s*(?:임|이야|인가요|이에요|예요|이냐|냐|인지))?"
    r")[\s?？!.~…]*$"
)


_VOLUME_MILESTONE = re.compile(r"(?<!\d)(\d{1,2})\s*부\s*(?:완결|완(?=$|[\s.,!?이은는을과으임])|종료)")


def _comment_confirms_serialization(title: str, fields: dict) -> bool:
    """작품명을 답한 댓글을 제목의 축약 별칭과 본문과 같은 권·화수가 독립적으로 뒷받침하는지 본다."""
    header = norm_compact(fields.get("title") or "")
    parts = [norm_compact(w) for w in edition_text(title).split()]
    if len(parts) < 2 or len(parts[-1]) < 2:
        return False
    # 제목 각 단어의 첫 음절과 마지막 단어의 앞부분을 이은 표기 바로 뒤에 연재 소식이 온다.
    initials = "".join(w[0] for w in parts[:-1] if w)
    if not initials or not any(initials + parts[-1][:n] + event in header
                               for n in range(2, len(parts[-1]) + 1) for event in ("완결", "휴재", "연재", "복귀")):
        return False
    milestones = set(_VOLUME_MILESTONE.findall(fields.get("body") or ""))
    if not milestones:
        return False
    for line in (fields.get("comments") or "").splitlines():
        if (surface_spans(line, {norm_compact(title)}) and milestones.intersection(_VOLUME_MILESTONE.findall(line))
                and not re.search(r"추천|비슷한|같은\s*(?:소설|작품)", line)):
            return True
    return False


def _comment_identifies_subject(group: CanonicalWorkGroup, fields: dict) -> bool:
    authored = "\n".join(fields.get(ch) or "" for ch in ("title", "body"))
    if MULTIPLE_TITLE_REQUEST_RE.search(authored) or RECOMMENDATION_REQUEST_RE.search(authored) or GENRE_FRAME_RE.search(authored):
        return False
    author_context = WORK_QUIZ_RE.search(authored) or specific_story_context(authored)
    title = norm_compact(edition_text(group.title))
    urls = candidate_product_urls(group)
    comments = fields.get("comments") or ""
    if not urls or official_urls_in_text(comments) - urls:
        return False
    if _comment_confirms_serialization(group.title, fields):
        return True
    l1_aliases = {
        norm_compact(part)
        for r in group.rows
        if r.get("binding_verified")
        and r.get("source_partition") not in {"official_platform_snapshot", "hybrid_m3_live_t2_verified"}
        for a in r.get("aliases") or ()
        for part in re.split(r"[,/]+", str(a))
    } - GENERIC_STOP_ABBREV - GENERIC_2CHAR_WORDS - GENERIC_ENTITY_NAMES - GALLERY_ROLES - {
        norm_compact(a) for a in group.authors
    }
    lines = [re.sub(r"\s*-\s*dc (?:official )?App\s*$", "", line).strip() for line in comments.splitlines() if line.strip()]
    for idx, line in enumerate(lines):
        without_links = re.sub(r"https?://\S+", "", line, flags=re.I)
        if re.search(r"추천|비슷한|같은\s*(?:소설|작품)|어떠|어때|[?？]", without_links):
            continue
        reply = norm_compact(line)
        recent_priors = lines[max(0, idx - 2):idx]
        if any(
            not re.search(r"추천|비슷한|유사한|무슨\s*맛", p) and _COMMENT_TITLE_REQUEST_LINE_RE.fullmatch(p)
            for p in recent_priors
        ):
            if (len(title) >= 6 and reply == title) or (len(reply) >= 3 and reply in l1_aliases):
                return True
        prior = lines[idx - 1] if idx else ""
        if _comment_initials_answer_context(prior, authored):
            words = edition_text(group.title).casefold().split()
            # 이어지는 답글은 부제를 생략할 수 있다. 제목의 온전한 단어 두 개가 있어야 한다.
            if (official_urls_in_text(line) & urls or reply == title or
                    (len(words) >= 3 and len(reply) >= 4 and reply == norm_compact(" ".join(words[:-1])))):
                return True
        reading_inquiry = (not re.search(r"추천|비슷한|유사한|무슨\s*맛", prior) and
                           re.search(r"(?:뭐|머)\s*(?:읽|보)(?:는데|는\s*중|냐|음)|" + _WHICH_WORK + r"|제목\s*(?:뭐|머|뭔)", prior))
        if not author_context and not reading_inquiry:
            continue
        if official_urls_in_text(line) & urls:
            return True
        if not surface_spans(line, {title}) or title in GENERIC_2CHAR_WORDS or len(title) < 3:
            continue
        if (_single_title_request(prior) or reading_inquiry
                or reply in {title, title + "임", title + "입니다"}
                or re.search(r"(?:정답|제목)(?:은|이|:|\s)", line)):
            return True
    return False


def _verified_author_surface(group: CanonicalWorkGroup, fields: dict) -> tuple[str, str]:
    excluded = GENERIC_STOP_ABBREV | GENERIC_2CHAR_WORDS | GENERIC_ENTITY_NAMES | GALLERY_ROLES
    excluded = excluded | {norm_compact(a) for a in group.authors}
    channels = [fields.get(ch) or "" for ch in ("title", "body", "ocr")]
    for row in group.rows:
        if not row.get("binding_verified") or canonical_official_url(row.get("url")) not in group.verified_urls:
            continue
        aliases = {norm_compact(n) for a in row.get("aliases") or () for n in re.split(r"[,/]+", a)}
        registered = {str(c).strip() for c in row.get("characters") or () if c}
        names = {norm_compact(c) for c in registered}
        # 따로 등록된 띄어 쓴 호칭은 세 음절 성명의 이름 부분을
        # 입증할 수 있다. 접미사만 보고 추정하지 않는다.
        final_words = {c.split()[-1] for c in registered if len(c.split()) > 1}
        names.update(n for n in final_words if len(n) == 2 and any(
            len(c) == 3 and c.endswith(n) for c in registered))
        for surfaces, reason in ((aliases, "provenance_alias"), (names, "single_character_in_post")):
            eligible = {n for n in surfaces - excluded if len(n) >= 2}
            for text in channels:
                if hits := surface_spans(text, eligible):
                    return hits[0][2], reason
    return "", ""


def verified_headline_prefix(row, fields):
    surface = row.get("headline_surface") or ""
    return (row.get("headline_match") == "prefix" and row.get("source_partition") == "official_platform_snapshot"
            and len(surface.split()) >= 2 and len(norm_compact(surface)) >= 5
            and bool(surface_spans(fields.get("title") or "", {norm_compact(surface)})))


def _crossword_snapshot_prefix(row, fields) -> bool:
    """L2 제목의 첫 단어에서 둘째 단어로 이어지는 4자 이상 한 단어 머리 표기가 유일한지 본다."""
    if (row.get("match_type") != "official_snapshot_prefix"
            or row.get("source_partition") != "official_platform_snapshot"):
        return False
    surface = str(row.get("matched_surface") or "").strip()
    if not surface or len(surface.split()) != 1:
        return False
    title = str(row.get("title") or "")
    tagged = LEADING_BRACKET_RE.match(title)
    if tagged and not EDITION_TAG_RE.fullmatch(tagged.group(1).strip()):
        return False
    plain = edition_text(tagged.group(2) if tagged else title)
    words = [norm_compact(w) for w in WORD_SPLIT_RE.split(plain.casefold()) if norm_compact(w)]
    key = norm_compact(surface)
    return (
        len(key) >= 4
        and key not in GENERIC_2CHAR_WORDS | GENERIC_STOP_ABBREV | GENERIC_ENTITY_NAMES | _TROPE_STEMS
        and not key.endswith(("물", "소설", "장르", "웹툰", "만화", "애니", "게임"))
        and len(words) >= 2
        and len(words[0]) >= 2
        and len(key) > len(words[0])
        and "".join(words).startswith(key)
        and bool(surface_spans(fields.get("title") or "", {key}, particles_only=True))
    )


def _headline_evidence(chosen, groups, fields):
    """제목에 포함된 작품명은 자기 상품에 먼저 귀속시킨 뒤, 남은 단어를 다른 작품으로 볼지 판단한다."""
    selected = {work_title_key(x) for x in (*chosen.raw_titles, *chosen.aliases)}
    rivals = {}
    for group in groups:
        if group.group_key == chosen.group_key:
            continue
        for row in group.rows:
            surface = row.get("headline_surface")
            if surface and not any(norm_compact(surface) in name for name in selected):
                rivals[group.title] = (surface, row["headline_match"])
    authored = {ch: fields.get(ch) or "" for ch in ("title", "body")}
    for surface, _ in rivals.values():
        pattern = r"[\W_]*".join(map(re.escape, norm_compact(surface)))
        authored = {ch: re.sub(pattern, " ", value, flags=re.I) for ch, value in authored.items()}
    products = candidate_product_urls(chosen)
    names = {norm_compact(edition_text(x)) for x in (*chosen.raw_titles, *chosen.aliases)} - GENERIC_2CHAR_WORDS - {""}
    direct = any(surface_spans(text, names) or products & official_urls_in_text(text) for text in authored.values())
    if not direct:
        direct = bool(_verified_author_surface(chosen, authored)[0])
    if not direct and not rivals:
        direct = bool(_grounded_surface(chosen, authored, channel_check=True)[0])
    comments = fields.get("comments") or ""
    comment_only = not direct and bool(surface_spans(comments, names) or products & official_urls_in_text(comments))
    return sorted(rivals), direct, comment_only and any(kind == "exact" for _, kind in rivals.values())


def web_decoded_lead(row, fields):
    """글쓴이의 단서와 이 작품을 함께 언급한, 길이가 제한된 검색 발췌 하나만 받아들인다."""
    lead = row.get("t2_web_decode")
    if not lead:
        return None
    clue = lead.get("post_clue") or ""
    evidence = lead.get("web_evidence") or ""
    title = norm_compact(edition_text(row.get("title") or ""))
    key = norm_compact(clue)
    person = lead.get("evidence_type") == "named_character"
    if person and (not re.fullmatch(r"[가-힣]{3,12}", clue) or clue in GENERIC_ENTITY_NAMES
                   or not re.search(r"등장인물|히로인|주인공|등장\s*캐릭터", evidence)):
        return None
    # 등장인물 이름은 글에서 공동격 조사를 달고 나오거나
    # 인용된 정의에서 주격 조사를 달고 나올 수 있다.
    post_names = {key, key + "이랑", key + "랑"} if person else {key}
    if (2 <= len(key) <= 32 and title and key != title and key not in GENERIC_2CHAR_WORDS | GENERIC_STOP_ABBREV
            and 0 < len(evidence) <= 120 and title in norm_compact(evidence)
            and surface_spans(re.sub(r"(?:이?라고)(?=\s|[.,!?]|$)", "", evidence), {key}) and any(
                surface_spans(fields.get(ch) or "", post_names) for ch in ("title", "body"))):
        return {"post_clue": clue, "web_evidence": evidence, **({"evidence_type": "named_character"} if person else {})}
    return None


_UNSPACED_ABBREV_TAIL_RE = re.compile(
    r"(?:읽(?:고|었|는)|보(?:고|니|면)|믿고(?:결제|읽)|정주행|재독"
    r"|잼(?:슴|씀|음|있|없|따|다|나)?|재밌|재미|노잼|꿀잼|완결|하차|볼만|어떰|어때|보러|복귀|휴재|연재)"
)
AUTHOR_TITLE_WORD_MAX_DF = 60
_TYPO_CAPTION_PREFIX_RE = re.compile(
    r"^\s*(?:\[[^\]]{1,24}\]|\([^)]{1,24}\)|(?:ts|bl|gl|스포|후기|질문|잡담|리뷰|추천|공지)\))\s*",
    re.IGNORECASE,
)
_TYPO_TOKEN_SPLIT_RE = re.compile(r"[^가-힣ㄱ-ㅎㅏ-ㅣa-zA-Z0-9]+")
_TYPO_COLLISION_PARTICLE_RE = re.compile(
    r"(?:에서|에선|으로|까지|부터|이랑|을|를|은|는|이|가|도|만|의|와|과|로|랑)$"
)


def _is_single_jamo_substitution(a: str, b: str) -> bool:
    if not (0xAC00 <= ord(a) <= 0xD7A3 and 0xAC00 <= ord(b) <= 0xD7A3):
        return False
    nfd_a = unicodedata.normalize("NFD", a)
    nfd_b = unicodedata.normalize("NFD", b)
    return len(nfd_a) == len(nfd_b) and sum(x != y for x, y in zip(nfd_a, nfd_b)) == 1


def _t2_title_single_jamo_typo(
    group: CanonicalWorkGroup,
    fields: Dict[str, str],
    official_catalog=None,
) -> str:
    has_title = getattr(official_catalog, "has_normalized_title", None)
    if not callable(has_title):
        return ""
    has_t2 = any(
        r.get("source_partition") == "hybrid_m3_live_t2_verified"
        or r.get("t2_web_decode")
        or "t2_decode_rank" in r
        or str(r.get("match_type") or "").startswith("t2_")
        for r in group.rows
    )
    if not has_t2:
        return ""
    title_key = norm_compact(edition_text(group.title))
    if len(title_key) < 6:
        return ""
    raw_head = str(fields.get("title") or "")
    while True:
        stripped = _TYPO_CAPTION_PREFIX_RE.sub("", raw_head, count=1)
        if stripped == raw_head:
            break
        raw_head = stripped
    tokens = [tok for tok in (norm_compact(t) for t in _TYPO_TOKEN_SPLIT_RE.split(raw_head)) if tok]
    if not tokens:
        return ""
    prefix = ""
    match_end = 0
    acc = ""
    for idx, tok in enumerate(tokens, start=1):
        acc += tok
        if len(acc) == len(title_key):
            prefix = acc
            match_end = idx
            break
        if len(acc) > len(title_key):
            return ""
    if not prefix:
        return ""
    diffs = [(a, b) for a, b in zip(prefix, title_key) if a != b]
    if len(diffs) != 1 or not _is_single_jamo_substitution(diffs[0][0], diffs[0][1]):
        return ""
    longer = "".join(tokens[:match_end - 1])
    for tok in tokens[match_end - 1:]:
        candidate = longer + tok
        if has_title(candidate):
            return ""
        stripped = _TYPO_COLLISION_PARTICLE_RE.sub("", tok)
        if stripped and stripped != tok and has_title(longer + stripped):
            return ""
        longer = candidate
    return prefix


def _grounded_surface(
    group: CanonicalWorkGroup,
    fields: Dict[str, str],
    *,
    channel_check: bool = False,
    title_token_df=None,
    official_catalog=None,
) -> tuple[str, str]:
    """게이트가 쓴 글의 근거를 검색 점수와 별개로 반환한다."""
    ptitle = fields.get("title") or ""
    pbody = fields.get("body") or ""
    pocr = fields.get("ocr") or ""
    pcomments = fields.get("comments") or ""

    post_tbo = "\n".join((ptitle, pbody, pocr))
    post_all = post_tbo + "\n" + pcomments
    norm_post_tbo = norm_compact(post_tbo)
    norm_post_all = norm_compact(post_all)

    allow_comments_surface = bool(
        TITLE_QUESTION_RE.search(ptitle + "\n" + pbody[:200])
        or _single_title_request(ptitle + "\n" + pbody)
        or bool(pocr.strip())
        or len(norm_compact(ptitle)) < 4
    )
    active_text = post_all if allow_comments_surface else post_tbo
    norm_active = norm_post_all if allow_comments_surface else norm_post_tbo

    raw_word_list = [tok for tok in WORD_SPLIT_RE.split(active_text.lower()) if tok]
    counter_context = active_text.lower()
    single_candidate_tokens: set[str] = set()
    joined_window_candidates: dict[str, list[tuple[str, tuple[str, ...]]]] = defaultdict(list)
    exact_token_set: set[str] = set()
    generic_tokens = []
    word_stems: list[str] = []
    for w in raw_word_list:
        nw = norm_compact(w)
        forms = _strip_particles(nw)
        word_stems.append(forms[-1] if forms else "")
        generic = any(f in COMMUNITY_TERMS or f in GALLERY_ROLES for f in forms)
        generic_tokens.append(generic)
        if not nw or generic:
            continue
        for f in forms:
            single_candidate_tokens.add(f)
            exact_token_set.add(f)
        numbered = counter_stem(nw, counter_context)
        if numbered and numbered not in COMMUNITY_TERMS and numbered not in GALLERY_ROLES:
            single_candidate_tokens.add(numbered)
            exact_token_set.add(numbered)
        reading = re.fullmatch(r"([가-힣0-9]{3,8}?)(?:다[봤봣]다|[봤봣]다|재밌(?:다|네|음)?|꿀잼)", nw)
        if reading:
            single_candidate_tokens.add(reading[1])
            exact_token_set.add(reading[1])
        if len(nw) >= 5 and all("가" <= c <= "힣" for c in nw):
            for k in (3, 4, 5):
                # 축약 제목 뒤에는 읽기·평가·상태 동사가 띄어쓰기 없이 붙을 수 있다.
                # 합성어를 아무 데서나 자른 조각은 제목 언급이 아니다.
                if k < len(nw) and (ALIAS_ENDING_RE.fullmatch(nw[k:]) or _UNSPACED_ABBREV_TAIL_RE.match(nw[k:])):
                    single_candidate_tokens.add(nw[:k])
    for win_size in (2, 3, 4):
        for i in range(0, max(0, len(raw_word_list) - win_size + 1)):
            if all(generic_tokens[i:i + win_size]):
                continue
            joined = "".join(norm_compact(raw_word_list[j]) for j in range(i, i + win_size))
            if 3 <= len(joined) <= 32:
                win_stems = tuple(word_stems[i:i + win_size])
                forms = _strip_particles(joined)
                for f in forms:
                    exact_token_set.add(f)
                joined_window_candidates[forms[-1]].append((joined, win_stems))

    # 0. URL 직접 근거
    for r in group.rows:
        mtype = str(r.get("match_type") or "").lower()
        if not channel_check and any(k in mtype for k in ("direct_url", "url_match", "product_id", "explicit_url")):
            return str(r.get("matched_surface") or r.get("url") or r.get("product_id") or ""), "direct_url_in_post"
    if linked := official_urls_in_text(post_all).intersection(candidate_product_urls(group)):
        return min(linked), "url_text_in_post"

    # 1. 기본 제목 완전 일치
    clean_spaced_raw = strip_trailing_hanja_paren(group.title)
    clean_spaced_raw = EDITION_BRACKET_RE.sub(" ", clean_spaced_raw)
    base = norm_compact(edition_text(group.title)) or norm_compact(clean_spaced_raw)
    if base not in COMMUNITY_TERMS:
        if len(base) >= 3 and base in norm_active:
            return base, "exact_base_title"
        if len(base) == 2 and base not in COMMON_ADVERBS and base in exact_token_set:
            return base, "exact_2char_title_token"

    tagged = LEADING_BRACKET_RE.match(group.title)
    if tagged and not EDITION_TAG_RE.fullmatch(tagged.group(1)):
        if _fanfic_bracket_mismatch(group, fields):
            return "", "fanfic_bracket_mismatch"
        subtitle = tagged.group(2).strip()
        normalized = norm_compact(subtitle)
        if (len(normalized) >= 3 and normalized not in GENERIC_STOP_ABBREV | GENERIC_2CHAR_WORDS | GENERIC_ENTITY_NAMES
                and re.search(r"(?<!\w)" + re.escape(subtitle) + r"(?:은|는|이|가|을|를|의|도|에서)?(?!\w)", post_tbo, re.I)):
            return subtitle, "parody_full_subtitle_in_post"

    # 2. 출처가 있는 별칭(도메인 규칙에 따라 '아생갤' 같은 작품명+갤러리 축약 포함)
    author_names = {norm_compact(a) for a in group.authors}
    proven_aliases = {norm_compact(part) for r in group.rows if r.get("binding_verified")
                      and r.get("source_partition") != "official_platform_snapshot"
                      for a in r.get("aliases") or () for part in re.split(r"[,/]+", str(a))}
    whole_words = {form for word in raw_word_list for form in (word, PARTICLE_SUFFIX_RE.sub("", word))}
    whole_words.update(stem for word in raw_word_list if (stem := counter_stem(norm_compact(word), counter_context)))
    # 띄어쓰기 없이 붙은 별명+등장인물 표기는 글의 단어 전체와 일치해야 한다.
    # 두 부분은 같은 검증 상품 행에 속해야 한다.
    for row in group.rows:
        if not row.get("binding_verified") or row.get("source_partition") in {
            "official_platform_snapshot", "hybrid_m3_live_t2_verified"
        }:
            continue
        characters = {norm_compact(c) for c in row.get("characters") or ()}
        characters -= GENERIC_ENTITY_NAMES | GENERIC_2CHAR_WORDS | GALLERY_ROLES | proven_aliases
        aliases = {norm_compact(part) for a in row.get("aliases") or () for part in re.split(r"[,/]", a)}
        for alias in sorted(aliases - GENERIC_STOP_ABBREV, key=lambda a: (-len(a), a)):
            if len(alias) >= 3 and any(len(c) >= 2 and alias + c in whole_words for c in characters):
                return alias, "alias_and_entity_in_post"
    short_alias = ""
    other_long_alias = ""
    for al in group.aliases:
        for sub_al in re.split(r"[,/]+", al):
            nal = norm_compact(sub_al)
            if len(nal) >= 3 and nal in proven_aliases and nal not in GENERIC_STOP_ABBREV | GENERIC_2CHAR_WORDS | author_names:
                for ch in ("title", "body", "ocr", "comments"):
                    if ch == "comments" and not allow_comments_surface:
                        continue
                    for token in WORD_SPLIT_RE.split((fields.get(ch) or "").lower()):
                        if token != nal and ALIAS_ENDING_RE.sub("", token) == nal:
                            return sub_al, "provenance_alias_ending_comments" if ch == "comments" else "provenance_alias_ending"
                if nal in exact_token_set:
                    return sub_al, "provenance_alias"
            if len(nal) >= 2 and nal not in GENERIC_2CHAR_WORDS and nal not in author_names and nal in exact_token_set:
                if len(nal) == 2:
                    short_alias = nal
                elif not other_long_alias:
                    other_long_alias = sub_al
    if other_long_alias:
        return other_long_alias, "provenance_alias"

    # 3. 제목·본문·OCR의 작가·등장인물 이름
    matched_authors, matched_chars = matched_work_people(group.authors, group.characters, fields)
    if (matched_authors and matched_chars) or len(matched_chars) >= 2:
        return ", ".join(sorted(matched_authors | matched_chars)), "candidate_entity_in_post"
    if short_alias and (matched_authors or matched_chars - {short_alias}):
        return short_alias, "alias_and_entity_in_post"
    if len(matched_chars) == 1:
        character = next(iter(matched_chars))
        if len(character) >= 3 and (character in norm_compact(ptitle) or READING_CUE_RE.search(post_tbo)):
            return character, "single_character_in_post"

    raw_title_words = [w for w in WORD_SPLIT_RE.split(clean_spaced_raw) if w]
    title_words = [norm_compact(w) for w in raw_title_words if norm_compact(w)]

    if title_token_df is not None and matched_authors:
        verified_authors = [
            str(a).strip() for r in group.rows
            if r.get("binding_verified") and canonical_official_url(r.get("url"))
            for a in r.get("authors") or () if str(a).strip()
        ]
        tb_authors, _ = matched_work_people(verified_authors, (), {"title": ptitle, "body": pbody, "ocr": ""})
        long_authors = {a for a in tb_authors if len(a) >= 3}
        if long_authors:
            tb_text = ptitle + "\n" + pbody
            candidate_stems = sorted(
                _content_title_stems(title_words)
                - GENERIC_STOP_ABBREV - GENERIC_ENTITY_NAMES - _TROPE_STEMS - _HEADER_LABELS - long_authors
            )
            for stem in candidate_stems:
                if (len(stem) >= 3
                        and not stem.endswith(("물", "판타지", "로맨스", "웹소설", "장르소설"))
                        and surface_spans(tb_text, {stem})
                        and 0 < int(title_token_df(stem)) <= AUTHOR_TITLE_WORD_MAX_DF):
                    return stem, "author_and_title_word"

    # 4. 어두·어중 한국어 축약(예: 아생갤 -> 아카데미 생존 갤러리, 괴관국 -> 괴이관리국...)
    title_word_starts = set()
    acc = 0
    for w in title_words:
        title_word_starts.add(acc)
        acc += len(w)

    first_three_words = "".join(title_words[:3])
    title_initials = _hangul_initials(base)
    title_word_prefixes = {"".join(title_words[:k]) for k in range(2, len(title_words) + 1)}
    short_start = ""
    for tok in sorted(single_candidate_tokens, key=lambda t: (-len(t), t)):
        stem = _strip_particles(tok)[-1]
        if (tok in GENERIC_2CHAR_WORDS or tok in GENERIC_STOP_ABBREV
                or stem in GENERIC_2CHAR_WORDS or stem in GENERIC_STOP_ABBREV):
            continue
        if len(tok) >= 3 and all(c in CHO_SET for c in tok) and tok in title_initials:
            return tok, "title_initial_abbrev"
        if re.fullmatch(r"[가-힣0-9]{2,8}", tok) and len(re.findall(r"[가-힣]", tok)) >= 2:
            digits = re.findall(r"\d+", tok)
            if digits and digits != re.findall(r"\d+", base)[:len(digits)]:
                continue
            if digits and tok == title_words[0]:
                return tok, "numeric_title_first_word"
            if len(stem) >= 3 and len(re.findall(r"[가-힣]", stem)) >= 2:
                stem_pos = _is_ordered_subseq(stem, base)
                if stem_pos is not None and stem_pos[0] == 0 and len(title_word_starts.intersection(stem_pos)) >= 2:
                    return stem, "title_wordstart_abbrev"
                expanded = stem.translate(str.maketrans({"겜": "게임", "샘": "선생", "템": "아이템"}))
                if expanded != stem:
                    positions = _is_ordered_subseq(expanded, base)
                    if positions and positions[0] == 0 and len(title_word_starts.intersection(positions)) >= 2:
                        return stem, "title_wordstart_abbrev"
            pos = _is_ordered_subseq(tok, base)
            if pos is not None:
                starts_hit = sum(1 for p in pos if p in title_word_starts)
                if len(tok) == 2 and starts_hit == 2 and pos[0] == 0 and len(title_words) == 2:
                    short_start = tok
                if len(tok) >= 3 and pos[0] == 0 and 2 <= len(title_words) <= 4:
                    # 끝 조사를 뺀 실질 음절이 첫 단어를 넘어
                    # 이어져야 한다. 위치는 0부터 순서대로다.
                    intra_stem = PARTICLE_SUFFIX_RE.sub("", tok)
                    if (len(intra_stem) >= 3 and pos[len(intra_stem) - 1] >= len(title_words[0])
                            and all(ch in first_three_words for ch in tok)
                            and not any(tok in word for word in title_words)):
                        return tok, "title_intraword_abbrev"

    # 공백으로 이은 여러 단어 구간은 제목 맨 앞부터 연속될 때만 인정한다.
    # 본문에서 우연히 이웃한 단어를 이어 붙여 범용어·클리셰 필터를 우회할 수 없다.
    for stem in sorted(joined_window_candidates, key=lambda t: (-len(t), t)):
        if (len(stem) < 3 or stem in GENERIC_2CHAR_WORDS or stem in GENERIC_STOP_ABBREV
                or not re.fullmatch(r"[가-힣0-9]{3,8}", stem)
                or len(re.findall(r"[가-힣]", stem)) < 2):
            continue
        digits = re.findall(r"\d+", stem)
        if digits and digits != re.findall(r"\d+", base)[:len(digits)]:
            continue
        if base.startswith(stem) and len(title_word_starts.intersection(range(len(stem)))) >= 2:
            if any(
                any(ws and ws not in _GENERIC_JOIN_STEMS for ws in win_stems)
                or (len(raw_joined) >= 6 and raw_joined in title_word_prefixes)
                for raw_joined, win_stems in joined_window_candidates[stem]
            ):
                return stem, "title_wordstart_abbrev"

    # 5. 여러 실질 단어의 겹침
    if tagged and not EDITION_TAG_RE.fullmatch(tagged.group(1).strip()):
        tag_key = norm_compact(tagged.group(1))
        sub_raw = strip_trailing_hanja_paren(tagged.group(2))
        sub_raw = EDITION_BRACKET_RE.sub(" ", sub_raw)
        sub_words = [norm_compact(w) for w in WORD_SPLIT_RE.split(sub_raw) if norm_compact(w)]
        sub_hits = sorted(stem for stem in _content_title_stems(sub_words) if stem in norm_active)
        if tag_key and tag_key in norm_active and len(sub_hits) >= 2 and set(sub_hits) - _TROPE_STEMS:
            return " ".join(sub_hits), "multi_content_word_overlap"
    else:
        hits = sorted(stem for stem in _content_title_stems(title_words) if stem in norm_active)
        if len(hits) >= 2 and set(hits) - _TROPE_STEMS:
            return " ".join(hits), "multi_content_word_overlap"
    if short_alias:
        return short_alias, "provenance_alias"
    if short_start:
        return short_start, "title_2char_wordstart_abbrev"
    if not channel_check:
        for row in group.rows:
            if lead := web_decoded_lead(row, fields):
                return lead["post_clue"], "t2_web_decoded_alias"

    if len(title_words) >= 2:
        head = _strip_particles(title_words[0])[-1]
        min_head_len = 3 if matched_authors else 4
        if (len(head) >= min_head_len and not head.endswith(("물", "판타지", "로맨스", "웹소설", "장르소설"))
                and head not in GENERIC_STOP_ABBREV | GENERIC_2CHAR_WORDS | GENERIC_ENTITY_NAMES | _TROPE_STEMS | _HEADER_LABELS
                and head not in {"대체역사", "라이트노벨", "스페이스오페라"}
                and surface_spans(ptitle, {head}, particles_only=True)):
            for row in group.rows:
                source = row.get("source_partition")
                trusted = source == "official_platform_snapshot" or (row.get("binding_verified") and source != "hybrid_m3_live_t2_verified")
                if trusted and canonical_official_url(row.get("url")) and work_title_key(row["title"]) == work_title_key(group.title):
                    return head, "title_distinctive_head_word"

    if typo_surface := _t2_title_single_jamo_typo(group, fields, official_catalog=official_catalog):
        return typo_surface, "t2_title_single_jamo_typo"

    # 제목의 드문 꼬리를 독립된 단어로 쓴 경우("…OOO전" -> "OOO전"). 본래 약한 근거이므로
    # 호출자가 `weak_suffix_match`로 표시하고 U2와 주대상 검사 없이는 공개하지 않는다.
    if title_token_df is not None and base not in COMMUNITY_TERMS:
        # 앞의 시리즈 괄호를 빼도 제목이 꼬리보다 길어야 한다. 괄호 표기 파생작의
        # 이름 전체는 그 작품의 축약이 아니다.
        plain = norm_compact(_LEADING_BRACKET_RE.sub("", edition_text(group.title)))
        for tok in sorted(exact_token_set, key=lambda t: (-len(t), t)):
            if (rare_title_suffix(tok, base) and (plain == base or rare_title_suffix(tok, plain))
                    and 0 <= int(title_token_df(tok)) <= RARE_SUFFIX_MAX_DF):
                return tok, "rare_title_suffix_abbrev"

    if not channel_check:
        surface, kind = t2_meta_bridge_surface(group, fields, title_token_df=title_token_df)
        if surface:
            return surface, "t2_meta_bridge:" + kind

    return "", "ungrounded_candidate_surface"


def is_t2_row(row: dict) -> bool:
    return bool(row.get("t2_origin") or row.get("source_partition") == "hybrid_m3_live_t2_verified"
                or row.get("t2_web_decode") or "t2_decode_rank" in row
                or str(row.get("match_type") or "").startswith("t2_"))


def row_official_authors(row) -> list[str]:
    """상품 행의 작가. 가져온 페이지의 표기를 먼저 쓰고, 이어서 스냅샷의 `authors`(v2)·`author`를 쓴다."""
    def read(obj, key):
        return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)

    meta = read(row, "t2_fetched_meta")
    names = [meta.get("fetched_author")] if isinstance(meta, dict) else []
    listed = read(row, "authors")
    if isinstance(listed, str):
        listed = re.split(r"[,/;&·]", listed)
    names.extend(listed if isinstance(listed, (list, tuple)) else ())
    names.append(read(row, "author"))
    out: list[str] = []
    for name in names:
        name = str(name or "").strip()
        if name and name.lower() not in {"null", "none"} and name not in out:
            out.append(name)
    return out


def row_official_meta(row) -> tuple[str, str, list[str]]:
    """상품 자체 페이지나 스냅샷 행의 (첫 작가, 소개글, 태그). 모두 없을 수 있다.
    검색 결과 snippet은 상품 메타데이터가 아니므로 여기서 반환하지 않는다."""
    def read(obj, key):
        return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)

    meta = read(row, "t2_fetched_meta")
    meta = meta if isinstance(meta, dict) else {}
    author = next(iter(row_official_authors(row)), "")
    fetched = "" if meta.get("synopsis_source") == "search_snippet" else meta.get("fetched_synopsis")
    synopsis = str(fetched or read(row, "synopsis") or "").strip()
    tags = meta.get("fetched_tags") or read(row, "tags") or ()
    if not tags:
        raw = read(row, "tags_json")
        if isinstance(raw, str) and raw.strip():
            try:
                tags = json.loads(raw)
            except ValueError:
                tags = ()
    if isinstance(tags, str):
        tags = re.split(r"[,#\s]+", tags)
    return author, synopsis, [str(t).strip() for t in tags if str(t or "").strip()] if isinstance(tags, (list, tuple)) else []


_BRIDGE_FUNCTION_ENDINGS = (
    "다", "고", "며", "서", "면", "니", "까", "게", "지", "요", "죠", "음", "함", "임", "듯", "는", "은", "을", "를",
    "의", "에", "로", "도", "만", "던", "란", "한", "된", "될", "할", "인", "적", "들",
)
_BRIDGE_ROLE_CUE_RE = re.compile(r"주인공|히로인|등장인물|남주|여주|악역|스승|제자")
# 판매처 화면·결제·고객지원 용어. 모든 상품 페이지에 나오므로 작품을 특정하지 못한다.
_SERVICE_TERM_RE = re.compile(
    r"고객\s*센터|결제|환불|구독|약관|회원|로그인|가입|탈퇴|인증|쿠폰|캐시|충전|이용권|대여|소장|정산|문의|안내|공지"
    r"|이벤트|다운로드|설치|업데이트|오류|점검|무료|유료|할인|포인트|앱|어플|서비스|플랫폼|뷰어|알림|구매|미리보기")
# 검색 발췌는 단서와 작품의 관계를 밝힐 때만 둘을 이어 준다.
_BRIDGE_RELATION_RE = re.compile(
    r"줄여서|줄임말|줄인\s*말|약칭|약어|별칭|애칭|(?:이?라고도?|로도?|으로도?)\s*(?:불리|부르|부른|칭)"
    r"|등장\s*인물|주인공|히로인|등장\s*캐릭터|작가|저자")


def _bridge_relation_stated(lead: dict, title: str) -> bool:
    clue, evidence = str(lead.get("post_clue") or ""), str(lead.get("web_evidence") or "")
    if _SERVICE_TERM_RE.search(clue):
        return False
    if _BRIDGE_RELATION_RE.search(evidence):
        return True
    # "<clue>(<title>)" 또는 "<title>(<clue>)"
    key, name = norm_compact(clue), norm_compact(edition_text(title))
    for inner in re.findall(r"[(（\[]([^)）\]]{1,60})[)）\]]", evidence):
        inside = norm_compact(inner)
        if inside and (inside == key or inside == name):
            return True
    return False


def _bridge_proper_nouns(group: CanonicalWorkGroup, fields: dict, rows, title_token_df) -> list[str]:
    """글쓴이가 쓴 이름 가운데 이 상품의 소개글·태그에도 나오는 것.
    여러 제목에 나오는 단어, 장르 명사, 활용된 단어는 이름으로 보지 않는다."""
    if title_token_df is None:
        return []
    base = norm_compact(edition_text(group.title))
    authors = {norm_compact(a) for a in group.authors}
    hits: list[str] = []
    for row in rows:
        _, synopsis, tags = row_official_meta(row)
        if NESTED_FICTION_RE.search(synopsis):
            continue
        reference = synopsis + "\n" + " ".join(tags)
        if len(norm_compact(reference)) < 6:
            continue
        for channel in ("title", "body"):
            for word in WORD_SPLIT_RE.split((fields.get(channel) or "").lower()):
                for form in _strip_particles(norm_compact(word))[-1:]:
                    if (not re.fullmatch(r"[가-힣]{3,8}", form) or form in base or form in authors or form in hits
                            or _SERVICE_TERM_RE.search(form)
                            or form.endswith(_BRIDGE_FUNCTION_ENDINGS)
                            or form in SUFFIX_ALIAS_BLOCKLIST | GENERIC_STOP_ABBREV | GENERIC_ENTITY_NAMES
                            | COMMUNITY_TERMS | _TROPE_STEMS | _HEADER_LABELS | GALLERY_ROLES):
                        continue
                    if not surface_spans(reference, {form}, particles_only=True):
                        continue
                    if 0 <= int(title_token_df(form)) <= RARE_SUFFIX_MAX_DF:
                        hits.append(form)
    return hits


def t2_meta_bridge_surface(group: CanonicalWorkGroup, fields: dict, *, title_token_df=None) -> tuple[str, str]:
    """T2가 찾은 상품에 대한 글의 근거. fetch·검색이 실제로 반환한 내용에서 읽는다.

    페이지·U2·주대상 검사를 받을 수 있도록 후보를 살려 두기만 한다. 작중작 단서가 붙은 후보는
    절대 이어 주지 않으므로 그런 글은 계속 작중작 가드가 판정한다."""
    rows = [r for r in group.rows if is_t2_row(r)]
    # 주 발췌든 보조 발췌든 단서를 작품 속 이야기로 설명하면 연결을 거부한다.
    if not rows or any(nested_fiction_lead(lead) for r in group.rows
                       for lead in (r.get("t2_web_decode"), *(r.get("t2_bridge_leads") or ()))):
        return "", ""
    authored = "\n".join(fields.get(ch) or "" for ch in ("title", "body"))
    if len(norm_compact(authored)) < 2:
        return "", ""

    # (c) 서로 독립된 검색 결과나 상품 자체 페이지 결과가 같은 단서를 이 작품으로 해석했다.
    for row in rows:
        url = canonical_official_url(row.get("url"))
        sources: dict[str, dict] = {}
        texts: set[str] = set()
        own = None
        for lead in row.get("t2_bridge_leads") or ():
            if not isinstance(lead, dict) or NESTED_FICTION_RE.search(str(lead.get("web_evidence") or "")):
                continue
            if not _bridge_relation_stated(lead, row.get("title") or "") or not web_decoded_lead({**row, "t2_web_decode": lead}, fields):
                continue
            raw = str(lead.get("source_url") or "")
            page, text = source_identity(raw), norm_compact(lead.get("web_evidence"))
            if not page or page in sources or text in texts:
                continue  # 같은 페이지의 다른 링크이거나 다른 곳에 전재된 같은 글
            sources[page] = lead
            texts.add(text)
            if url and canonical_official_url(raw) == url:
                own = lead
        if own or len(sources) >= 2:
            return str((own or next(iter(sources.values())))["post_clue"]), "multi_snippet_decode"

    nouns = _bridge_proper_nouns(group, fields, rows, title_token_df)
    # (b) 글이 가져온 작가 이름을 언급하고, 이 작품을 가리키는 표현도 함께 썼다.
    excluded = GENERIC_STOP_ABBREV | GENERIC_2CHAR_WORDS | GENERIC_ENTITY_NAMES | GALLERY_ROLES
    writers = {norm_compact(a) for a in group.authors}
    writers.update(norm_compact(a) for r in rows for a in row_official_authors(r))
    writers = {w for w in writers if len(w) >= 3 and w not in excluded}
    if writers and (named := surface_spans(authored, writers)):
        title_words = [norm_compact(w) for w in WORD_SPLIT_RE.split(edition_text(group.title)) if norm_compact(w)]
        stems = {s for s in _content_title_stems(title_words)
                 if len(s) >= 2 and s not in excluded | _TROPE_STEMS | _HEADER_LABELS | writers | SUFFIX_ALIAS_BLOCKLIST}
        if surface_spans(authored, stems) or nouns:
            return named[0][2], "author_context"

    # (d) 가져온 소개글·태그와 겹치는 이름. 두 개이거나, 소개글에서 역할이 밝혀진 하나여야 한다.
    if len(nouns) >= 2:
        return ", ".join(nouns[:3]), "synopsis_entity"
    if nouns:
        reference = "\n".join(row_official_meta(r)[1] for r in rows)
        for match in re.finditer(re.escape(nouns[0]), reference):
            if _BRIDGE_ROLE_CUE_RE.search(reference[max(0, match.start() - 14):match.end() + 14]):
                return nouns[0], "synopsis_entity"
    return "", ""


def _author_answer_names_work(group, fields):
    for answer in (fields.get("author_title_answer") or "").splitlines():
        if official_urls_in_text(answer) & candidate_product_urls(group):
            return True
        if not 2 <= len(norm_compact(answer)) <= 80:
            continue
        surface, reason = _grounded_surface(group, {"title": answer}, channel_check=True)
        if (reason in {"exact_base_title", "exact_2char_title_token", "provenance_alias",
                       "title_wordstart_abbrev", "title_intraword_abbrev", "parody_full_subtitle_in_post"}
                and norm_compact(surface) in _strip_particles(norm_compact(answer))):
            return True
    return False


def _post_scope(
    chosen: CanonicalWorkGroup,
    fields: Dict[str, str],
    quote: dict,
    *,
    title_token_df=None,
    official_catalog=None,
) -> tuple[str, bool]:
    authored = "\n".join(fields.get(ch) or "" for ch in ("title", "body"))
    if re.search(r"(?:장르|트롭|[가-힣]+물)(?:은|는|을)?\s*무슨\s*맛으로\s*봄", authored):
        return "comment_only_non_title_request", False
    recommendation = RECOMMENDATION_REQUEST_RE.search(authored)
    if recommendation:
        if re.search(r"(?:비슷한|유사한|같은|하는|다른)\s*(?:소설|작품)", authored):
            return "recommendation_request_not_single_work", False
        names = {norm_compact(edition_text(chosen.title))}
        names.update(norm_compact(part) for row in chosen.rows if row.get("binding_verified")
                     for alias in row.get("aliases") or () for part in re.split(r"[,/]+", alias))
        if not any(surface_spans(fields.get(ch) or "", names - GENERIC_2CHAR_WORDS) for ch in ("title", "body")):
            return "recommendation_request_not_single_work", False
    if not fields.get("comments"):
        return "", False
    in_comment = (quote.get("source") == "comments"
                  or _grounded_surface(chosen, {"title": fields["comments"]}, channel_check=True)[0])
    if in_comment and not _grounded_surface(
            chosen, {**fields, "comments": ""}, channel_check=True,
            title_token_df=title_token_df, official_catalog=official_catalog)[0]:
        if not recommendation and not GENRE_FRAME_RE.search(authored) and _verified_author_surface(chosen, fields)[0]:
            return "", False
        if recommendation or GENRE_FRAME_RE.search(authored) or not (
                _single_title_request(authored) or _comment_identifies_subject(chosen, fields)
                or _author_answer_names_work(chosen, fields)):
            return "comment_only_non_title_request", True
        return "", True
    return "", False


def evaluate_hybrid_decision(
    post_id: str,
    fields: Dict[str, str],
    raw_candidates: List[Dict[str, Any]],
    *,
    llm_assessment: Optional[Dict[str, Any]],
    has_image: bool = False,
    require_verified_url: bool = True,
    title_token_df=None,
    official_catalog=None,
) -> Tuple[Dict[str, Any], List[CanonicalWorkGroup], Optional[CanonicalWorkGroup]]:
    """T1 결과와 결정론적 가드를 평가하고 promotion_gate.py를 거쳐 투영한다."""
    groups, total_conflicts = group_canonical_works(raw_candidates, post_id, post_fields=fields)
    post_hash = digest_json({f: fields.get(f, "") for f in FIELDS})

    selected_group: Optional[CanonicalWorkGroup] = None
    focus_group: Optional[CanonicalWorkGroup] = groups[0] if groups else None
    selected_role = "unknown"
    selected_reason = "no_candidates"
    disputed_url = ""
    quote_span: Optional[Dict[str, Any]] = None
    observations_out: list[dict] = []
    support_ids: tuple[str, ...] = ()
    scope_kind = "unknown"
    media_class = "novel_work"
    primary_status = "missing"
    surf_reason = ""
    grounded_surface = ""
    comment_only = False
    headline_rivals, authored_binding = [], False

    if _webtoon_ocr_guard(fields):
        selected_role = "contextual_mention"
        selected_reason = "webtoon_ocr_platform_guard"
        scope_kind = "context_only"
        media_class = "other_media"
    elif _bait_troll_guard(fields):
        selected_role = "real_community"
        selected_reason = "bait_troll_political_ocr_guard"
        scope_kind = "context_only"
    elif llm_assessment:
        selected_role = str(llm_assessment.get("role") or "unknown")
        selected_reason = str(llm_assessment.get("reason") or "llm_assessment")
        cid = str(llm_assessment.get("selected_cid") or "none")
        chosen = next((g for g in groups if g.cid == cid), None) if cid != "none" else None

        if llm_assessment.get("is_other_media_or_adaptation"):
            selected_reason = "llm_other_media_or_adaptation"
            scope_kind = "context_only"
            media_class = "other_media"
        elif llm_assessment.get("is_multi_work_or_comparison"):
            selected_reason = "llm_multi_work_or_comparison"
            scope_kind = "context_only"
            primary_status = "multiple"
        elif llm_assessment.get("is_author_new_or_other_work"):
            selected_reason = "llm_author_new_or_other_work"
            scope_kind = "context_only"
        elif selected_role in NEGATIVE_ROLES:
            scope_kind = "context_only"
        elif (
            chosen is not None
            and selected_role == "primary_work"
            and llm_assessment.get("primary_work_count") == "single"
            and bool(llm_assessment.get("title_identity_verified"))
        ):
            focus_group = chosen
            qspan = verify_quote_span(fields, str(llm_assessment.get("source") or ""), str(llm_assessment.get("quote") or ""))
            quote_span = qspan
            headline_rivals, authored_binding, comment_hijack = _headline_evidence(chosen, groups, fields)
            answer_url = direct_comment_answer_url(fields)
            if not qspan["grounded"]:
                selected_reason = f"quote_ungrounded:{qspan['match_kind']}"
            elif comment_hijack:
                selected_reason = "author_title_other_official_work"
                scope_kind = "context_only"
            elif answer_url and answer_url not in candidate_product_urls(chosen) and not authored_binding:
                selected_reason = "question_conflicts_with_official_link"
                disputed_url = answer_url
            elif (qspan["source"] == "comments" and re.search(r"[?？]", qspan["raw_quote"])
                  and len(links := official_urls_in_text(fields.get("comments") or "")) == 1
                  and links.isdisjoint(chosen.verified_urls + chosen.unverified_urls)):
                selected_reason = "question_conflicts_with_official_link"
                disputed_url = next(iter(links))
            elif (qspan["source"] == "comments"
                  and any(qspan["raw_quote"] in line and re.search(r"(?:말하|뜻하)(?:는거|신거)(?:면|라면)", line.replace(" ", ""))
                          for line in fields["comments"].splitlines())
                  and norm_compact(edition_text(chosen.title)) not in norm_compact(qspan["raw_quote"])
                  and not official_urls_in_text(qspan["raw_quote"]).intersection(candidate_product_urls(chosen))
                  and not _grounded_surface(chosen, {**fields, "comments": ""}, channel_check=True,
                                            title_token_df=title_token_df, official_catalog=official_catalog)[0]
                  and not _comment_answer_names_work(chosen, fields, qspan)):
                selected_reason = "conditional_comment_without_work_anchor"
            elif _comparison_simile_guard(chosen, fields):
                selected_reason = "comparison_simile_with_other_ocr"
                scope_kind = "context_only"
            elif _author_new_work_guard(chosen, fields):
                selected_reason = "author_new_work_surface_guard"
                scope_kind = "context_only"
            elif _episode_tag_mismatch(fields.get("title") or "", chosen):
                selected_reason = "headline_episode_work_tag_mismatch"
                scope_kind = "context_only"
            elif _fanfic_bracket_mismatch(chosen, fields):
                selected_reason = "fanfic_bracket_mismatch"
                scope_kind = "context_only"
            else:
                grounded_surface, sreason = _grounded_surface(
                    chosen, fields, title_token_df=title_token_df, official_catalog=official_catalog
                )
                ok_surf = bool(grounded_surface)
                if not ok_surf and qspan["source"] == "comments" and _grounded_surface(
                        chosen, {"title": fields.get("comments", "")}, channel_check=True)[0]:
                    author_surface, author_reason = _verified_author_surface(chosen, fields)
                    if author_surface:
                        grounded_surface, sreason, ok_surf = author_surface, author_reason, True
                if not ok_surf and (_comment_answer_names_work(chosen, fields, qspan) or _author_answer_names_work(chosen, fields)):
                    grounded_surface = chosen.title
                    ok_surf, sreason = True, "confirmed_comment_title"
                if not ok_surf and _comment_identifies_subject(chosen, fields):
                    grounded_surface = chosen.title
                    ok_surf, sreason = True, "confirmed_comment_title"
                character_clues = {norm_compact(r["t2_character_clue"]) for r in chosen.rows if r.get("t2_character_clue")}
                if ok_surf and character_clues:
                    independent = replace(chosen, characters=tuple(c for c in chosen.characters if norm_compact(c) not in character_clues),
                                          aliases=tuple(a for a in chosen.aliases if norm_compact(a) not in character_clues))
                    grounded_surface, sreason = _grounded_surface(
                        independent, fields, title_token_df=title_token_df, official_catalog=official_catalog
                    )
                    ok_surf = bool(grounded_surface)
                    # 등장인물 표기가 우연히 작품 축약과 같을 수 있다.
                    # 검색에 쓴 단서 자체를 빼도 근거가 남는지 확인한다.
                    work_title = norm_compact(edition_text(chosen.title))
                    distinct_full_title = sreason == "exact_base_title" and not any(work_title in c for c in character_clues)
                    if ok_surf and not distinct_full_title and sreason not in {"url_text_in_post", "direct_url_in_post"}:
                        names = ["\\s*".join(map(re.escape, c)) for c in character_clues if c]
                        if names:
                            mask = re.compile("(?:" + "|".join(names) + ")", re.I)
                            separate_fields = {key: mask.sub(" ", value or "") if isinstance(value, str) or not value
                                               else value for key, value in fields.items()}
                            grounded_surface, sreason = _grounded_surface(
                                independent, separate_fields, title_token_df=title_token_df, official_catalog=official_catalog
                            )
                            ok_surf = bool(grounded_surface)
                    if not ok_surf:
                        sreason = "character_lookup_without_independent_surface"
                surf_reason = sreason
                conflict, comment_only = _post_scope(
                    chosen, fields, qspan, title_token_df=title_token_df, official_catalog=official_catalog
                )
                comment_only = comment_only or bool(answer_url and answer_url in candidate_product_urls(chosen))
                if conflict:
                    selected_reason = conflict
                    scope_kind = "context_only"
                elif not ok_surf:
                    selected_reason = sreason
                else:
                    obs_id = digest_json([post_id, qspan["source"], qspan["byte_start"], qspan["byte_end"], qspan["raw_quote"]])
                    observations_out = [
                        {
                            "id": obs_id,
                            "source_kind": qspan["source"],
                            "source_hash": digest_json(fields.get(qspan["source"], "")),
                            "byte_start": qspan["byte_start"],
                            "byte_end": qspan["byte_end"],
                            "quote": qspan["raw_quote"],
                            "match_kind": qspan["match_kind"],
                        }
                    ]
                    support_ids = (obs_id,)
                    selected_group = chosen
                    scope_kind = "current_work"
                    primary_status = "unique"

    bound_url = ""
    exists = False
    if selected_group is not None:
        if selected_group.binding_conflicts > 0 or total_conflicts > 0:
            selected_group = None
            selected_reason = "active_binding_conflict"
            scope_kind = "unknown"
            primary_status = "missing"
        else:
            bound_url = _best_verified_url(selected_group)
            if any(r.get("source_partition") == "official_platform_snapshot" for r in selected_group.rows):
                cited = official_urls_in_text("\n".join(fields.get(f) or "" for f in FIELDS))
                if len(cited) == 1 and cited.issubset(selected_group.verified_urls):
                    bound_url = next(iter(cited))
            exists = selected_group.work_existence == "verified"
            if not bound_url and require_verified_url:
                selected_group = None
                selected_reason = "existence_unverified"
                scope_kind = "unknown"
                primary_status = "missing"
    elif focus_group is not None:
        exists = focus_group.work_existence == "verified"
        bound_url = _best_verified_url(focus_group)

    evidence: list[gate.EvidenceRecord] = [
        gate.EvidenceRecord(kind="candidate_preservation", candidate_title=g.title, source_path_or_snippet=g.group_key)
        for g in groups
    ]
    if selected_group is not None:
        if bound_url:
            evidence.append(
                gate.EvidenceRecord(
                    kind="catalog_bound_detail",
                    candidate_title=selected_group.title,
                    candidate_url=bound_url,
                    source_path_or_snippet=bound_url,
                    title_url_match=True,
                    reason_code="official_detail_url",
                )
            )
        for oid in support_ids:
            evidence.append(
                gate.EvidenceRecord(
                    kind="post_role_span",
                    candidate_title=selected_group.title,
                    source_path_or_snippet=oid,
                    reason_code="post_role_bridge",
                    supports_publish=True,
                )
            )
    elif focus_group is not None and exists and bound_url:
        evidence.append(
            gate.EvidenceRecord(
                kind="catalog_bound_detail",
                candidate_title=focus_group.title,
                candidate_url=bound_url,
                source_path_or_snippet=bound_url,
                title_url_match=True,
                reason_code="official_detail_url",
            )
        )

    edition_pub = None
    if selected_group is not None and gate.edition_markers_in_text(selected_group.title):
        sources = (
            ("post_title", fields["title"]),
            ("post_body", fields["body"]),
            *(("comment", line) for line in fields["comments"].splitlines()),
        )
        relation = gate.edition_current_relation_from_sources(sources, selected_group.title)
        edition_pub = gate.EditionPublicationState(
            source_checked=True,
            current_relation=relation,
            competing_variant_titles=tuple(g.title for g in groups if g.cid != selected_group.cid),
            explicit_edition_markers=relation.markers if relation.status == "affirmed" else (),
        )

    state = gate.GroundingState(
        post_id=int(post_id) if str(post_id).isdigit() else None,
        candidate_title=selected_group.title if selected_group else (focus_group.title if focus_group else ""),
        candidate_url=bound_url if (selected_group is not None or (focus_group and exists and bound_url)) else "",
        source=VERSION,
        official_title_exists=exists,
        row_discusses_work_as_work=bool(selected_group is not None),
        title_resolution_state="resolved" if selected_group is not None else "unresolved_matchable",
        work_resolution="resolved" if selected_group is not None else "unresolved",
        scope=gate.ScopeState(scope_kind=scope_kind, direct_bridge_sources=support_ids),
        candidate_inventory_count=len(groups),
        edition_publication=edition_pub,
        semantic_publication=gate.SemanticPublicationState(
            evidence_status="conflict" if total_conflicts else ("sufficient" if selected_group is not None else "insufficient"),
            media_domain_class=media_class,
            primary_work_status=primary_status,
        ),
    )

    contract = gate.evaluate_publish_contract(state, evidence)
    identity_out = gate.apply_publish_contract({}, contract)
    public = identity_out.get("novel_identity") or {}
    decision = identity_out["promotion_decision"]

    noise = (
        not has_image
        and not groups
        and bool(NOISE_TITLE_RE.search(fields["title"].strip()))
        and not READING_CUE_RE.search(fields["body"])
    )
    if selected_group is not None and decision["publish_allowed"]:
        tier = "T1"
    elif noise:
        tier = "T0"
    elif scope_kind == "context_only":
        tier = "T1"
    else:
        tier = "T2"

    decision_dict = {
        "status": decision["status"],
        "title": public.get("official_title"),
        "url": public.get("heretic_url"),
        "tier": tier,
        "early_noise": bool(noise),
        "needs_t2_discovery": not groups and not noise,
        "role": selected_role,
        "role_reason": selected_reason,
        "surface_grounding_reason": surf_reason,
        "comment_only_grounding": comment_only,
        "author_headline_competitors": headline_rivals,
        "authored_product_grounding": authored_binding,
        "quote_span": quote_span,
        "disputed_url": disputed_url,
        "canonical_group_count": len(groups),
        "selected_cid": selected_group.cid if selected_group else None,
        "bypassed_gate": decision["bypassed_gate"],
        "binding_conflicts": total_conflicts,
        "fingerprint": identity_out["publish_contract_input_fingerprint"],
        "contract_identity": identity_out,
        "post_input_hash": post_hash,
        "observations": observations_out,
        "reasons": decision["reason_codes"],
    }
    if selected_group is not None:
        if comment_only and any(re.search(_INITIAL_TITLE_REQUEST, fields.get(ch) or "") for ch in ("title", "body", "comments")):
            decision_dict["comment_title_initials_request"] = True
        rows = selected_group.rows
        verified = [r for r in rows if r.get("binding_verified") and canonical_official_url(r.get("url"))]
        for key in ("authors", "characters", "aliases"):
            names = {part.strip() for r in verified for item in r.get(key) or ()
                     for part in (re.split(r"[,/]+", str(item)) if key == "aliases" else [str(item or "")])
                     if part.strip().lower() not in {"", "null", "none"}}
            decision_dict[key] = sorted(n for n in names if key == "authors" or norm_compact(n) not in GALLERY_ROLES)
        decision_dict["matched_surface"] = grounded_surface
        if surf_reason == "rare_title_suffix_abbrev":
            decision_dict["weak_suffix_match"] = True
        elif surf_reason.startswith("t2_meta_bridge:"):
            decision_dict["t2_meta_bridge"] = surf_reason.split(":", 1)[1]
        supporting = [lead for r in rows for lead in (r.get("t2_bridge_leads") or ()) if isinstance(lead, dict)]
        if supporting:
            decision_dict["t2_bridge_leads"] = supporting[:6]
        lead = next((lead for r in rows if (lead := web_decoded_lead(r, fields))), None)
        if lead:
            decision_dict["t2_web_decode"] = lead
        similar = sorted({t for r in rows for t in r.get("t2_similar_title_rivals", ())})
        if similar:
            decision_dict["t2_similar_title_rivals"] = similar
        decision_dict["product_characters"] = sorted({norm_compact(c) for r in verified
                                                     if canonical_official_url(r["url"]) == bound_url
                                                     for c in r.get("characters") or () if len(norm_compact(c)) >= 2})
        if decision_dict["status"] == "publish":
            decision_dict["author_quote_matches"] = _author_quote_matches(selected_group, fields)
            decision_dict["other_grounded_work_mentions"] = _other_grounded_work_mentions(
                groups, selected_group, fields, grounded_surface)
        # L1이 독립적으로 근거를 확인한 결속에는 L2가 검증기 트리거를 더하지 않는다.
        local_rows = [r for r in verified if canonical_official_url(r["url"]) == bound_url
                      and r.get("source_partition") not in {"official_platform_snapshot", "hybrid_m3_live_t2_verified"}
                      and not str(r.get("match_type") or "").startswith("t2_")]
        local_evidence = False
        if local_rows:
            decision_dict["product_aliases"] = sorted({
                norm_compact(part) for r in local_rows for a in r.get("aliases") or ()
                for part in re.split(r"[,/]", a) if part.strip()
            })
            decision_dict["sanitized_foreign_authors"] = sorted({
                a for r in local_rows for a in r.get("sanitized_foreign_authors") or () if a
            })
            decision_dict["l1_authors"] = sorted({a for r in local_rows for a in r.get("authors") or () if a})
            counts = [r["l1_post_count"] for r in local_rows if isinstance(r.get("l1_post_count"), int)]
            if counts:
                decision_dict["l1_post_count"] = max(counts)
            rivals = {str(v.get("title") or ""): v for r in local_rows for v in r.get("series_subtitle_rivals") or ()
                      if isinstance(v, dict) and v.get("title")}
            if rivals:
                decision_dict["l1_series_subtitle_rivals"] = [
                    {"title": t, "authors": [str(a) for a in rivals[t].get("authors") or ()]} for t in sorted(rivals)]
            decision_dict["l1_abbreviation_surfaces"] = sorted({
                r["matched_surface"] for r in local_rows
                if r.get("matched_surface") and r.get("match_type") in {"title_abbrev", "alias_abbrev"}
            })
            local_group = replace(selected_group, rows=tuple(local_rows), verified_urls=(bound_url,),
                                  aliases=tuple(a for r in local_rows for a in r.get("aliases") or ()),
                                  authors=tuple(a for r in local_rows for a in r.get("authors") or ()),
                                  characters=tuple(c for r in local_rows for c in r.get("characters") or ()))
            local_evidence, local_reason = candidate_surface_or_entity_grounded(
                local_group, fields, title_token_df=title_token_df, official_catalog=official_catalog
            )
            if local_evidence and local_reason == "rare_title_suffix_abbrev":
                # 로컬 행은 약한 꼬리 표기로만 연결됐다. L1 직접 공개로 처리하지 않는다.
                decision_dict["weak_suffix_match"] = True
        decision_dict["l1_binding_grounded"] = local_evidence
        decision_dict["l1_observed_alias_forms"] = sorted(set().union(*(observed_l1_alias_forms(r) for r in rows)))
        decision_dict["snapshot_match_types"] = [] if local_evidence else sorted({str(r.get("match_type") or "official_platform_snapshot")
                                                        for r in rows if r.get("source_partition") == "official_platform_snapshot"})
        decision_dict["character_lookup"] = any(r.get("t2_character_clue") for r in rows)
        competitors = {t for r in rows for t in r.get("competing_same_clue_titles", ())
                       if work_title_key(t) not in {work_title_key(g.title) for g in groups[:MAX_T1_CANDIDATES]}}
        shared_by_clue = selected_group.ambiguous_shared_aliases
        observed = {key for ch in FIELDS for _, _, key in surface_spans(fields.get(ch) or "", shared_by_clue)}
        shared_titles = {label for key in observed for label in shared_by_clue.get(key, ())}
        decision_dict["shared_alias_labels"] = sorted(shared_titles)
        decision_dict["shared_alias_labels_by_surface"] = {k: shared_by_clue[k] for k in sorted(observed)}
        decision_dict["ambiguous_shared_alias"] = bool(shared_titles)
        decision_dict["short_generic_title"] = selected_group.short_generic_title
        decision_dict["competing_same_clue_titles"] = sorted(competitors.union(shared_titles, similar))
    return decision_dict, groups, selected_group
