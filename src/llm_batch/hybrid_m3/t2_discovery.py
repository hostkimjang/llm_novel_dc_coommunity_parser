"""Hybrid M3의 T2 탐색과 공식 상품 검증. 조회·fetch 횟수를 제한한다."""

from __future__ import annotations

from hashlib import sha256
from html import unescape
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlsplit

from ..domain.title_integrity import exact_title_integrity_match
from ..search.client import MCPClient
from .catalog import (
    CanonicalWorkGroup,
    GENERIC_2CHAR_WORDS,
    GENERIC_ENTITY_NAMES,
    GENERIC_STOP_ABBREV,
    NEGATIVE_ROLES,
    canonical_official_url,
    group_canonical_works,
    MAX_T1_CANDIDATES,
    work_title_key,
    author_credits,
    official_urls_in_text,
    specific_story_context,
    source_identity,
    surface_spans,
    web_decoded_lead,
    PARTICLE_SUFFIX_RE,
    digest_json,
    edition_text,
    norm_compact,
    strip_trailing_hanja_paren,
)
from .metadata_gate import (
    ERROR_OR_BANNER_TITLE_RE,
    GENERIC_SITE_HEADERS,
    PAGE_FAILURE_RE,
    clean_official_display_title,
    clean_platform_title,
    recover_tagged_header,
    extract_official_page_metadata,
    publication_date_iso,
    plausible_author_name,
)

TITLE_SITE_SUFFIX_RE = re.compile(
    r"\s*(?:[-|·–—:]\s*(?:노벨피아|문피아|카카오페이지|네이버\s*시리즈|리디북스?|조아라|웹소설|연재|단행본|소설|앤드북스|나무위키).*|\[(?:연재본?|완결|독점|선공개|단행본|개정판)\]\s*)$",
    re.IGNORECASE,
)
HINT_NOISE_SUFFIX_RE = re.compile(r"\s*(?:웹소설|소설|일러스트?|일러|설정|눈나|작가)$", re.IGNORECASE)
GENERIC_SITE_NORM = {norm_compact(x) for x in GENERIC_SITE_HEADERS}


def clean_candidate_title(raw_title: str, url: str = "") -> str:
    t = clean_platform_title(raw_title, url)
    for _ in range(3):
        t2 = TITLE_SITE_SUFFIX_RE.sub("", t).strip()
        if t2 == t:
            break
        t = t2
    t = clean_official_display_title(strip_trailing_hanja_paren(t))
    t = re.sub(r"^\s*\[(?:노벨피아|문피아|카카페|카카오페이지|네이버\s*시리즈|웹소설|리디|조아라)\]\s*", "", t).strip()
    return t


def clean_search_hint(raw_hint: str) -> str:
    h = (raw_hint or "").strip()
    for _ in range(3):
        h2 = HINT_NOISE_SUFFIX_RE.sub("", h).strip()
        if h2 == h:
            break
        h = h2
    return h


COMMUNITY_BOARD_RE = re.compile(r"디시인사이드|(?:마이너|미니)\s*갤러리|갤러리\s*공지")
WIKI_NON_WORK_RE = re.compile(r"^(?:나무위키|분류|틀|파일|사용자|토론)\s*[:：]|\((?:웹툰|만화|애니메이션|게임|영화|드라마)\)\s*$")
BOOK_TITLE_RE = re.compile(r"《([^《》\n]{2,80})》|「([^「」\n]{2,80})」")


NON_TITLE_LEAD = re.compile(r"(?:공모전|경연대회|선발대회|대회|장르|등장인물|캐릭터 목록)$")


def _decode_search_leads(hits: List[Dict[str, Any]], hint: str) -> tuple[list[str], list[tuple[str, str]]]:
    """후보 제목을 추출한다. 해석한 문자열만으로는 글의 근거가 되지 않는다."""
    found: dict[str, str] = {}
    relations: dict[tuple[str, str], None] = {}
    for hit in hits:
        headline = unescape(str(hit.get("title") or ""))
        snippet = unescape(str(hit.get("snippet") or hit.get("content") or ""))[:450]
        try:
            link = urlsplit(str(hit.get("url") or ""))
        except ValueError:
            continue
        leads = []
        if link.hostname == "namu.wiki" and link.path.startswith("/w/"):
            leads.extend([unquote(link.path[3:]).split("/")[0],
                          re.split(r"\s*[-|–]\s*나무위키", headline)[0].split("/")[0]])
            for index, entry in enumerate(leads):
                qualified = re.fullmatch(r"([^()]{2,50}?)\s*\(([^()]{2,60})\)", entry.strip())
                if (qualified and not WIKI_NON_WORK_RE.search(entry) and not COMMUNITY_BOARD_RE.search(entry)
                        and qualified[2] not in {"웹소설", "소설", "라이트 노벨"}
                        and not any(mark in entry for mark in (":", "："))):
                    relations[qualified[1].strip(), qualified[2].strip()] = None
                    leads[index] = qualified[2].strip()
                elif (re.fullmatch(r"[가-힣A-Za-z]{2,16}", entry)
                      and re.search(r"(?:의 등장인물|에 등장하는 캐릭터)(?:이다|입니다|[.。])", snippet)):
                    relations[entry, ""] = None
        for m in BOOK_TITLE_RE.finditer(headline + "\n" + snippet):
            leads.append(m[1] or m[2])
        for raw in leads:
            raw = re.sub(r"\s*\((?:웹소설|소설|라이트\s*노벨)\)\s*$", "", raw).strip()
            title = clean_candidate_title(raw)
            key = norm_compact(title)
            if (len(found) < 3 and 2 <= len(key) <= 50 and key != norm_compact(hint)
                    and key not in GENERIC_SITE_NORM | GENERIC_2CHAR_WORDS | GENERIC_ENTITY_NAMES | GENERIC_STOP_ABBREV
                    and not NON_TITLE_LEAD.search(title)
                    and not COMMUNITY_BOARD_RE.search(raw) and not WIKI_NON_WORK_RE.search(raw)
                    and not ERROR_OR_BANNER_TITLE_RE.search(title)):
                found.setdefault(key, title)
    return list(found.values()), list(relations)[:3]


def extract_wiki_or_community_titles(hits: List[Dict[str, Any]], hint: str = "") -> list[str]:
    return _decode_search_leads(hits, hint)[0]


def mark_decoded_phrase(
    rows: List[Dict[str, Any]], local_rows: List[Dict[str, Any]], fields: Dict[str, str],
    hint: str, decoded: List[str],
) -> List[Dict[str, Any]]:
    """해석된 상품이 하나뿐이고 그 여러 단어 구절이 글에도 나오면 우선한다."""
    words = hint.split()
    if not decoded or len(words) < 2 or len(norm_compact(hint)) < 4 or not all(w.isalnum() for w in words):
        return rows
    phrase = r"\s+".join(re.escape(w) for w in words)
    pattern = re.compile(r"(?<!\w)" + phrase + r"(?:으로|에서|까지|은|는|이|가|을|를|의|도|에|로|와|과)?(?!\w)", re.I)
    channel = next((ch for ch in ("title", "body", "ocr") if pattern.search(fields.get(ch, ""))), None)
    if not channel:
        return rows
    products = {str(r["title"]) for r in [*rows, *local_rows] if pattern.search(str(r.get("title") or ""))}
    if not products:
        return rows
    title = next(iter(products))
    if (not all(exact_title_integrity_match(title, other) for other in products)
            or not any(exact_title_integrity_match(title, lead) for lead in decoded)):
        return rows
    return [
        {**r, "decoded_post_phrase": {"channel": channel, "phrase": hint}}
        if exact_title_integrity_match(r.get("title"), title) else r for r in rows
    ]


def should_trigger_t2(
    decision: Dict[str, Any],
    llm_answer: Optional[Dict[str, Any]],
    groups: List[CanonicalWorkGroup],
) -> Tuple[bool, str, str]:
    """미해결 소설 후보나 카탈로그에 없는(OOV) 글에만 (실행 여부, 모드, 힌트)를 반환한다."""
    if decision.get("status") == "publish":
        return False, "already_published", ""
    if decision.get("early_noise"):
        return False, "early_noise", ""
    if decision.get("role_reason") in (
        "snapshot_page_unverified",
        "snapshot_title_mismatch",
        "character_lookup_page_unverified",
        "character_lookup_title_mismatch",
        "webtoon_ocr_platform_guard",
        "bait_troll_political_ocr_guard",
        "comparison_simile_with_other_ocr",
        "author_new_work_surface_guard",
        "llm_other_media_or_adaptation",
        "llm_multi_work_or_comparison",
        "llm_author_new_or_other_work",
    ):
        return False, f"negative_guard:{decision.get('role_reason')}", ""

    if llm_answer:
        if (
            llm_answer.get("is_other_media_or_adaptation")
            or llm_answer.get("is_multi_work_or_comparison")
            or llm_answer.get("is_author_new_or_other_work")
            or llm_answer.get("role") in NEGATIVE_ROLES
        ):
            return False, "llm_negative_flag", ""

    if decision.get("role") in NEGATIVE_ROLES:
        return False, f"negative_role:{decision.get('role')}", ""

    if decision.get("disputed_url"):
        return True, "verify_post_link", decision["disputed_url"]

    # Case 1: 모델이 고른 primary_work의 공식 URL·존재가 확인되지 않았다.
    if decision.get("role_reason") == "existence_unverified" and llm_answer and llm_answer.get("selected_cid") != "none":
        chosen = next((g for g in groups if g.cid == llm_answer["selected_cid"]), None)
        if chosen:
            return True, "verify_existence", chosen.title

    # Case 2: OOV 소설에 대해 모델이 구체적인 search_query_hint를 냈다.
    hint = clean_search_hint(str((llm_answer or {}).get("search_query_hint") or ""))
    if len(norm_compact(hint)) >= 2 and len(hint) <= 50:
        selected = (llm_answer or {}).get("selected_cid")
        if selected != "none" and (selected is not None or groups):
            return True, "discover_hint_only", hint
        return True, "discover_oov_hint", hint

    return False, "no_t2_signal", ""


def _fetched_page_meta(page: dict, sinfo: dict, title: str, author: str) -> Dict[str, Any]:
    """가져온 공식 페이지에서 읽은 구조화된 사실. 상품에 대한 근거일 뿐이며,
    글에 일치하는 표기가 있어야 둘을 이을 수 있다."""
    meta: Dict[str, Any] = {}
    synopsis = str(page.get("synopsis") or sinfo.get("description") or "").strip()[:280]
    tags = [str(t).strip() for t in (page.get("tags") or sinfo.get("tags") or ()) if str(t or "").strip()][:8]
    for key, value in (("fetched_title", title), ("fetched_author", author),
                       ("fetched_synopsis", synopsis), ("fetched_tags", tags),
                       # Wave 39A: 검증된 페이지가 밝힌 최초 공개일. 감사용이다.
                       ("fetched_first_published_at", publication_date_iso(page.get("first_published_at"))),
                       ("fetched_first_published_source", page.get("first_published_source"))):
        if value:
            meta[key] = value
    return meta


def _verify_fetched_page(
    post_id: str,
    url: str,
    fetched: Dict[str, Any],
    candidate_titles: List[str],
    query_used: str,
) -> Optional[Dict[str, Any]]:
    if not isinstance(fetched, dict):
        return None
    curl = canonical_official_url(url)
    transport = fetched.get("fetch_transport_provenance") or fetched.get("official_detail_transport_provenance") or {}
    final = fetched.get("final_url") or transport.get("final_url") or fetched.get("url")
    status_code = fetched.get("status_code") or transport.get("status_code")
    if not curl or canonical_official_url(final) != curl:
        return None
    if status_code is not None and (not str(status_code).isdigit() or not 200 <= int(status_code) < 300):
        return None
    text = str(fetched.get("text") or "").strip()
    sinfo = fetched.get("structured_info") if isinstance(fetched.get("structured_info"), dict) else {}
    preview = str(sinfo.get("text_preview") or "")
    combined_text = (text + "\n" + preview).strip()
    if len(combined_text) < 40 or PAGE_FAILURE_RE.search(combined_text[:550]):
        return None
    if (fetched.get("fallback") or fetched.get("restricted_domain") or sinfo.get("fallback_source")
            or re.search(r"search|searx|snippet", str(sinfo.get("fetch_method") or transport.get("method") or ""), re.I)):
        return None
    if str(sinfo.get("page_type") or "").lower() in {"webtoon_page", "episode", "viewer", "listing", "community_post"}:
        return None
    if str(sinfo.get("content_status") or "").lower() in ("not_found", "error", "unavailable"):
        return None

    status, meta = extract_official_page_metadata(curl, fetched)
    needs_official_detail = (str(sinfo.get("content_status") or "").lower() == "deleted"
                             or urlsplit(curl).hostname in {"ridibooks.com", "page.kakao.com"})
    if needs_official_detail:
        if status != "verified":
            return None
        sinfo = {**sinfo, "title": meta["verified_display_title"]}
        candidate_titles = []

    norm_page = norm_compact(combined_text)
    titles_to_try: list[str] = []
    stitle = clean_candidate_title(str(sinfo.get("title") or ""), curl)
    if stitle and norm_compact(stitle) not in GENERIC_SITE_NORM and not ERROR_OR_BANNER_TITLE_RE.search(stitle):
        titles_to_try.append(stitle)
    headers = [re.sub(r"^#{1,6}\s+", "", line.strip()) for line in text.splitlines()[:14]]
    for ct in candidate_titles:
        cc = clean_candidate_title(ct, curl)
        if (cc and norm_compact(cc) not in GENERIC_SITE_NORM and not ERROR_OR_BANNER_TITLE_RE.search(cc)
                and cc not in titles_to_try and any(exact_title_integrity_match(cc, h) for h in headers)):
            titles_to_try.append(cc)

    verified_title = ""
    for cand_t in titles_to_try:
        nt = norm_compact(cand_t)
        if len(nt) >= 2 and nt in norm_page:
            verified_title = recover_tagged_header(cand_t, text)
            break
    if not verified_title or ERROR_OR_BANNER_TITLE_RE.search(verified_title):
        return None

    # Wave 38A: "작가" 라벨 뒤에서 읽은 메뉴 단어나 문장 꼬리는 저자 표기가 아니다.
    author_raw = meta.get("author") if status == "verified" else ""
    if not author_raw and not needs_official_detail:
        author_raw = plausible_author_name(sinfo.get("author"), str(sinfo.get("author_source") or ""))
    authors = [author_raw] if author_raw and len(norm_compact(author_raw)) <= 20 else []
    shash = sha256(combined_text.encode("utf-8")).hexdigest()

    # 검색 힌트를 별칭으로 주입하지 않는다.
    return {
        "title": verified_title,
        "url": curl,
        "work_id": "m3t2:" + digest_json([norm_compact(verified_title)])[:12],
        "edition_id": "m3t2e:" + digest_json([curl])[:12],
        "source_id": f"m3_t2:{post_id}:{digest_json([curl])[:10]}",
        "source_hash": shash,
        "source_kind": "official_fetched_detail",
        "source_partition": "hybrid_m3_live_t2_verified",
        "platform": (urlsplit(curl).hostname or "").lstrip("www."),
        "product_id": "",
        "binding_verified": True,
        "existence_provenance": {
            "source_partition": "hybrid_m3_live_t2_verified",
            "fetched_url": curl,
            "query": query_used,
            "page_type": sinfo.get("page_type"),
            "content_status": sinfo.get("content_status"),
        },
        "authors": authors,
        "characters": [],
        "aliases": [],
        "score": 135.0,
        "match_type": "t2_official_fetched_detail",
        "matched_surface": query_used,
        "rank": 1,
        "t2_fetched_meta": _fetched_page_meta(meta, sinfo, verified_title, authors[0] if authors else ""),
    }


def _run_search_query(client: MCPClient, query: str, purpose: str) -> Tuple[List[Dict[str, Any]], int]:
    degraded = 0
    try:
        res = client.search(query, num_results=8, purpose=purpose)
    except Exception:
        return [], 1

    if isinstance(res, dict):
        hits = res.get("results") or []
        if any(res.get(key) for key in ("degraded", "possible_throttle", "error", "blocked", "malformed_response")):
            degraded = 1
    elif isinstance(res, list):
        hits = res
    else:
        return [], 1
    return [h for h in hits if isinstance(h, dict)], degraded


def _decode_excerpt(hit, row, clue, fields, decoded_titles=()):
    """한 결과에서 연속된 발췌만 남긴다. 실행한 검색어는 근거로 쓰지 않는다."""
    text = unescape(f"{hit.get('title') or ''} {hit.get('snippet') or hit.get('content') or ''}").strip()
    if not text:
        return None
    # 자르기 전에 두 언급을 모두 찾아 뒤쪽에 나온 일치 구절도 남긴다.
    def occurrences(value):
        key = norm_compact(value)
        if not key:
            return []
        return list(re.finditer(r"[\W_]*".join(map(re.escape, key)), text, re.I))
    names = occurrences(edition_text(row["title"]))
    clues = occurrences(clue)
    for first in clues:
        for second in names:
            if first.end() > second.start() and second.end() > first.start():
                continue
            start, end = min(first.start(), second.start()), max(first.end(), second.end())
            between = text[start:end]
            if end - start > 120 or re.search(r"관련\s*(?:문서|작품)|함께\s*(?:본|보는)|추천\s*작품", between):
                continue
            if any(not exact_title_integrity_match(name, row["title"]) and norm_compact(name) in norm_compact(between)
                   for name in decoded_titles):
                continue
            left = max(0, end - 120, start - 16)
            lead = {"post_clue": clue, "web_evidence": text[left:left + 120]}
            if web_decoded_lead({**row, "t2_web_decode": lead}, fields):
                return lead
    return None


def _character_excerpt(hit, row, fields, *, expected_clue=""):
    """한 결과 안에서 이름이 나온 등장인물과 바로 이 책의 관계를 긍정하는 문장이 있어야 한다."""
    title = edition_text(row["title"]).strip()
    if not title:
        return None
    work = r"(?<!\w)[《「『'\"“]?" + r"\s*".join(map(re.escape, title.split())) + r"[》」』'\"”]?"
    role = r"(?:주요\s*)?(?:등장인물|히로인|주인공|등장\s*캐릭터)"
    credit = rf"(?:웹소설\s*)?{work}(?:의\s*|에\s*등장하는\s*){role}"
    name = r"(?P<name>[가-힣]{3,12}?)"
    headline = unescape(str(hit.get("title") or "")).strip()
    snippet = unescape(str(hit.get("snippet") or hit.get("content") or "")).strip()
    text = f"{headline} {snippet}".strip()
    relations = [
        rf"(?<!\w){name}(?:은|는|이|가)\s*{credit}(?:이다|입니다|다)?(?=[.!。]|$)",
        rf"{credit}(?:인|은|는|[:：,])?\s+{name}(?=[\s,.:。!?]|$)",
    ]
    # 위키 항목은 URL과 제목이 정의의 주어를 대신할 수 있다.
    if "나무위키" in headline or "/등장인물" in headline:
        try:
            link = urlsplit(str(hit.get("url") or ""))
        except ValueError:
            return None
        if link.hostname == "namu.wiki" and link.path.startswith("/w/"):
            entry = unquote(link.path[3:])
            if entry.endswith("/등장인물") and exact_title_integrity_match(entry[:-5], title):
                relations.append(rf"^{work}\s*/\s*등장인물(?:\s*[-–|]\s*나무위키)?\s+"
                                 rf"(?:가령\s+|본작의\s+|작중\s+)?{role}\s+{name}(?=[\s,.!?。]|$)")
            elif norm_compact(entry) == norm_compact(re.split(r"\s*[-–|]\s*나무위키", headline)[0]):
                relations.append(rf"^{name}(?:\s*\({work}\))?\s*[-–|]\s*나무위키\s+{credit}(?:이다|입니다|다)?(?=[.!。]|$)")
    for pattern in relations:
        for match in re.finditer(pattern, text, re.I):
            person, excerpt = match["name"], match[0]
            if expected_clue and norm_compact(person) != norm_compact(expected_clue):
                continue
            if (len(excerpt) > 120 or person in GENERIC_ENTITY_NAMES | GENERIC_2CHAR_WORDS | GENERIC_STOP_ABBREV
                    or (len(PARTICLE_SUFFIX_RE.sub("", person)) <= 2
                        and not re.match(r"(?:은|는|이|가)(?=\s)", text[match.end("name"):]))
                    or norm_compact(person) in norm_compact(title)
                    or re.match(r"\s*(?:이?라기보다|(?:이|가)?\s*아(?:니|닌|님))", text[match.end():])):
                continue
            lead = {"post_clue": person, "web_evidence": excerpt, "evidence_type": "named_character"}
            if web_decoded_lead({**row, "t2_web_decode": lead}, fields):
                return lead
    return None


def _similar_t2_rivals(selected, products, fields):
    authored = "\n".join(fields.get(ch) or "" for ch in ("title", "body"))
    compact = norm_compact(authored)
    full = work_title_key(selected["title"])
    credits = author_credits(selected.get("authors"))
    if not full or not credits or full in compact or specific_story_context(authored):
        return []
    terms = {PARTICLE_SUFFIX_RE.sub("", t) or t for t in re.findall(r"[가-힣A-Za-z0-9]+", edition_text(selected["title"]).lower())}
    terms -= GENERIC_STOP_ABBREV | GENERIC_2CHAR_WORDS | {"되었다", "되다", "입니다"}
    cited = {t for t in terms if len(t) >= 2 and t in compact}
    if len(cited) < 2 or surface_spans(authored, credits) or selected.get("url") in official_urls_in_text(authored):
        return []
    return sorted({r["title"] for r in products if r.get("authors") and credits.keys().isdisjoint(author_credits(r["authors"]))
                   and work_title_key(r["title"]) != full and all(t in work_title_key(r["title"]) for t in cited)})


def _authored_relation_clue(hint, fields, titles):
    """글쓴이가 실제로 쓴 짧은 단어 하나를 시도한다. 역할 표지 뒤의 두 번째 이름도 쓸 수 있다."""
    authored = "\n".join(fields.get(ch) or "" for ch in ("title", "body"))
    words = re.findall(r"[가-힣A-Za-z0-9]+", hint)
    labels = re.finditer(r"(?:주인공|히로인|등장인물|캐릭터)\s*[:：]?\s+([가-힣]{2,12})(?![가-힣])", authored)
    terms = [PARTICLE_SUFFIX_RE.sub("", m[1]) for m in labels]
    if len(words) >= 2:
        # 세 음절 이상은 두 글자 조각보다 덜 모호하다.
        terms.extend(sorted(words, key=lambda word: len(word) < 3))
    excluded = GENERIC_2CHAR_WORDS | GENERIC_ENTITY_NAMES | GENERIC_STOP_ABBREV
    for term in terms:
        key = norm_compact(term)
        if (2 <= len(key) <= 12 and not key.isdecimal() and key not in excluded and key != norm_compact(hint)
                and not any(key in norm_compact(title) for title in titles)
                and surface_spans(authored, {key})):
            return term
    return ""


def _supplemental_excerpt(hit, row, clue, fields):
    """짧은 단서 조회는 긍정형 등장인물 설명이나 명시된 별칭만 뒷받침할 수 있다."""
    person = _character_excerpt(hit, row, fields, expected_clue=clue)
    if person:
        return person
    lead = _decode_excerpt(hit, row, clue, fields)
    if lead:
        work = r"[《「『]?" + r"\s*".join(map(re.escape, edition_text(row["title"]).split())) + r"[》」』]?"
        term = re.escape(clue)
        alias = r"(?:약칭|약어|줄임말)"
        patterns = [
            rf"(?<!\w){term}(?:은|는|이|가)\s*{work}의\s*{alias}(?:이다|입니다|다)(?=[.!?。]|\s*$)",
            rf"(?<!\w){work}의\s*{alias}(?:은|는|이|가)\s*{term}(?:이다|입니다|다)(?=[.!?。]|\s*$)",
        ]
        if any(re.search(pattern, lead["web_evidence"], re.I) for pattern in patterns):
            return lead
    return None


def _relation_leads(hits, row, clue, fields):
    leads = []
    seen_sources = set()
    for hit in hits:
        source = str(hit.get("url") or "")
        try:
            link = urlsplit(source)
            if link.scheme not in {"http", "https"} or not link.hostname:
                continue
        except ValueError:
            continue
        identity = source_identity(source)
        if not identity or identity in seen_sources:
            continue
        evidence = _supplemental_excerpt(hit, row, clue, fields)
        if evidence:
            seen_sources.add(identity)
            leads.append({**evidence, "source_url": source})
            if len(leads) == 3:
                break
    return leads


def run_t2_for_post(
    client: MCPClient,
    post_id: str,
    mode: str,
    hint: str,
    existing_groups: List[CanonicalWorkGroup],
    *,
    catalog: Optional[Any] = None,
    official_catalog: Optional[Any] = None,
    post_fields: Optional[Dict[str, str]] = None,
    max_queries: int = 3,
    max_fetches: int = 3,
) -> Dict[str, Any]:
    """정확히 일치하는 로컬 단서를 먼저 풀고, 새 웹 단서는 제한된 수의 공식 페이지에서 검증한다."""
    query_budget = max(0, min(3, max_queries))
    fetch_budget = max(0, min(3, max_fetches))
    queries: list[str] = []
    decoded: list[str] = []
    relations: list[tuple[str, str]] = []
    found_urls: set[str] = set()
    fetched_urls: set[str] = set()
    verified: dict[str, dict] = {}
    snapshots: dict[str, dict] = {}
    character_needs_page: dict[str, dict] = {}
    candidates: dict[str, tuple[str, str]] = {}
    clue_urls: set[str] = set()
    serp_lookups: set[str] = set()
    search_hits = []
    first_product_urls: set[str] = set()
    supplement_clue = ""
    degraded = 0

    def add_snapshot(rows: list[dict], *, expected_title: str = "", expected_url: str = "", serp: bool = False) -> None:
        for row in rows:
            url = canonical_official_url(row.get("url") or "")
            if (not url or row.get("source_partition") != "official_platform_snapshot"
                    or (expected_url and expected_url != url)
                    or (expected_title and not exact_title_integrity_match(expected_title, row.get("title")))):
                continue
            item = {**row, "binding_verified": False}
            if serp:
                # 글쓴이가 준 링크가 아니라 검색 결과 페이지에서 찾은 링크다.
                item.update(match_type="t2_search_product_url", score=min(80.0, float(row.get("score") or 0)))
            if url not in snapshots or (not serp and snapshots[url]["match_type"] == "t2_search_product_url"):
                snapshots[url] = item
            found_urls.add(url)

    def lookup(title: str) -> bool:
        matched = False
        local = getattr(catalog, "by_title", {})
        for item in local.get(norm_compact(edition_text(title)), ()):
            url = canonical_official_url(item.get("url") or "")
            if url and item.get("binding_verified") and exact_title_integrity_match(title, item.get("title")):
                verified.setdefault(url, {**item, "score": max(132.0, item.get("score") or 0),
                                          "match_type": "t2_catalog_exact_title"})
                found_urls.add(url)
                clue_urls.add(url)
                matched = True
        if official_catalog is not None:
            matches = official_catalog.lookup_exact_title(title, limit=5)
            add_snapshot(matches, expected_title=title)
            for row in matches:
                url = canonical_official_url(row.get("url"))
                if url in snapshots and exact_title_integrity_match(title, snapshots[url]["title"]):
                    clue_urls.add(url)
                    matched = True
        return matched

    def lookup_character(name: str, pending: dict[str, dict]) -> bool:
        reverse = getattr(catalog, "lookup_character", None)
        rows = reverse(name) if reverse else []
        works = {(norm_compact(row["title"]), canonical_official_url(row.get("url"))) for row in rows}
        if 0 < len(works) <= 2:
            for row in rows:
                url = canonical_official_url(row.get("url"))
                if not url:
                    continue
                pending.setdefault(url, {**row, "score": 121.0, "match_type": "t2_character_lookup",
                                         "matched_surface": name, "t2_character_clue": name})
        return bool(rows)

    def verify(url: str, titles: list[str], query: str) -> None:
        nonlocal degraded
        if not url or url in fetched_urls or len(fetched_urls) >= fetch_budget:
            return
        found_urls.add(url)
        fetched_urls.add(url)
        try:
            fetched = client.fetch(url, max_length=2500)
        except Exception:
            degraded += 1
            return
        if not isinstance(fetched, dict) or any(fetched.get(k) for k in ("error", "fallback", "degraded")):
            degraded += 1
            return
        row = _verify_fetched_page(post_id, url, fetched, titles, query)
        if row:
            character_clue = verified.get(url, {}).get("t2_character_clue")
            if character_clue:
                row["t2_character_clue"] = character_clue
            verified[url] = row

    def query_hits(query: str, purpose: str) -> list[dict]:
        nonlocal degraded
        queries.append(query)
        hits, errors = _run_search_query(client, query, purpose)
        degraded += errors
        return hits

    def search(query: str, purpose: str) -> list[dict]:
        hits = query_hits(query, purpose)
        search_hits.extend(hits)
        for hit in hits:
            url = canonical_official_url(str(hit.get("url") or ""))
            if url:
                found_urls.add(url)
                candidates.setdefault(url, (str(hit.get("title") or ""), query))
                if official_catalog is not None and url not in serp_lookups:
                    serp_lookups.add(url)
                    add_snapshot(official_catalog.lookup_by_url(url), expected_url=url, serp=True)
        return hits

    title = hint if mode == "verify_existence" else clean_search_hint(hint)
    if mode == "verify_post_link":
        url = canonical_official_url(hint)
        verify(url, [], "post_product_link")
        if url in verified and official_catalog is not None:
            add_snapshot(official_catalog.lookup_by_url(url), expected_url=url)
    elif title:
        if mode == "verify_existence":
            for group in existing_groups:
                if group.title == hint:
                    for url in group.unverified_urls:
                        verify(url, [group.title], "direct_url_verify")
        if not verified:
            lookup(title)
        if not (verified or snapshots) and query_budget and len(fetched_urls) < fetch_budget:
            broad = f"{title} 웹소설"
            hits = search(broad, "official_title_verify")
            decoded, relations = _decode_search_leads(hits, title)
            local = getattr(catalog, "by_title", {})
            exact_titles = {lead for lead in decoded if lookup(lead)}
            people = {name for name, _ in relations}
            pending_people: dict[str, dict] = {}
            for name in dict.fromkeys([*(name for name, _ in relations), *decoded, title]):
                if (name not in exact_titles and not local.get(norm_compact(edition_text(name)))
                        and lookup_character(name, pending_people)):
                    people.add(name)
            if len(pending_people) <= 2:
                for url, row in pending_people.items():
                    if url not in verified:
                        target = verified if row.get("binding_verified") else character_needs_page
                        target[url] = row
                    found_urls.add(url)
                    clue_urls.add(url)
            decoded = [lead for lead in decoded if lead in exact_titles or lead not in people]
            leads = decoded + [title]

            def exact_lead(name: str) -> bool:
                return any(exact_title_integrity_match(name, lead) for lead in leads)

            # 검색 결과에는 맞는 상품과 경쟁하는 위키 단서가 함께 나올 수 있다.
            # SERP URL은 탐색 단서일 뿐 글이 인용한 링크가 아니다.
            resolved_lead = bool(clue_urls)
            post_text = "\n".join((post_fields or {}).get(ch, "") for ch in ("title", "body", "ocr"))
            needle = norm_compact(title)
            strong_urls = []
            for url, (headline, _) in candidates.items():
                page_title = clean_candidate_title(headline, url)
                product_title = snapshots.get(url, {}).get("title") or page_title
                exact = exact_title_integrity_match(product_title, title) or exact_title_integrity_match(page_title, title)
                prefix = (len(needle) >= 4 and needle in norm_compact(post_text)
                          and norm_compact(product_title).startswith(needle))
                full = norm_compact(product_title)
                direct = len(full) >= 4 and any(full in norm_compact(line) for line in post_text.splitlines())
                first_words = product_title.split()[:2]
                if len(first_words) == 2 and len(norm_compact("".join(first_words))) >= 5:
                    phrase = r"\s+".join(re.escape(w) for w in first_words)
                    prefix |= bool(re.search(r"(?<!\w)" + phrase + r"(?:은|는|이|가|을|를|의|도)?(?!\w)", post_text))
                if exact or prefix or direct:
                    strong_urls.append((not direct, not exact, url))
            if strong_urls:
                _, _, url = min(strong_urls)
                headline, source_query = candidates[url]
                verify(url, [headline], source_query)
                clue_urls.update(u for _, _, u in strong_urls if u in snapshots or u in verified)
                resolved_lead |= url in verified or url in snapshots

            # 첫 탐색에서 작품의 상품이 나오면 글쓴이의 짧은 단서를 조회할 몫을 남긴다.
            if mode == "discover_oov_hint" and len(queries) < query_budget:
                first_product_urls = set(candidates) | set(clue_urls)
                first_titles = list(decoded)
                first_titles.extend(clean_candidate_title(headline, url) for url, (headline, _) in candidates.items())
                for table in (character_needs_page, snapshots, verified):
                    first_titles.extend(row["title"] for row in table.values())
                if first_titles:
                    supplement_clue = _authored_relation_clue(title, post_fields or {}, first_titles)

            followups = []
            if decoded:
                followups.append((f'"{decoded[0]}"', "official_title_verify"))
            followups.extend([(f'"{title}"', "official_title_verify"), (broad, "platform_title_search")])
            if not resolved_lead:
                # 공식 제목이 정확히 일치하면 실제 페이지로 확인하는 즉시 탐색을 끝낼 수 있다.
                # 무관한 공식 URL 때문에 따옴표로 묶은 제목 검색이 밀려나면 안 된다.
                for query, purpose in followups:
                    for url, (headline, source_query) in candidates.items():
                        if exact_lead(clean_candidate_title(headline, url)):
                            verify(url, [headline], source_query)
                    if (any(exact_lead(r["title"]) for r in verified.values())
                            or len(queries) >= query_budget or len(fetched_urls) >= fetch_budget):
                        break
                    if supplement_clue and len(queries) == query_budget - 1 and first_product_urls:
                        break
                    if query not in queries or purpose == "platform_title_search":
                        search(query, purpose)

                def rank(url: str) -> tuple:
                    snippet = norm_compact(clean_candidate_title(candidates[url][0], url))
                    terms = [norm_compact(lead) for lead in leads]
                    related = bool(snippet and any(term and (term in snippet or snippet in term) for term in terms))
                    host = urlsplit(url).hostname or ""
                    platform_rank = 0 if host.endswith("novelpia.com") else 1 if host.endswith("munpia.com") else 2
                    return not exact_lead(clean_candidate_title(candidates[url][0], url)), not related, platform_rank, url

                if not any(exact_lead(r["title"]) for r in verified.values()):
                    pending = (url for url in candidates if url not in fetched_urls)
                    for url in sorted(pending, key=rank)[:fetch_budget - len(fetched_urls)]:
                        headline, source_query = candidates[url]
                        verify(url, [headline], source_query)

    products = {**character_needs_page, **snapshots, **verified}
    clue_urls.update(url for url, r in products.items() if any(
        exact_title_integrity_match(r["title"], lead) for lead in decoded))
    # 같은 결과 페이지에 있다는 것만으로는 동일성 충돌이 아니다. 이 힌트의 해석이 둘이거나
    # 같은 힌트를 가진 상품이 둘이면 실제로 경쟁할 수 있다.
    clue_keys = {work_title_key(t) for t in decoded}
    hint_key = norm_compact(title)
    local_rows = [row for group in existing_groups for row in group.rows]
    all_rows = [*character_needs_page.values(), *snapshots.values(), *verified.values()]
    fields = post_fields or {}
    authored_hint = any(surface_spans(fields.get(ch) or "", {norm_compact(title)}) for ch in ("title", "body"))
    for row in all_rows:
        # Wave 31 (U3): 검색이 이 상품에 대해 알려 준 내용을 버리지 않고 남긴다.
        row["t2_origin"] = True
        row_url = canonical_official_url(row.get("url") or "")
        own_hit = next((h for h in search_hits if row_url and canonical_official_url(str(h.get("url") or "")) == row_url), None)
        if own_hit:
            # Wave 31B: 검색 결과 snippet은 검색 문구이지 상품 소개글이 아니다. receipt용으로 별도 키에
            # 보관하고 소개글·태그 연결에는 쓰지 않는다.
            snippet = unescape(str(own_hit.get("snippet") or own_hit.get("content") or "")).strip()[:280]
            if snippet:
                row["t2_search_snippet"] = snippet
        if authored_hint:
            leads: list[dict] = []
            for hit in search_hits:
                excerpt = _decode_excerpt(hit, row, title, fields, decoded)
                source = str(hit.get("url") or "")
                if excerpt and all(source_identity(source) != source_identity(lead["source_url"]) for lead in leads):
                    leads.append({**excerpt, "source_url": source})
                if len(leads) == 3:
                    break
            if leads:
                row["t2_bridge_leads"] = leads
        rivals = _similar_t2_rivals(row, all_rows, fields)
        if rivals:
            row["t2_similar_title_rivals"] = rivals
        for index, lead in enumerate(decoded):
            if exact_title_integrity_match(row["title"], lead):
                evidence = None
                if authored_hint:
                    row["t2_decode_rank"] = index
                    evidence = next((e for hit in search_hits if (e := _decode_excerpt(hit, row, title, fields, decoded))), None)
                if not evidence:
                    evidence = next((e for hit in search_hits if (e := _character_excerpt(hit, row, fields))), None)
                if evidence:
                    row.update(t2_decode_rank=index, t2_web_decode=evidence)
                break
    if supplement_clue and len(queries) < query_budget:
        targets = [row for row in all_rows if canonical_official_url(row.get("url")) in first_product_urls
                   or any(exact_title_integrity_match(row["title"], d) for d in decoded)]
        if targets and not any(row.get("t2_web_decode") or row.get("t2_bridge_leads") for row in targets):
            evidence_sets = [_relation_leads(search_hits, row, supplement_clue, fields) for row in targets]
            if not any(evidence_sets):
                # 2차 검색 결과는 근거로만 쓴다. 상품, snippet, 가져온 메타데이터를 추가할 수 없다.
                hits = query_hits(f"{supplement_clue} 웹소설", "official_title_verify")
                evidence_sets = [_relation_leads(hits, row, supplement_clue, fields) for row in targets]
            for row, leads in zip(targets, evidence_sets):
                if leads:
                    row["t2_bridge_leads"] = leads
                    row["t2_web_decode"] = leads[0]
                    for index, candidate in enumerate(decoded):
                        if exact_title_integrity_match(row["title"], candidate):
                            row["t2_decode_rank"] = index
                            break
    ranked_rows = mark_decoded_phrase(all_rows, local_rows, fields, hint, decoded)
    groups, _ = group_canonical_works([*ranked_rows, *local_rows], post_id, post_fields=post_fields)
    visible = {work_title_key(g.title) for g in groups[:MAX_T1_CANDIDATES]}
    omitted = {work_title_key(g.title) for g in groups[MAX_T1_CANDIDATES:]} - visible
    competitors = set()
    for table in (character_needs_page, snapshots, verified):
        for url, row in table.items():
            if url not in clue_urls:
                continue
            people = sorted({name for name, work in relations if exact_title_integrity_match(row["title"], work)})
            if people:
                row["wiki_character_leads"] = people
            key = work_title_key(row["title"])
            rivals = set()
            if key in visible:
                for other_url in clue_urls - {url}:
                    if other_url not in products:
                        continue
                    other = products[other_url]["title"]
                    rival_key = work_title_key(other)
                    if rival_key not in omitted:
                        continue
                    if ({key, rival_key} <= clue_keys or
                            (len(hint_key) >= 2 and all(hint_key in v for v in (key, rival_key)))):
                        rivals.add(other)
            if rivals:
                row["competing_same_clue_titles"] = sorted(rivals)
                competitors.update([row["title"], *rivals])
    return {
        "post_id": post_id, "mode": mode, "hint": hint, "queries": queries,
        "fetches": len(fetched_urls), "degraded": degraded, "verified_rows": list(verified.values()),
        "snapshot_rows": list(snapshots.values()), "decoded_titles": decoded,
        "unverified_character_rows": list(character_needs_page.values()),
        "official_urls_found": sorted(found_urls), "t2_degraded": degraded,
        "t2_snapshot_hits": len(snapshots),
        "competing_same_clue_titles": sorted(competitors),
        "fetched_meta": {canonical_official_url(r.get("url") or ""): r["t2_fetched_meta"]
                         for r in all_rows if r.get("t2_fetched_meta")},
        "bridge_leads": {canonical_official_url(r.get("url") or ""): r["t2_bridge_leads"]
                         for r in all_rows if r.get("t2_bridge_leads")},
    }
