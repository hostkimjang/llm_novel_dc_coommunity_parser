"""색인을 갖춘 읽기 전용 접근 계층. 독립적으로 수집한 공식 플랫폼 스냅샷을 조회한다."""

from __future__ import annotations

from contextlib import contextmanager
from itertools import islice
import json
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any

from ..domain.title_integrity import parse_title_integrity_parts
from .metadata_gate import is_series_modification_source, sequential_registration
from .catalog import (
    DERIVATIVE_RIVAL, GENERIC_2CHAR_WORDS, GENERIC_ENTITY_NAMES, GENERIC_STOP_ABBREV,
    PARTICLE_SUFFIX_RE, _strip_particles, author_credits, author_title_lines, canonical_official_url, digest_json,
    edition_text, norm_compact, official_urls_in_text, shared_alias_review_basis, surface_spans,
)
from .metadata_gate import (
    GENERIC_SITE_HEADERS, PAGE_FAILURE_RE, PLATFORM_MENTION_RE, clean_official_display_title,
    clean_platform_title, headline_platform_preference,
)

PLATFORMS = ("novelpia", "munpia", "naver_series", "kakaopage", "joara")
_PLATFORM_ORDER = "CASE platform " + " ".join(
    f"WHEN '{name}' THEN {index}" for index, name in enumerate(PLATFORMS)
) + " ELSE 5 END"
_STOP = GENERIC_2CHAR_WORDS | GENERIC_ENTITY_NAMES | GENERIC_STOP_ABBREV | {
    "웹소설", "작품명", "작가명", "추천작", "추천좀", "알려주세요", "어떻게", "그런데",
    "읽었는데", "재밌음", "이거", "저거", "이건", "저건", "오늘", "그냥", "진짜",
    "이렇게", "그래도", "있는데", "있는", "없는", "있는지", "사람들", "이야기를",
    "소설인가요", "판타지소설", "무협소설", "아카데미물", "현대판타지", "장르소설",
    "작가연재", "조회", "내서재", "주인공이", "연재중", "웹툰", "dcinside", "official",
    "connecting", "hearts", "app", "https", "http", "www",
} | {norm_compact(x) for x in GENERIC_SITE_HEADERS}
_BANNERS = {norm_compact(x) for x in GENERIC_SITE_HEADERS | {
    "조아라", "로그인", "회원가입", "작품 소개", "작품 상세", "페이지를 찾을 수 없습니다",
    "페이지 오류", "로그인 필요", "접근 권한", "성인 인증", "상품 안내", "서비스 안내",
}}
_WORDS = re.compile(r"[가-힣A-Za-z0-9]+")
_QUOTED = re.compile(r"""《([^》\n]{4,150})》|「([^」\n]{4,150})」|『([^』\n]{4,150})』|"([^"\n]{4,150})"|'([^'\n]{4,150})'""")
_HEADER = re.compile(r"^(?:작품명|제목)\s*[:：]\s*")
_AUTHOR_MARK = re.compile(r"\s+작가(?:명\s*(?:[:：]\s*)?|\s*[:：]\s*)")
_OCR_MENU = re.compile(r"^.{0,90}(?:내서재|작가연재|자유연재|정식연재)\s+")
_TITLE_PREFIX = re.compile(r"^(?:노벨피아\s*[-|]\s*웹소설로\s*꿈꾸는\s*세상!?\s*[-|]\s*)")
_GENRE_SUFFIX = re.compile(r"\s+[-|]\s*(?:(?:현대\s*)?판타지|로맨스(?:\s*판타지)?|무협|라이트\s*노벨|BL)\s*웹소설\s*$", re.I)
_PARTICLE = re.compile(r"(?<=[가-힣])(?:에서는|으로는|에서|으로|에게|에는|처럼|부터|까지|은|는|이|가|을|를|의|도|와|과)$")
_CUE_STOP = _STOP | set(
    "로판 현판 판소 겜판 라노벨 라이트노벨 무협물 판타지물 로맨스물 장르물 스포츠 "
    "퓨전 퓨전판타지 대체역사 아포칼립스 패러디 팬픽 bl gl ts sf 공포 추리 미스터리 "
    "정통판타지 로맨스판타지 현대물 일상물 자유연재 먼치킨 피폐물 "
    "질문 질문좀 궁금 궁금한게 혹시 지금 요즘 다들 님들 장붕이 장붕이들 이게 그게 그거 저게 "
    "이거뭐임 이게뭐임 실화냐 개추 가능한가 뭐임 뭔가 뭐지 어떻게생각함".split()
)
_CHAT_CUE = re.compile(r"^(?:[ㅋㅎㅠㅜㄷㅇ]+|무슨|어떤|뭔가요|알려(?:줘|주세요)|추천(?:해줘|좀)|궁금(?:한데|합니다))$")
_ABBREVIATION = re.compile(r"[가-힣]{3,8}")
_PREFIX_WORDS = re.compile(r"[가-힣ㄱ-ㅎㅏ-ㅣA-Za-z0-9]+")
_DF_LEAD_BRACKET_RE = re.compile(r"^(?:\s*\[[^\]]+\]\s*)+")
_DF_WORD_RE = re.compile(r"[가-힣a-z0-9]+")
_DF_DECORATED_RE = re.compile(r"[\[\(（\-|·–—]")
_MATCH_ORDER = {kind: rank for rank, kind in enumerate((
    "official_snapshot_url", "official_snapshot_exact_title", "official_snapshot_author_abbrev",
    "official_snapshot_prefix", "official_snapshot_fts",
))}


def clean_snapshot_title(title: str, url: str) -> str:
    """앞의 작품 태그는 남기고 사이트 장식만 지운다."""
    value = _TITLE_PREFIX.sub("", str(title or "").strip())
    value = _GENRE_SUFFIX.sub("", clean_platform_title(value, url))
    # [단행본] 같은 형식 표지는 기본 제목이 같은 실제 상품 둘을 구별한다.
    parts = parse_title_integrity_parts(value)
    if parts.suffix_identity_components:
        value = " ".join((*parts.identity_component_displays, clean_official_display_title(parts.base_display),
                          *parts.suffix_identity_component_displays))
    else:
        value = clean_official_display_title(value)
    key = norm_compact(value)
    if (len(key) < 2 or key.isdecimal() or re.fullmatch(r"\d{4}년", key)
            or key in _BANNERS or PAGE_FAILURE_RE.fullmatch(value)):
        return ""
    return value


def _terms(text: str) -> list[str]:
    terms = []
    for raw in _WORDS.findall(text.casefold()):
        if len(raw) < 2 or raw.isdecimal() or raw in _STOP:
            continue
        stem = _PARTICLE.sub("", raw) if len(raw) >= 3 else raw
        if len(stem) >= 2 and stem not in _STOP and stem not in terms:
            terms.append(stem)
    return terms


def _phrases(channels: dict[str, str]):
    """임의의 부분 문자열보다 명시적 인용과 정확한 줄 경계를 우선한다."""
    seen = set()
    for name in ("title", "ocr", "body", "comments"):
        for line in channels[name].splitlines():
            line = line.strip()
            quoted = [m.group(m.lastindex) for m in _QUOTED.finditer(line)]
            header = _HEADER.sub("", line)
            if name == "ocr":
                header = _AUTHOR_MARK.split(header, maxsplit=1)[0]
                if _OCR_MENU.match(header):
                    quoted.append(_OCR_MENU.sub("", header, count=1))
            for value in (*quoted, header):
                if len(value) > 150:
                    continue
                key = norm_compact(value)
                if len(key) >= 4 and key not in seen and key not in _STOP:
                    seen.add(key)
                    yield value


def _cue_forms(word: str) -> list[str]:
    forms = _strip_particles(word)
    if any(form in _CUE_STOP or _CHAT_CUE.fullmatch(form) for form in forms):
        return []
    return [form for form in forms if len(form) >= 2 and not form.isdecimal()]


def _abbreviates(token: str, words: list[str]) -> bool:
    if len(words) < 2 or token[0] != words[0][0] or any(token in w for w in words):
        return False
    # 첫 음절은 고정한다. 앞 단어에 같은 음절이 있더라도
    # 뒤 음절 가운데 적어도 하나는 다른 단어의 첫 글자여야 한다.
    compact = "".join(words)
    start = len(words[0])
    for word in words[1:]:
        for offset in range(1, len(token)):
            if token[offset] == word[0]:
                before, after = iter(compact[1:start]), iter(compact[start + 1:])
                if all(ch in before for ch in token[1:offset]) and all(ch in after for ch in token[offset + 1:]):
                    return True
        start += len(word)
    return False


def _prefix_keys(channels: dict[str, str]):
    headers = [channels["title"]]
    for line in channels["ocr"].splitlines():
        line = line.strip()
        if _HEADER.match(line):
            headers.append(_AUTHOR_MARK.split(_HEADER.sub("", line), maxsplit=1)[0])
    seen = set()
    for header in headers:
        matches = list(islice(_PREFIX_WORDS.finditer(header), 6))
        words = [m[0].casefold() for m in matches]
        if not words or not _cue_forms(words[0]):
            continue
        first = words[0]
        for start in range(len(words)):
            if not words[start].startswith(first):
                continue
            for end in range(start + 1, min(start + 3, len(words)) + 1):
                for last in _strip_particles(words[end - 1]):
                    key = "".join(words[start:end - 1]) + last
                    first_only = end == start + 1 and words[start] == first
                    if len(key) >= 4 and (key.startswith(first) or first_only) and key not in seen:
                        seen.add(key)
                        yield key, header[matches[start].start():matches[end - 1].start() + len(last)]


def _record(row: sqlite3.Row, match_type: str, score: float, surface: str) -> dict[str, Any]:
    url = row["canonical_url"]
    columns = row.keys()
    tags = json.loads(row["tags_json"] or "[]") if "tags_json" in columns else []
    return {
        "title": row["title"], "url": url,
        "work_id": "offp:" + digest_json([row["edition_norm"] or row["normalized_title"]])[:12],
        "edition_id": "offpe:" + digest_json([url])[:12],
        "source_id": f"offp:{row['platform']}:{row['product_id']}",
        "source_hash": row["source_sha256"], "source_kind": "official_platform_snapshot",
        "source_partition": "official_platform_snapshot", "platform": row["platform"],
        "product_id": row["product_id"], "binding_verified": True,
        "authors": json.loads(row["authors_json"]), "characters": [], "aliases": [],
        "tags": tuple(tags),
        **{key: (row[key] or "") if key in columns else ""
           for key in ("synopsis", "age_grade", "category", "finish_state")},
        **{key: row[key] if key in columns else None for key in ("views", "chapter_count", "first_published_at")},
        **({"first_published_source": row["first_published_source"]} if "first_published_source" in columns else {}),
        "score": score, "match_type": match_type, "matched_surface": surface,
    }


class OfficialPlatformCatalog:
    """호출 스레드마다 SQLite reader를 하나씩 둔다. close()는 진행 중인 조회를 기다린다."""

    def __init__(self, db_path: Path | str) -> None:
        self._uri = Path(db_path).resolve(strict=True).as_uri() + "?mode=ro"
        self._local = threading.local()
        self._condition = threading.Condition()
        self._connections: list[sqlite3.Connection] = []
        self._active = 0
        self._closed = False
        self._tagged_titles = None
        self._df_lock = threading.Lock()
        self._title_df_cache: tuple[dict[str, int], int] | None = None
        self._registration_order: dict[str, tuple[list[int], list[str]]] = {}

    @contextmanager
    def _reader(self):
        with self._condition:
            if self._closed:
                raise RuntimeError("official platform catalog is closed")
            conn = getattr(self._local, "conn", None)
            if conn is None:
                conn = sqlite3.connect(self._uri, uri=True, check_same_thread=False)
                try:
                    conn.row_factory = sqlite3.Row
                    conn.execute("PRAGMA query_only=ON")
                    conn.execute("PRAGMA mmap_size=268435456")
                except BaseException:
                    conn.close()
                    raise
                self._connections.append(conn)
                self._local.conn = conn
            self._active += 1
        try:
            yield conn
        finally:
            with self._condition:
                self._active -= 1
                self._condition.notify_all()

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.wait_for(lambda: self._active == 0)
            for conn in self._connections:
                conn.close()
            self._connections.clear()
            self._tagged_titles = None
        with self._df_lock:
            self._title_df_cache = None

    def _ensure_title_df(self) -> tuple[dict[str, int], int]:
        cached = self._title_df_cache
        if cached is not None:
            return cached
        with self._df_lock:
            cached = self._title_df_cache
            if cached is not None:
                return cached
            counts: dict[str, int] = {}
            total = 0
            with self._reader() as conn:
                for (title,) in conn.execute("SELECT title FROM product GROUP BY edition_norm"):
                    total += 1
                    plain = _DF_LEAD_BRACKET_RE.sub("", edition_text(title)) if _DF_DECORATED_RE.search(title) else title
                    stems: set[str] = set()
                    for word in _DF_WORD_RE.findall(plain.casefold()):
                        if len(word) < 2:
                            continue
                        stem = PARTICLE_SUFFIX_RE.sub("", word)
                        stems.add(stem if len(stem) >= 2 else word)
                    for stem in stems:
                        counts[stem] = counts.get(stem, 0) + 1
            cached = (counts, total)
            self._title_df_cache = cached
            return cached

    def title_count(self) -> int:
        """공식 스냅샷에서 서로 다른 edition_norm 제목의 총수."""
        _, total = self._ensure_title_df()
        return total

    def title_token_df(self, stem: str) -> int:
        """조사를 뗀 제목 어간의 문서 빈도. 서로 다른 edition_norm 제목 전체에서 센다."""
        key = norm_compact(stem)
        if len(key) < 2:
            return 0
        counts, _ = self._ensure_title_df()
        stripped = PARTICLE_SUFFIX_RE.sub("", key)
        lookup = stripped if len(stripped) >= 2 else key
        return counts.get(lookup, 0)

    def has_normalized_title(self, norm_key: str) -> bool:
        """norm_key가 공식 스냅샷의 normalized_title이나 edition_norm과 정확히 일치하는지 확인한다."""
        key = norm_compact(norm_key)
        if not key:
            return False
        with self._reader() as conn:
            if conn.execute(
                "SELECT 1 FROM product WHERE normalized_title = ? LIMIT 1",
                (key,),
            ).fetchone() is not None:
                return True
            return conn.execute(
                "SELECT 1 FROM product WHERE edition_norm = ? LIMIT 1",
                (key,),
            ).fetchone() is not None

    @staticmethod
    def _exact(conn: sqlite3.Connection, title: str, limit: int | None) -> list[sqlite3.Row]:
        norm = norm_compact(title)
        edition = norm_compact(edition_text(title))
        if not edition or (limit is not None and (limit <= 0 or len(norm) < 2 or norm.isdecimal() or norm in _STOP)):
            return []
        rows = conn.execute(f"""
            SELECT * FROM product WHERE normalized_title = ? OR edition_norm = ?
            ORDER BY (normalized_title = ?) DESC, {_PLATFORM_ORDER}, id LIMIT ?
        """, (norm, edition, norm, -1 if limit is None else max(2, limit))).fetchall()
        if limit is not None and len(norm) <= 3 and len(rows) != 1:
            return []
        return rows[:limit]

    def lookup_exact_title(self, title: str, *, limit: int = 5) -> list[dict[str, Any]]:
        with self._reader() as conn:
            return [_record(r, "official_snapshot_exact_title", 120.0, title)
                    for r in self._exact(conn, title, limit)]

    def lookup_product_homonyms(self, title: str) -> list[dict[str, Any]]:
        """후보를 고른 뒤 선택한 URL을 검사할 때 쓴다. 모호한 짧은 이름도 포함한다."""
        with self._reader() as conn:
            return [_record(r, "official_snapshot_exact_title", 120.0, title)
                    for r in self._exact(conn, title, None)]

    def has_registered_author(self, name: str) -> bool:
        keys = author_credits([name])
        if not keys:
            return False
        key, display = next(iter(keys.items()))
        phrase = display.replace('"', '""')
        with self._reader() as conn:
            rows = conn.execute("SELECT authors FROM product_fts WHERE product_fts MATCH ?",
                                (f'authors : "{phrase}"',))
            return any(key in author_credits(json.loads(row[0])) for row in rows)

    def works_by_homonymous_author(self, title: str) -> list[str]:
        """제안 제목과 같은 필명으로 등록된 다른 작품들."""
        key = norm_compact(edition_text(title))
        if not key:
            return []
        # 띄어쓰기나 장식이 있는 필명은 FTS 토큰이 여러 개일 수 있다. 첫 토큰은
        # 반드시 붙여 쓴 이름의 앞부분이다. 저자 표기 전체를 확인한다.
        tokens = " OR ".join(f'"{key[:end]}"' for end in range(1, len(key) + 1))
        works = {}
        with self._reader() as conn:
            rows = conn.execute("""
                SELECT p.title, p.edition_norm, p.authors_json FROM product_fts
                JOIN product p ON p.id=product_fts.rowid WHERE product_fts MATCH ?
            """, (f"authors : ({tokens})",))
            for row in rows:
                work = row["edition_norm"]
                if work and work != key and key in author_credits(json.loads(row["authors_json"])):
                    works.setdefault(work, row["title"])
                    if len(works) == 6:
                        break
        return list(works.values())

    def sequel_titles(self, title, authors, url):
        base = norm_compact(edition_text(title))
        credits = author_credits(authors)
        if len(base) < 2 or not credits:
            return []
        sequels = set()
        with self._reader() as conn:
            for row in conn.execute("""
                SELECT title, authors_json, canonical_url FROM product
                WHERE edition_norm >= ? AND edition_norm < ?
            """, (base, base + "\U0010ffff")):
                head = re.split(r"\s*[:：]\s*|\s+(?=시즌\s*2|2\s*부)", row["title"], maxsplit=1)
                if (len(head) == 2 and head[1].strip() and norm_compact(edition_text(head[0])) == base
                        and row["canonical_url"] != url and credits.keys() & author_credits(json.loads(row["authors_json"])).keys()):
                    sequels.add(row["title"])
        return sorted(sequels)

    def has_series_sibling(self, series, subtitle, authors):
        prefix = norm_compact(series)
        credits = author_credits(authors)
        if len(prefix) < 2 or not credits:
            return False
        with self._reader() as conn:
            for row in conn.execute("SELECT title,authors_json FROM product WHERE edition_norm >= ? AND edition_norm < ?",
                                    (prefix, prefix + "\U0010ffff")):
                parts = re.split(r"\s*[-–—:：]\s*", edition_text(row["title"]), maxsplit=1)
                if (len(parts) == 2 and norm_compact(parts[0]) == prefix and norm_compact(parts[1])
                        and norm_compact(parts[1]) != norm_compact(subtitle)
                        and credits.keys() & author_credits(json.loads(row["authors_json"])).keys()):
                    return True
        return False

    def ambiguous_title_prefix(self, title, authors, fields, *, platform="") -> str:
        """언급된 가장 긴 앞부분이 서로 다른 작가의 상품들을 가리키면 그 앞부분을 반환한다."""
        credits = author_credits(authors)
        words = _WORDS.findall(edition_text(title).casefold())
        channels = [fields.get(ch) or "" for ch in ("title", "body", "comments", "ocr")]
        full_key = norm_compact(edition_text(title))
        # 본문에서는 인용 조사가 완전한 제목에 바로 붙는다.
        full_forms = {full_key + suffix for suffix in ("", "라고", "이라고", "라는", "이라는")}
        if not credits or len(words) < 2 or any(surface_spans(ch, full_forms) for ch in channels):
            return ""
        for end in range(len(words), 0, -1):
            stem = "".join(words[:end - 1])
            last = words[end - 1]
            forms = {stem + form for form in (*_strip_particles(last), PARTICLE_SUFFIX_RE.sub("", last)) if form}
            # 독자는 마지막 두 단어를 붙여 쓰다가 뒤 단어의 중간에서 끊기도 한다.
            # 잘린 단어는 글에서 실제 경계로 끝날 때만 센다.
            partial = {stem + last[:n] for n in range(2, len(last))} if stem else set()
            forms.update(partial)
            forms -= _CUE_STOP
            hits = [key for text in channels for _, _, key in surface_spans(text, forms, particles_only=True)
                    if len(key) >= 2]
            if not hits:
                continue
            prefix = max(hits, key=len)
            rest = {s for w in words[end:] for s in (*_strip_particles(w), re.sub(r"(?:랍니다|입니다|이다)$", "", w))
                    if len(s) >= 2 and s not in _CUE_STOP and s not in prefix}
            if any(surface_spans(text, rest) for text in channels):
                return ""
            rivals = set()
            with self._reader() as conn:
                for row in conn.execute("""
                    SELECT title, authors_json, platform FROM product
                    WHERE edition_norm >= ? AND edition_norm < ?
                """, (prefix, prefix + "\U0010ffff")):
                    if (platform and row["platform"] != platform) or DERIVATIVE_RIVAL.search(row["title"]):
                        continue
                    other = author_credits(json.loads(row["authors_json"]))
                    if other and credits.keys().isdisjoint(other) and (prefix in partial or any(
                            start == 0 for start, _, _ in surface_spans(edition_text(row["title"]), {prefix}, particles_only=True))):
                        rivals.add(row["title"])
            if rivals and len(full_key) > len(prefix) + 1 and (
                    shared_alias_review_basis(fields, {}, title, rivals) == "unique_one_edit_title"):
                return ""
            return prefix if rivals else ""
        return ""

    def headline_subject_products(self, fields):
        """읽기 이야기의 주어로 쓰인, 색인에 있는 온전한 한 단어 상품명."""
        with self._reader() as conn:
            return self._single_title_subjects(conn, fields)

    def authored_abbreviation_products(self, fields):
        channels = {k: fields.get(k) or "" for k in ("title", "body")}
        with self._reader() as conn:
            return list(self._author_abbreviations(conn, {**channels, "ocr": ""}))

    def _single_title_subjects(self, conn, fields):
        headline = fields.get("title") or ""
        subjects = {m[1] for m in re.finditer(
            r"(?<!\w)([가-힣A-Za-z][가-힣A-Za-z0-9]{2,})\s+"
            r"(?=(?:(?:[가-힣]{1,8}\s*)?(?:파트|에피소드|전개|결말|최신화)|\d+\s*화|"
            r"정주행|재독|읽었|재밌|재미있|독후감|후기|주인공|캐릭터|히로인|외전|연참|휴재|완결))", headline)}
        subjects.update(m[1] for m in re.finditer(r"""[《「『"'“]([가-힣A-Za-z0-9]{3,})[》」』"'”]""", headline))
        if re.fullmatch(r"[가-힣A-Za-z0-9]{3,}[?!？]?", headline.strip()):
            subjects.add(headline.strip().rstrip("?!？"))
        hits = {}
        for word in sorted(subjects):
            for name in _cue_forms(word.casefold()):
                if len(name) < 3 or name.endswith(("소설", "장르", "장르물")):
                    continue
                exact = [r for r in self._exact(conn, name, None) if edition_text(r["title"]).casefold() == name]
                if len(name) == 3 and len(exact) > 1:
                    credits = [{norm_compact(a) for a in json.loads(r["authors_json"]) if a} for r in exact]
                    if not set.intersection(*credits):
                        continue
                for row in exact:
                    hit = _record(row, "official_snapshot_exact_title", 120.0, name)
                    hits[hit["url"]] = dict(hit, headline_match="exact", headline_surface=name,
                                            single_title_subject=True)
        return list(hits.values())

    def _tagged_subtitles(self, conn):
        """[원작] 태그를 뗀 부제 -> 상품 id. edition_norm에는 태그가 남아 있어 카탈로그를 열 때마다 한 번 색인한다."""
        with self._condition:
            if self._tagged_titles is None:
                subtitles = {}
                self._max_headline_key = conn.execute("SELECT max(length(edition_norm)) FROM product").fetchone()[0] or 0
                for pid, title in conn.execute("SELECT id,title FROM product WHERE title GLOB '[[]*'"):
                    plain = re.sub(r"^(?:\s*\[[^\]]+\]\s*)+", "", edition_text(title))
                    if len(plain.split()) >= 2 and len(key := norm_compact(plain)) >= 5:
                        subtitles.setdefault(key, []).append(pid)
                self._tagged_titles = subtitles
            return self._tagged_titles

    def _answered_subtitles(self, conn, fields):
        """제목을 묻는 댓글에 글쓴이가 [원작] 태그 없이 부제만 답한 상품. 원작 태그가 둘 이상이면 고르지 않는다."""
        for answer in (fields.get("author_title_answer") or "").splitlines():
            pids = self._tagged_subtitles(conn).get(norm_compact(answer), ())
            if not pids or self._exact(conn, answer, 1):
                continue
            rows = conn.execute(f"SELECT * FROM product WHERE id IN ({','.join('?' * len(pids))}) ORDER BY id", pids).fetchall()
            if len({row["edition_norm"] for row in rows}) == 1:
                for row in rows:
                    yield _record(row, "official_snapshot_exact_title", 120.0, answer)

    def _headline_products(self, conn, fields):
        """제목 안에서 온전한 상품명을 찾는다. 태그를 뗀 부제도 포함한다."""
        if len(norm_compact(fields["title"])) < 5:
            return []
        self._tagged_subtitles(conn)
        phrases = {}
        for line in author_title_lines({"title": fields["title"]}):
            words = list(_PREFIX_WORDS.finditer(line.lower()))
            for start, first in enumerate(words):
                prefix = ""
                for j in range(start, len(words)):
                    word = words[j]
                    for form in _strip_particles(word[0]):
                        key = prefix + form
                        if j > start and 5 <= len(key) <= self._max_headline_key and not key.isdecimal() and key not in _CUE_STOP:
                            phrases[key] = line[first.start():word.start() + len(form)]
                    prefix += word[0]
                    if len(prefix) >= self._max_headline_key:
                        break
        rows = {}
        for column, values in (("edition_norm", phrases), ("id", [
                pid for key in phrases for pid in self._tagged_titles.get(key, ())])):
            keys = iter(values)
            while batch := list(islice(keys, 400)):
                slots = ",".join("?" for _ in batch)
                for row in conn.execute(f"SELECT * FROM product WHERE {column} IN ({slots})", batch):
                    title = edition_text(row["title"])
                    plain = re.sub(r"^(?:\s*\[[^\]]+\]\s*)+", "", title)
                    key = norm_compact(plain)
                    if len(plain.split()) < 2 or key not in phrases:
                        continue
                    hit = _record(row, "official_snapshot_exact_title", 120.0, phrases[key])
                    rows[row["id"]] = dict(hit, headline_match="exact", headline_surface=phrases[key])
        return list(rows.values())

    def author_title_surfaces(self, fields: dict[str, str]) -> dict[str, set[str]]:
        """경계까지 정확히 맞는 글쓴이의 언급. 검색 후보 목록과 독립적으로 찾는다."""
        keys = set()
        named = set()
        continuations = {}
        excluded = _CUE_STOP | GENERIC_2CHAR_WORDS | GENERIC_ENTITY_NAMES | GENERIC_STOP_ABBREV
        found = {}
        credits = {}
        with self._reader() as conn:
            for line in author_title_lines(fields):
                named.update(norm_compact(m[1]) for m in re.finditer(
                    r"""[《「『"'“]([^》」』"'”\n]{2,150})[》」』"'”]""", line))
                named.update(norm_compact(m[1]) for m in re.finditer(
                    r"(?:작품명|소설\s*제목)\s*[:：]\s*([\w ]+?)\s*(?:$|[,/])", line))
                named.update(norm_compact(m[1]) for m in re.finditer(
                    r"(?<!\w)([가-힣a-zA-Z0-9]{2,}?)(?:(?:을|를|만)\s*(?:다\s*)?(?:읽|정주행)"
                    r"|(?:은|는|도|가|이)\s*(?:재밌|연재|완결|휴재)|\s+\d+\s*화)", line))
                named.update(norm_compact(m[1]) for m in re.finditer(
                    r"(?<!\w)([가-힣a-zA-Z0-9]{2,})\s*(?:급이면|유니버스|세계관\s*연결)", line))
                for pair in re.finditer(
                    r"(?<!\w)([가-힣a-zA-Z0-9]{2,}?)(?:와|과|랑|하고|\s*[,/·]|\s+)\s*([가-힣a-zA-Z0-9]{2,}?)"
                    r"\s+(?:둘\s*(?:다|만)|두\s*작품)", line
                ):
                    named.update(norm_compact(word) for word in pair.groups())
                words = _PREFIX_WORDS.findall(line.casefold())
                for start in range(len(words)):
                    prefix = ""
                    for end in range(start, len(words)):
                        word = words[end]
                        for last in {*_strip_particles(word), PARTICLE_SUFFIX_RE.sub("", word)} - {""}:
                            key = prefix + last
                            if len(key) >= 2 and key not in excluded and not key.isdecimal():
                                keys.add(key)
                        prefix += word
                        if end + 1 == len(words):
                            break
                        if prefix not in continuations:
                            next_key = conn.execute(
                                "SELECT edition_norm FROM product WHERE edition_norm > ? ORDER BY edition_norm LIMIT 1",
                                (prefix,),
                            ).fetchone()
                            continuations[prefix] = bool(next_key and next_key[0].startswith(prefix))
                        if not continuations[prefix]:
                            break
            remaining = iter(sorted(keys))
            while batch := list(islice(remaining, 400)):
                slots = ",".join("?" for _ in batch)
                for key, title, authors_json in conn.execute(
                    f"SELECT edition_norm,title,authors_json FROM product WHERE edition_norm IN ({slots})", batch
                ):
                    display = edition_text(title)
                    # 스냅샷의 책 제목에는 일상어, 단어 조각, 머리글자도 있다.
                    # 문장 속에서 우연히 일치한 것이 아니라 작품명으로 분명히 부른 것이어야 한다.
                    if norm_compact(display) == key and (key in named or len(key) >= 6 or
                            (len(key) >= 3 and len(_PREFIX_WORDS.findall(display)) >= 2)):
                        found.setdefault(key, set()).add(display)
                        authors = {norm_compact(a) for a in json.loads(authors_json) if a}
                        if authors:
                            if key in credits:
                                credits[key].intersection_update(authors)
                            else:
                                credits[key] = authors
        return {key: titles for key, titles in found.items() if key not in credits or credits[key]}

    def lookup_platform_title(self, title: str, platform: str) -> list[dict[str, Any]]:
        """이미 아는 작품을 한 판매처에서 찾는다. 탐색 때 제외하는 짧은 제목도 포함한다."""
        norm, edition = norm_compact(title), norm_compact(edition_text(title))
        if not platform or not norm or not edition:
            return []
        with self._reader() as conn:
            rows = conn.execute("""
                SELECT * FROM product WHERE platform = ? AND (normalized_title = ? OR edition_norm = ?)
                ORDER BY id
            """, (platform, norm, edition))
            return [_record(r, "official_snapshot_exact_title", 120.0, title) for r in rows]

    def registration_order(self, platform: str) -> tuple[list[int], list[str]]:
        """날짜가 있는 상품 ID와 등록일을 반환한다. 블록별 중앙값이 늘어나는 판매처를 감사할 때 쓴다."""
        with self._df_lock:
            cached = self._registration_order.get(platform)
        if cached is not None:
            return cached
        with self._reader() as conn:
            columns = {r[1] for r in conn.execute("PRAGMA table_info(product)")}
            source = "first_published_source" if "first_published_source" in columns else "NULL"
            rows = conn.execute(
                f"SELECT product_id, substr(first_published_at, 1, 10), {source} FROM product "
                "WHERE platform = ? AND first_published_at IS NOT NULL", (platform,)).fetchall() if "first_published_at" in columns else []
        pairs = sorted((int(pid), day) for pid, day, origin in rows
                       if not is_series_modification_source(origin) and str(pid).isascii() and str(pid).isdigit()
                       and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day or ""))
        order = ([pid for pid, _ in pairs], [day for _, day in pairs])
        if not sequential_registration(*order):
            order = ([], [])
        with self._df_lock:
            self._registration_order[platform] = order
        return order

    def lookup_by_url(self, url: str) -> list[dict[str, Any]]:
        canonical = canonical_official_url(url)
        with self._reader() as conn:
            rows = conn.execute("SELECT * FROM product WHERE canonical_url=?", (canonical,))
            return [_record(r, "official_snapshot_url", 140.0, url) for r in rows]

    @staticmethod
    def _author_abbreviations(conn: sqlite3.Connection, channels: dict[str, str]):
        authors: dict[str, set[str]] = {}
        abbreviations: dict[str, set[str]] = {}
        for channel in ("title", "body", "ocr"):
            text = channels[channel] if channel == "title" else channels[channel][:450]
            for word in _WORDS.findall(text.casefold()):
                for form in _cue_forms(word):
                    if len(form) > 16:
                        continue
                    authors.setdefault(form, set()).add(word)
                    if channel != "ocr" and _ABBREVIATION.fullmatch(form):
                        abbreviations.setdefault(form, set()).add(word)
        if not abbreviations:
            return

        matches: dict[str, tuple[sqlite3.Row, str]] = {}
        for author, author_words in authors.items():
            # FTS 토큰은 여러 단어로 된 다른 필명의 일부와도 일치할 수 있다.
            # 등록 작가가 정확히 같은 상품만 센 뒤 상한을 적용한다.
            products = []
            for row in conn.execute("""
                SELECT p.* FROM product_fts JOIN product p ON p.id=product_fts.rowid
                WHERE product_fts MATCH ?
            """, (f'authors : "{author}"',)):
                if any(norm_compact(name) == author for name in json.loads(row["authors_json"])):
                    products.append(row)
                    if len(products) > 64:
                        break
            if not products or len(products) > 64:
                continue
            author_forms = set(_strip_particles(author))
            cues = [abbr for abbr, words in abbreviations.items()
                    if author_forms.isdisjoint(_strip_particles(abbr)) and len(words | author_words) > 1]
            for row in products:
                words = _WORDS.findall(edition_text(row["title"]).casefold())
                cue = next((token for token in cues if _abbreviates(token, words)), None)
                if cue:
                    matches.setdefault(row["canonical_url"], (row, cue))

        per_work: dict[str, int] = {}
        for row, cue in sorted(matches.values(), key=lambda item: (
                PLATFORMS.index(item[0]["platform"]), item[0]["id"])):
            key = row["edition_norm"] or row["normalized_title"]
            if per_work.get(key, 0) < 3:
                per_work[key] = per_work.get(key, 0) + 1
                yield _record(row, "official_snapshot_author_abbrev", 96.0, cue)

    @staticmethod
    def _prefixes(conn: sqlite3.Connection, channels: dict[str, str]):
        platform = headline_platform_preference(channels)
        if not platform:
            stores = {
                m.lastgroup for m in PLATFORM_MENTION_RE.finditer(
                    (channels.get("title") or "") + "\n" + (channels.get("body") or "")
                )
            }
            if len(stores) == 1:
                platform = stores.pop()
        for key, surface in sorted(_prefix_keys(channels), key=lambda pair: len(pair[0]), reverse=True):
            rows = conn.execute("""
                SELECT * FROM product WHERE normalized_title >= ? AND normalized_title < ? LIMIT 9
            """, (key, key + chr(0x10ffff))).fetchall()
            if not (0 < len(rows) <= 8):
                continue
            if len({r["edition_norm"] or r["normalized_title"] for r in rows}) != 1:
                if not platform:
                    continue
                rows = [r for r in rows if r["platform"] == platform]
                if not rows or len({r["edition_norm"] or r["normalized_title"] for r in rows}) != 1:
                    continue
            for row in rows:
                if all(norm_compact(name) != key for name in json.loads(row["authors_json"])):
                    yield _record(row, "official_snapshot_prefix", 88.0, surface)

    @staticmethod
    def _fts(conn: sqlite3.Connection, channels: dict[str, str], limit: int):
        seen_queries = set()
        distinctive = {}
        for name in ("title", "ocr", "body"):
            # 줄은 따로 다룬다. 서로 무관한 줄이 서로를 뒷받침하면 안 된다.
            for line in channels[name].splitlines()[:5]:
                surface = line.strip()[:240]
                if not surface or "http://" in surface or "https://" in surface:
                    continue
                terms = _terms(surface)[:12]
                if len(terms) < 2 and not any(len(t) >= 5 for t in terms):
                    continue
                query = " OR ".join(f'"{t}"*' for t in terms)
                if query in seen_queries:
                    continue
                seen_queries.add(query)
                rows = conn.execute("""
                    SELECT p.* FROM (
                        SELECT rowid FROM product_fts WHERE product_fts MATCH ?
                        ORDER BY rank LIMIT ?
                    ) hits JOIN product p ON p.id=hits.rowid
                """, (query, max(32, min(limit * 5, 80))))
                compact = norm_compact(surface)
                for row in rows:
                    title = row["normalized_title"]
                    if len(title) < 5 or title in _STOP:
                        continue
                    words = set(_terms(row["title"]))
                    common = words.intersection(terms)
                    authors = json.loads(row["authors_json"])
                    author_terms = {t for author in authors for t in _terms(author)}
                    title_only = common - author_terms
                    author_match = any(len(norm_compact(a)) >= 2 and norm_compact(a) in compact for a in authors)
                    if any(norm_compact(a) == compact for a in authors):
                        continue
                    if title in compact:
                        score = 108.0
                    elif title_only and len(common) >= 2 and len(common) * 2 >= len(words):
                        score = min(104.0, 82.0 + 4 * len(common))
                    elif title_only and author_match:
                        score = 80.0
                    else:
                        # 긴 범용 단어는 온전한 토큰이어도 약한 근거다.
                        for token in sorted(title_only):
                            if len(token) < 5:
                                continue
                            if token not in distinctive:
                                frequent = conn.execute(
                                    "SELECT 1 FROM product_fts WHERE product_fts MATCH ? LIMIT 1 OFFSET 32",
                                    (f'title : "{token}"*',),
                                ).fetchone()
                                distinctive[token] = frequent is None
                            if distinctive[token]:
                                break
                        else:
                            continue
                        score = 74.0
                    yield _record(row, "official_snapshot_fts", score, surface)

    def search(self, fields: dict[str, str], *, limit: int = 8) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        channels = {k: str(fields.get(k) or "") for k in ("title", "ocr", "body", "comments")}
        found = {}
        with self._reader() as conn:
            for hit in (*self._single_title_subjects(conn, channels), *self._headline_products(conn, channels)):
                found[hit["url"]] = hit
            for text in channels.values():
                for url in sorted(official_urls_in_text(text)):
                    row = conn.execute("SELECT * FROM product WHERE canonical_url=?", (url,)).fetchone()
                    if row and url not in found:
                        found[url] = _record(row, "official_snapshot_url", 140.0, url)
            for phrase in _phrases(channels):
                for row in self._exact(conn, phrase, limit):
                    if row["canonical_url"] not in found:
                        found[row["canonical_url"]] = _record(row, "official_snapshot_exact_title", 120.0, phrase)
            for hit in self._answered_subtitles(conn, fields):
                found.setdefault(hit["url"], hit)
            for retrieve in (self._author_abbreviations, self._prefixes):
                if len(found) >= limit:
                    break
                for hit in retrieve(conn, channels):
                    if hit["match_type"] == "official_snapshot_prefix":
                        # 범위를 좁힌 두 단어 머리 구절은 더 긴 공식 제목을 가리킬 수 있다.
                        # U2의 머리 구절 계약을 유지하고 제목이 정확히 일치한 것으로 표시하지 않는다.
                        surface = hit["matched_surface"]
                        words = _PREFIX_WORDS.findall(hit["title"].lower())
                        key = norm_compact(surface)
                        if (len(surface.split()) >= 2 and len(key) >= 5 and len(words) >= 2
                                and key in {words[0] + form for form in _strip_particles(words[1])}
                                and surface_spans(channels["title"], {key})):
                            hit.update(headline_match="prefix", headline_surface=surface)
                    found.setdefault(hit["url"], hit)
            if len(found) < limit:
                for hit in self._fts(conn, channels, limit):
                    prev = found.get(hit["url"])
                    if not prev or (prev["match_type"] == "official_snapshot_fts" and prev["score"] < hit["score"]):
                        found[hit["url"]] = hit
        platform = headline_platform_preference(fields)
        authored_urls = official_urls_in_text(channels["title"] + "\n" + channels["body"])
        ordered = sorted(found.values(), key=lambda r: (
            r["url"] not in authored_urls,
            r.get("headline_match") != "exact", -len(r.get("headline_surface", "")) if r.get("headline_match") == "exact" else 0,
            _MATCH_ORDER[r["match_type"]], r.get("headline_match") == "exact" and bool(platform) and platform != r["platform"],
            r["match_type"] == "official_snapshot_author_abbrev" and not surface_spans(
                channels["title"], {norm_compact(r["matched_surface"])}),
            -r["score"], PLATFORMS.index(r["platform"]), r["source_id"],
        ))
        # 제목이 정확히 일치한 작품의 여러 판매처 판본 때문에 함께 언급된 다른 작품이 밀려나면 안 된다.
        first, editions, seen = [], [], set()
        for row in ordered:
            key = (norm_compact(edition_text(row["title"])), frozenset(norm_compact(a) for a in row["authors"]))
            if row.get("headline_match") == "exact" and key in seen:
                editions.append(row)
            else:
                first.append(row)
                seen.add(key)
        return (first + editions)[:limit]

