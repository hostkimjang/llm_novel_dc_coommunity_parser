"""글 하나에 대한 Hybrid M3 최종 결정과 근거를 읽기 전용으로 투영한다."""
from __future__ import annotations

from collections import Counter, defaultdict
import json
import re
import unicodedata

from .uev_verifier import _reject_constant, _unique_object
from .work_entity_graph import edition_and_title
from .metadata_gate import (
    _url_product_id, is_series_modification_source, official_product_platform,
    product_publication_day, publication_day, series_modification_fields,
)

MISSING_DATE = "D_missing_prior_date"
WEAK_CUE = "S_weak_cue"
MISMATCH = "A_u1_title_author_mismatch"
PRIORITY = (MISMATCH, MISSING_DATE, WEAK_CUE)
OWNED = "owned_first_episode_row"
REGISTRATION = "page_label:작품등록일"
QUEUE_NAMES = ("product_default", "product_simplified", "work_s")
# Wave 45 (P0-1): 작품 판정은 유지하고 상품 링크, 간소 검수 경로, 첫 회차 배지만
# 글별 검수까지 미룬다. 파이프라인이 이 줄을 쓰고 리플레이도 같은 줄을 읽는다.
STORE_USE_MISMATCH = "store_consumption_mismatch_defer"
COMMENT_PAYMENT_UNCERTAIN = "comment_payment_store_uncertainty_defer"
STORE_RELEASE_CONFLICT = "store_release_or_subscription_conflict_defer"
EDITION_PLATFORM_CONFLICT = "webtoon_platform_edition_conflict_defer"
LLM_STORE_CONFLICT_DEFER = "llm_store_conflict_defer"
LLM_EDITION_CONFLICT_DEFER = "llm_edition_conflict_defer"
LLM_PRODUCT_UNCERTAIN_DEFER = "llm_product_uncertain_defer"
DEFER_UNRECOGNIZED = "product_defer_unrecognized"
PRODUCT_DEFER_PREFIX = "product_defer="
PRODUCT_DEFER_GATES = (STORE_USE_MISMATCH, COMMENT_PAYMENT_UNCERTAIN, STORE_RELEASE_CONFLICT,
                       EDITION_PLATFORM_CONFLICT, LLM_STORE_CONFLICT_DEFER, LLM_EDITION_CONFLICT_DEFER,
                       LLM_PRODUCT_UNCERTAIN_DEFER, DEFER_UNRECOGNIZED)
# 주소가 다르면 교체다. 이 행이 받은 승인은 이어받지 않는다.
REPLACEMENT_REQUIRES = ("u1_receipt", "uev_approval", "prior_date", "edition_format")
# Wave 45 (P0-2): 검수용 표시일 뿐이다. 공개 여부도 등급도 바꾸지 않는다.
SHORT_SURFACE_COLLISION = "short_surface_collision_risk"
_COLLISION_JOINT = frozenset({"no_headline_surface", "ambiguous_shared_alias", "competing_same_clue_titles"})
_COLLISION_SHORT = frozenset({"short_title_unresolved", "short_abbrev_only"})
_QUEUE_ORDER = (*PRODUCT_DEFER_GATES, *PRIORITY)
_REPLACEMENT_MARKERS = frozenset({
    "store_edition_rebound", "edition_serial_rebound", "listing_replacement", "store_cue_listing",
    "store_not_launched_listing", "explicit_author_listing", "explicit_author_listing_switch",
    "verified_alias_listing",
})


def _normalize(text):
    return re.sub("[^가-힣a-z0-9]", "", str(text or "").lower())


_SERIES_NOVEL_PREFIX = "https://series.naver.com/novel/detail.series?productNo="
_BADGE_SOURCES = ("official_v3", "work_entity_graph", "official_v3+work_entity_graph")
_BADGE_KEYS = {"url", "title", "author", "source", "format", "binding_verified"}
_VERIFICATION_FLAGS = ("binding_verified", "verified")
_MISSING_U1 = object()
_NON_SERIAL_BADGE = re.compile(
    r"\[(?:독점|완결|연재)\]|웹툰|webtoon|만화|코믹|오디오북|오디오드라마|드라마cd|사운드트랙|단행본|전자책|이북|e-?(?:북|book)|"
    r"합본|세트|\d+권|구판|초판|개정판|특별판|완전판|외전|무삭제|(?<![a-z])(?:ost|bgm)(?![a-z])")


def _non_serial_badge_title(title):
    if not isinstance(title, str):
        return False
    folded = unicodedata.normalize("NFKC", title).casefold()
    return (edition_and_title(folded)[0] != "serial" or bool(_NON_SERIAL_BADGE.search(folded))
            or bool(_NON_SERIAL_BADGE.search(re.sub(r"\s+", "", folded))))


def graph_verification_flags(item):
    return {key: getattr(item, key) for key in _VERIFICATION_FLAGS if hasattr(item, key)}


def series_badge_base(url, receipt, *sources):
    """정규 소설 상세 URL이고 정해진 접미사가 정확히 하나일 때만 해당한다."""
    prefix = _SERIES_NOVEL_PREFIX
    if not isinstance(url, str) or not url.startswith(prefix) or not isinstance(receipt, dict):
        return None
    number = url[len(prefix):]
    author, title = receipt.get("author"), receipt.get("verified_display_title")
    if (not number.isascii() or not number.isdecimal() or number.startswith("0")
            or receipt.get("official_url") != url or not isinstance(author, str) or not author.strip()
            or not isinstance(title, str) or not title.endswith(" [독점]") or title.count("[독점]") != 1):
        return None
    base = title.removesuffix(" [독점]")
    if not base or base.strip() != base or _non_serial_badge_title(base):
        return None
    if any(key in receipt and receipt[key] != title for key in ("title", "official_title", "display_title")):
        return None
    for source in (receipt, *sources):
        if source is None:
            continue
        if not isinstance(source, dict):
            return None
        # 값이 없을 때만 중립으로 본다. 명시된 값을 형제 상품이나 URL로 고치지 않는다.
        if "product_id" in source:
            value = source["product_id"]
            if not isinstance(value, str) or value.strip() != number:
                return None
        if (any(key in source and source[key] is not True for key in _VERIFICATION_FLAGS)
                or any(key in source and source[key] != url for key in ("url", "canonical_url", "official_url"))
                or any(key in source and source[key] not in (title, base)
                       for key in ("title", "official_title", "verified_display_title", "display_title"))
                or source.get("format", "serial") != "serial"
                or source.get("edition_format", "serial") != "serial"
                or source.get("edition_kind", "novel") != "novel"
                or source.get("platform", "naver_series") != "naver_series"
                or ("author" in source and source["author"] not in (author, author.strip()))):
            return None
        if "authors" in source:
            authors = source["authors"]
            if (not isinstance(authors, (list, tuple)) or not authors
                    or any(item != author.strip() for item in authors)):
                return None
    return base


def corroborated_series_title(url, receipt, evidence, *context):
    """배지 없는 이름은 같은 상품의 L2·그래프 제목과 저자 표기로만 입증할 수 있다."""
    base = series_badge_base(url, receipt, *context)
    if not base:
        return None
    found = False
    for row in evidence:
        if row is None or row == {}:
            continue
        if not isinstance(row, dict):
            return None
        if any(key in row and (not isinstance(row[key], str) or not row[key].strip())
               for key in ("url", "canonical_url")):
            return None
        if url not in (row.get("canonical_url"), row.get("url")):
            continue
        if not series_badge_base(url, receipt, row) or "title" not in row or "authors" not in row:
            return None
        found |= row["title"] == base
    return base if found else None


def series_badge_corroboration(url, title, receipt, product, listing, *context):
    """배지 없는 제목을 정확히 제공한 독립 출처만 남긴다."""
    evidence = (product, listing)
    if not isinstance(title, str) or corroborated_series_title(url, receipt, evidence, *context) != title:
        return None
    sources = [name for name, row in zip(_BADGE_SOURCES[:2], evidence)
               if row and row.get("canonical_url", row.get("url")) == url and row.get("title") == title]
    return {"url": url, "title": title, "author": receipt["author"].strip(),
            "source": "+".join(sources), "format": "serial", "binding_verified": True}


def _saved_series_match(proof, url, title, receipt, saved, listing):
    """저장된 투영은 배지 일치를 거부할 수 있지만 빠진 근거를 채울 수는 없다."""
    if (not isinstance(saved, dict) or not isinstance(proof, dict) or proof.keys() - {"verified"} != _BADGE_KEYS
            or proof["binding_verified"] is not True or proof["format"] != "serial"
            or proof["source"] not in _BADGE_SOURCES or proof["url"] != url
            or proof["title"] != title or not isinstance(proof["author"], str)
            or saved.get("official_url") != url or saved.get("u1_url") != url):
        return False
    base = series_badge_base(url, receipt, proof, saved, listing)
    return bool(base and base == title and proof["author"] == receipt["author"].strip()
                and (not listing or "authors" in listing))


def _receipt(lines):
    for line in lines:
        if line.startswith("u1_verified_receipt="):
            try:
                data = json.loads(line.partition("=")[2])
            except (ValueError, RecursionError):
                return {}
            return data if isinstance(data, dict) else {}
    return {}


def _consistent_badge_receipts(url, receipt, explicit, lines):
    """두 번째 U1은 배지 예외를 거부할 수 있지만 빠진 1차 근거를 채울 수는 없다."""
    title, author = receipt["verified_display_title"], receipt["author"]

    def agrees(item):
        return (series_badge_base(url, item) is not None
                and item["author"] == author
                and item["verified_display_title"] == title)

    if explicit is not _MISSING_U1 and not agrees(explicit):
        return False
    for line in lines:
        if line.startswith("u1_verified_receipt="):
            try:
                item = json.loads(line.partition("=")[2], object_pairs_hook=_unique_object,
                                  parse_constant=_reject_constant)
            except (ValueError, RecursionError):
                return False
            if not agrees(item):
                return False
    return True


def _strong_cue(triggers, confirmed):
    if confirmed and not triggers:
        return False
    return not any(t == "no_headline_surface" or t.startswith("single_") for t in triggers)


# Wave 49. 약한 단서 하나와 함께 올 수 있는 것은 감사를 마친 이 플래그뿐이다.
# 새 위험 플래그도 S와의 상호작용을 검토하기 전까지 거절한다.
_S_COMPANIONS = frozenset({
    "official_platform_snapshot", "multiple_grounded_candidates", "comment_evidence",
    "comparison_or_meta_cue", "image_dependent_short_body", "headline_surface_compared",
    "l1_direct_no_story_anchor", "l1_fastpass_uncorroborated", "headline_missing_work_surface",
    "author_identity_or_gallery_meta_cue", "body_only_alias_no_reading_relation",
    "u2_bypass_hint:body_only_alias_predecided", "u2_bypass_hint:headline_surface_fastpass",
    "candidate_source_l2", "candidate_source_t2", "t2_discovery",
})
_S_PREFIX = "s_corroboration="
_S_SIGNALS = {"C1": {"terms", "character"}, "C2": {"title", "url"}, "C3": {"character"}}


def corroboration_rules(lines):
    """공용 자격 검사. 실시간 호출자는 긍정 표기까지 따로 입증해야 한다."""
    def single(key):
        records = [line for line in lines if line.startswith(key)]
        return records[0][len(key):] if len(records) == 1 else ""

    if (not all(isinstance(line, str) for line in lines)
            or lines.count("uev_confirmed") != 1 or single("uev_identity=") != "matched"
            or single("uev_attr=") != "match" or product_defer_reason(lines)
            or any(line.startswith(("uev_blocked", "uev_risk_flags_truncated", "series_subtitle_homonym"))
                   for line in lines)):
        return ()
    role = single("uev_discourse=")
    if role not in {"primary_story", "primary_work_meta"}:
        return ()
    items = single("uev_triggers=").split(",")
    flags = set(items)
    if len(flags) != len(items):
        return ()
    weak = flags - _S_COMPANIONS
    story = role == "primary_story"
    if weak == {"no_headline_surface"}:
        c1 = not flags & {"headline_missing_work_surface", "l1_fastpass_uncorroborated",
                          "author_identity_or_gallery_meta_cue"}
        return (("C1",) if c1 else ()) + (("C2",) if story else ())
    if (weak == {"single_character_sole_grounding"} and story
            and not flags & {"t2_discovery", "candidate_source_t2", "candidate_source_l2"}
            and not _uev_context(lines, tiered=True)[1]
            and not any(line.startswith(("t2_character_lookup", "direct_url_preserved",
                                         "zero_stub_alternative", "pre_post_listing", "l1_product_rebound"))
                        for line in lines)):
        return ("C3",)
    return ()


def _corroborated(lines, url, receipt, confirmed, saved):
    # JSON 출력은 확인 여부를 reason_lines에, 승인된 URL을 product_tier에 담는다.
    if confirmed is not True or not isinstance(lines, (list, tuple)) or not all(isinstance(x, str) for x in lines):
        return False
    markers = [x for x in lines if "s_corroboration" in x]
    if len(markers) != 1 or any(len(x.splitlines()) != 1 or x.endswith(("\r", "\n")) for x in lines):
        return False
    if saved is not None and (saved.get("u1_url") != url or saved.get("uev_approved_url") != url
                              or saved.get("official_url") != url):
        return False
    for key in ("uev_identity", "uev_attr", "uev_confirmed", "uev_discourse", "uev_triggers", "u1_verified_receipt"):
        if sum(bool(re.search(r"(?m)^\s*" + key, x)) for x in lines) != 1:
            return False
    try:
        raw = next(x.partition("=")[2] for x in lines if x.startswith("u1_verified_receipt="))
        if json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant) != receipt:
            return False
    except (StopIteration, ValueError, RecursionError):
        return False
    return any(markers[0] == f"{_S_PREFIX}v1:{rule};url={url};signal={signal}"
               for rule in corroboration_rules(lines) for signal in _S_SIGNALS[rule])


def product_defer_reason(lines):
    """기록된 보류 코드. 읽을 수 없는 기록도 보류로 처리한다."""
    codes = [line[len(PRODUCT_DEFER_PREFIX):].partition(";")[0].strip()
             for line in lines if isinstance(line, str) and line.startswith(PRODUCT_DEFER_PREFIX)]
    if not codes:
        return None
    return next((gate for gate in PRODUCT_DEFER_GATES[:-1] if gate in codes), DEFER_UNRECOGNIZED)


def short_surface_collision(triggers):
    """제목에 표기 없음, 공유 별칭, 같은 단서의 경쟁작, 풀리지 않은 짧은 표기가 모두 겹친 경우."""
    return _COLLISION_JOINT <= set(triggers) and bool(_COLLISION_SHORT & set(triggers))


def _uev_context(lines, *, tiered):
    triggers = {item.strip() for line in lines if line.startswith("uev_triggers=")
                for item in line.partition("=")[2].split(",") if item.strip()}
    markers = triggers | {line.partition(":")[0] for line in lines}
    # 등급 도입 전 스냅샷은 이 옛 전환의 승인 URL을 저장하지 않았다.
    rebound = bool(markers & _REPLACEMENT_MARKERS) or (
        tiered and bool(markers & {"pre_post_listing", "pre_post_listing_switch", "l1_product_rebound"}))
    return triggers, rebound, "store_edition_rebound" in markers


def _date_fields(posted, product, receipt):
    """글보다 앞선 날짜가 없어도 실제 출처는 남긴다. 형제 상품의 날짜는 빌리지 않는다."""
    modified = series_modification_fields(receipt) or series_modification_fields(product)
    l2 = product_publication_day(product)
    day = product_publication_day(receipt)
    episode = publication_day(receipt.get("first_episode_published_at"))
    source = receipt.get("first_published_source")
    ep_source = receipt.get("first_episode_published_source")
    if is_series_modification_source(ep_source):
        episode = None
    owned = bool(day and day == episode and source == ep_source == OWNED)
    if not owned and source != REGISTRATION:
        day = None
    prior_u1 = bool(posted and day and day < posted)
    prior_l2 = bool(posted and l2 and l2 < posted)
    if not day or (prior_l2 and not prior_u1):
        day, source = l2, "l2:first_published_at" if l2 else None
    return {
        "prior_date_verified": prior_u1 or prior_l2,
        "first_episode_verified": owned and prior_u1,
        "first_published_at": day.isoformat() if day else None,
        "date_evidence_source": source or modified.get("modified_date_source"),
        "first_episode_published_at": episode.isoformat() if episode else None,
        "first_episode_published_source": ep_source if episode else None,
        "l2_first_published_at": l2.isoformat() if l2 else None,
        "modified_date_only": bool(modified and not (day or episode)),
        "modified_date": modified.get("modified_date"),
        "modified_date_source": modified.get("modified_date_source"),
    }


def graph_listing(graph, url):
    """조회 과정에서 별칭이 정규화될 수 있다. 상품이 정확히 일치해야 G를 인정한다."""
    if graph is None or not url:
        return None
    work = graph.resolve_by_url(url)
    if work:
        for item in graph.get_listings(work.canonical_work_id):
            if item.canonical_url == url:
                return {"canonical_url": url, "canonical_work_id": work.canonical_work_id,
                        "title": getattr(item, "raw_title", None),
                        "authors": list(item.authors), "edition_format": item.edition_format,
                        "platform": item.platform, "product_id": item.product_id, **graph_verification_flags(item)}
    return None


def classify_output_tiers(*, publish_allowed, binding_action, official_title, official_url,
                          created_at, reason_lines=(), u1_verified_receipt=_MISSING_U1, uev_confirmed=False,
                          uev_approved_url=None, l2_product=None, listing=None, saved_product=None,
                          saved_series_badge=None):
    """D, E, S, A, G를 계산한다. 정답 라벨을 읽거나 계약을 바꾸거나 저장소를 열지 않는다."""
    url = official_url if isinstance(official_url, str) and official_url.strip() else None
    lines = [line for line in reason_lines or () if isinstance(line, str)]
    original = u1_verified_receipt if isinstance(u1_verified_receipt, dict) else _receipt(lines)
    receipt = original if url and original.get("official_url") == url else {}
    # 날짜·작품 투영에서 잘못된 URL이 버려지기 전에 전달받은 근거를 검증한다.
    badge_evidence = (l2_product, listing)
    product = l2_product if isinstance(l2_product, dict) else {}
    if not url or product.get("canonical_url", product.get("url")) != url:
        product = {}
    listing = listing if isinstance(listing, dict) and url and listing.get("canonical_url") == url else {}
    work_id = listing.get("canonical_work_id") or None
    posted = publication_day(created_at)
    dates = _date_fields(posted, product, receipt)
    prior = dates["prior_date_verified"]
    triggers, rebound, store_rebound = _uev_context(lines, tiered=uev_approved_url is not None)
    requires_approval = rebound or uev_approved_url is not None or bool(uev_confirmed)
    strong = _strong_cue(triggers, requires_approval or uev_confirmed or "uev_confirmed" in lines)
    author = receipt.get("author")
    author = author.strip() if isinstance(author, str) else ""
    title = _normalize(official_title)
    display = receipt.get("verified_display_title")
    match = bool(author and title and isinstance(display, str) and _normalize(display) == title)
    # 그래프 상품 없이 저장된 상품은 edition_format을 null로 투영한다.
    badge_product = {} if saved_product is None else saved_product
    if (saved_product and not listing and "edition_format" in saved_product
            and saved_product["edition_format"] is None):
        badge_product = {key: value for key, value in saved_product.items() if key != "edition_format"}
    # 배지 제거가 거부되면 비교하는 양쪽에 원래 배지가 남아 있을 수 있다.
    if (match and url.startswith(_SERIES_NOVEL_PREFIX)
            and display.endswith(" [독점]")):
        match = bool(series_badge_base(url, receipt, product, listing, badge_product, {"official_title": official_title}))
    elif not match and title:
        # 제안 제목도, 저장된 날짜·ID 투영도 제목을 입증하지 못한다.
        if saved_series_badge is not None:
            match = _saved_series_match(saved_series_badge, url, official_title, receipt, badge_product, listing)
        else:
            raw_listing = badge_evidence[1]
            if not raw_listing or (isinstance(raw_listing, dict) and "canonical_url" in raw_listing):
                base = corroborated_series_title(url, receipt, badge_evidence, badge_product)
                match = bool(base and official_title == base)
        if match:
            match = _consistent_badge_receipts(url, receipt, u1_verified_receipt, lines)
    authors = [author] if author else []
    if work_id:
        credits_list = listing.get("authors")
        authors = list(credits_list) if isinstance(credits_list, (list, tuple)) else []
    credits = sorted(set(filter(None, map(_normalize, authors))))
    author_key = "|".join(credits) or (f"unknown:{url}" if url else None)
    work_key = f"{work_id}:{author_key}" if work_id else (f"url:{url}" if url else None)
    # 바뀌지 않은 로컬 상품은 페이지를 가져오지 않아도 승인할 수 있다. receipt가 있으면
    # 같은 URL에 결속돼야 하고, 교체에는 receipt가 반드시 필요하다.
    has_u1 = ((u1_verified_receipt is not _MISSING_U1 and u1_verified_receipt is not None)
              or any(line.startswith("u1_verified_receipt=") for line in lines))
    targets = [line.rpartition("->")[2] for line in lines if line.startswith("store_edition_rebound:")]
    if requires_approval and (not url or url != uev_approved_url
                              or ((rebound or has_u1) and url != original.get("official_url"))
                              or (store_rebound and (not targets or any(target != url for target in targets)))):
        binding_action = "hold"
    active = bool(publish_allowed is True and binding_action == "keep" and url and official_title)
    defer = product_defer_reason(lines) if active else None
    # 이 표시는 공개 여부를 따른다. 그래서 등급 도입 전 행을 결속 없이 리플레이해도 유지된다.
    collision = publish_allowed is True and short_surface_collision(triggers)
    has_corroboration = any("s_corroboration" in line for line in lines)
    if has_corroboration:
        strong = bool(active and match and not defer and uev_approved_url == url
                      and _corroborated(reason_lines, url, receipt, uev_confirmed, saved_product))
    if active and saved_product:
        saved_tier = saved_product.get("tier", "tier1_auto")
        public = saved_product.get("product_link_public", url)
        if (not isinstance(saved_tier, str) or saved_tier not in ("tier1_auto", "tier2_review", "not_applicable")
                or not _saved_urls_match(saved_product, url)
                or (prior and strong and match and not defer and (saved_tier != "tier1_auto" or public is None))):
            defer = DEFER_UNRECOGNIZED
    if has_corroboration and defer:
        strong = False
    product_auto = active and prior and strong and match and not defer
    work_auto = active and strong
    failed = None
    if publish_allowed is True and not active:
        failed = "store_rebind_or_hold"
    elif active:
        if not prior:
            failed = MISSING_DATE
        elif not strong:
            failed = WEAK_CUE
        elif not match:
            failed = MISMATCH
        elif defer:
            failed = defer

    def tier(auto):
        return "tier1_auto" if auto else "tier2_review" if active else "not_applicable"

    return {
        "work_attribution": {
            "tier": tier(work_auto), "tier_policy": "work_s",
            "work_id_bound": bool(work_id), "canonical_work_id": work_id,
            "provisional_title_only": not work_id, "official_title": official_title,
            "authors": authors, "strong_cue": strong, "u1_title_author_match": match,
            "work_s_and_g_eligible": work_auto and bool(work_id),
            "work_s_and_a_eligible": work_auto and match,
        },
        "product_tier": {
            "tier": tier(product_auto), "official_url": url,
            "product_link_public": url if product_auto else None,
            "platform": product.get("platform", listing.get("platform", official_product_platform(url) if url else None)),
            "product_id": product.get("product_id", listing.get("product_id", _url_product_id(url) if url else None)),
            "edition_format": listing.get("edition_format"),
            "u1_url": original.get("official_url"), "uev_approved_url": uev_approved_url,
            "post_date": posted.isoformat() if posted else None,
            "simplified_ds_eligible": active and prior and strong and not defer,
            "first_episode_badge_eligible": work_auto and match and dates["first_episode_verified"] and not defer,
            **dates,
        },
        "review_queue": {
            "binding_action": binding_action, "first_failed_gate": failed,
            "in_work_queue": active and not work_auto, "in_product_queue": active and not product_auto,
            "batch_url_key": url, "batch_work_key": work_key, "batch_author_key": author_key,
            "product_defer_reason": defer,
            "replacement_requires": list(REPLACEMENT_REQUIRES) if defer else [],
            "short_surface_collision_risk": collision,
            "review_risk_reason": SHORT_SURFACE_COLLISION if collision else None,
            "auto_reapprove_blocked": bool(collision or defer),
        },
    }


def _binding_action(url, binding, final, embedded, queue):
    """전달받은 결속은 저마다 최종 URL을 입증해야 한다. 보류가 하나라도 있으면 보류한다."""
    action = None
    for record, field in ((binding, "receipt"), (final, "url"), (embedded, "url"), (queue, "batch_url_key")):
        if record is None:
            continue
        if not isinstance(record, dict):
            return "hold"
        action = record.get("action", record.get("binding_action"))
        if action != "keep":
            return action
        receipt = record.get("receipt", {})
        if (not isinstance(receipt, dict) or receipt.get("action", "keep") != "keep"
                or ("receipt" in record and receipt.get("url") != url)):
            return "hold"
        bound = receipt.get("url") if field == "receipt" else record.get(field)
        if (not bound or bound != url or record.get("url", url) != url or record.get("batch_url_key", url) != url
                or record.get("binding_action", "keep") != "keep"):
            return "hold"
    return action


def _stored_reason_lines(identity):
    """걸러내기 전에 저장된 기록을 확인한다. 줄이 없어졌다는 이유로 저장된 상품 보류를 풀지 않는다."""
    records = identity.get("reason_lines", ())
    if not isinstance(records, (list, tuple)):
        records = (None,)
    lines = [line for line in records if isinstance(line, str)]
    corrupt = len(lines) != len(records)
    markers = []
    for line in lines:
        match = re.search(r"(?m)^\s*(product_defer|llm_product_align)\b", line)
        if not match:
            continue
        prefix = match[1] + "="
        if not line.startswith(prefix) or line.splitlines() != [line] or prefix in markers:
            corrupt = True
            break
        markers.append(prefix)
    code = product_defer_reason(lines)
    if "llm_product_align=" in markers:
        # 검증기도 이 모듈의 게이트 이름을 쓰므로 순환 import를 피해 늦게 import한다.
        from .product_alignment_verifier import ALIGNMENT_SCHEMA, _GATES, alignment_notes, invalid_alignment
        try:
            raw = next(line.partition("=")[2] for line in lines if line.startswith("llm_product_align="))
            receipt = json.loads(raw, object_pairs_hook=_unique_object)
            fields = ALIGNMENT_SCHEMA["properties"]
            # 생성에 실패하면 손상된 receipt가 아니라 정해진 형식의 불확실 receipt가 남는다.
            uncertain = next(alignment_notes(invalid_alignment(""), ""))
            if (not isinstance(receipt, dict)
                    or (receipt.get("valid") is not True and "llm_product_align=" + raw != uncertain)
                    or set(receipt) != (set(fields) - {"evidence_summary"}) | {"summary_60chars", "valid"}
                    or not isinstance(receipt["summary_60chars"], str) or len(receipt["summary_60chars"]) > 60
                    or any(receipt[k] not in rule["enum"] for k, rule in fields.items() if "enum" in rule)
                    or _GATES.get(receipt["verdict"]) != code):
                corrupt = True
        except (ValueError, TypeError, RecursionError):
            corrupt = True
    queue = identity.get("review_queue", {})
    saved = identity.get("product_tier", {})
    if not all(isinstance(obj, dict) for obj in (saved, queue, identity.get("work_attribution", {}))):
        corrupt = True
    elif "review_queue" not in identity and saved.get("product_link_public", "") is None:
        corrupt = True
    # 코드만 남은 스냅샷에도 이를 뒷받침하는 저장된 보류가 있을 수 있다.
    if ("llm_product_align=" not in markers
            and code in (LLM_STORE_CONFLICT_DEFER, LLM_EDITION_CONFLICT_DEFER, LLM_PRODUCT_UNCERTAIN_DEFER)
            and (not isinstance(queue, dict) or queue.get("product_defer_reason") != code)):
        corrupt = True
    # 짧은 표기 충돌은 상품과 별개로 재승인을 막을 수 있다.
    blocked = isinstance(queue, dict) and (
        queue.get("product_defer_reason") is not None or queue.get("first_failed_gate") in PRODUCT_DEFER_GATES
        or (queue.get("auto_reapprove_blocked") is True and queue.get("short_surface_collision_risk") is not True))
    if isinstance(queue, dict) and queue.get("product_defer_reason") not in (None, code):
        corrupt = True
    if corrupt or (blocked and code is None):
        lines = [line for line in lines if not line.startswith(PRODUCT_DEFER_PREFIX)]
        lines.append(PRODUCT_DEFER_PREFIX + DEFER_UNRECOGNIZED)
    return lines


def _saved_urls_match(saved, url):
    if saved.get("tier") == "tier1_auto" and saved.get("product_link_public") is None:
        return False
    for field in ("official_url", "u1_url", "uev_approved_url", "product_link_public"):
        value = saved.get(field)
        if field not in saved or (value is None and field != "official_url"):
            continue
        if not isinstance(value, str) or value != url:
            return False
    return True


def classify_row(row, *, binding=None, l2_lookup=None, u6_lookup=None):
    """저장된 M3 출력을 리플레이한다. 등급 도입 전 파일에는 당시의 외부 결속을 함께 넘길 수 있다."""
    identity = row.get("analysis_result", row)["identity"]
    decision = identity["promotion_decision"] or {}
    primary = identity.get("primary_work") or identity.get("novel_identity") or {}
    url = primary.get("heretic_url") or decision.get("official_url")
    title = primary.get("official_title") or decision.get("official_title")
    saved = identity.get("product_tier")
    saved = saved if isinstance(saved, dict) else {}
    work = identity.get("work_attribution")
    work = work if isinstance(work, dict) else {}
    queue = identity.get("review_queue")
    diagnostics = (identity.get("search_health") or {}).get("retrieval_diagnostics")
    diagnostics = diagnostics if isinstance(diagnostics, dict) else {}
    action = _binding_action(url, binding, diagnostics.get("final_binding"),
                             identity.get("store_binding"), queue if isinstance(queue, dict) else None)
    if decision.get("official_url") not in (None, url) or decision.get("official_title") not in (None, title):
        action = "hold"
    approved = identity.get("uev_approved_url", saved.get("uev_approved_url"))
    lines = _stored_reason_lines(identity)
    triggers, rebound, store_rebound = _uev_context(lines, tiered=bool(saved))
    switch = identity.get("store_edition_rebound")
    confirmed = identity.get("uev_confirmed") or "uev_confirmed" in lines
    # 저장된 URL 하나만 어긋난 것은 상품 투영이 손상된 것이지, 이 공개가 UEV를
    # 거쳤다는 근거가 아니다. 실제 승인 보류는 여전히 우선한다.
    if (not (confirmed or triggers or rebound or switch or identity.get("uev_approved_url") is not None)
            and approved != url):
        approved = None
    if decision.get("publish_allowed") and (
            approved is not None or rebound or switch
            or (saved and (confirmed or triggers))):
        if (not url or approved != url or saved.get("uev_approved_url") != url
                or saved.get("official_url") != url or saved.get("u1_url") not in (None, url)
                or (rebound and saved.get("u1_url") != url)
                or (switch and not store_rebound)
                or (isinstance(switch, dict) and switch.get("url") != url)):
            action = "hold"
    l2 = listing = None
    badge = None
    if decision.get("publish_allowed") and url:
        if (l2_lookup is None and u6_lookup is None and work.get("official_title") == title
                and primary.get("official_title", title) == decision.get("official_title", title) == title
                and primary.get("heretic_url", url) == decision.get("official_url", url) == url):
            badge = diagnostics.get("series_badge_corroboration")
        if l2_lookup:
            l2 = l2_lookup(url)
        elif saved.get("official_url") == url:
            l2 = {"canonical_url": url, "first_published_at": saved.get("l2_first_published_at"),
                  "first_published_source": saved.get("l2_first_published_source"),
                  "modified_date": saved.get("modified_date"), "modified_date_source": saved.get("modified_date_source")}
        if u6_lookup:
            listing = u6_lookup(url)
        elif saved.get("official_url") == url and work.get("work_id_bound"):
            listing = {**saved, "canonical_url": url, "canonical_work_id": work["canonical_work_id"],
                       "authors": work.get("authors")}
    replay_confirmation = identity.get("uev_confirmed")
    if any("s_corroboration" in line for line in lines):
        replay_confirmation = (identity.get("uev_confirmed", True) is True and "uev_confirmed" in lines
                               and work.get("u1_title_author_match") is True)
    return classify_output_tiers(
        publish_allowed=decision.get("publish_allowed"), binding_action=action,
        official_title=title, official_url=url, created_at=row.get("created_at") or saved.get("post_date"),
        reason_lines=lines, u1_verified_receipt=identity.get("u1_verified_receipt", _MISSING_U1),
        uev_confirmed=replay_confirmation, uev_approved_url=approved,
        l2_product=l2, listing=listing, saved_product=saved,
        saved_series_badge=badge,
    )


def _batch(rows):
    """보류 상품, A만 해당하는 행, 날짜 누락, 약한 단서 순서다. 판정을 여러 행이 공유하지 않는다."""
    rows.sort(key=lambda item: _QUEUE_ORDER.index(item["first_failed_gate"]))
    urls, works = defaultdict(list), defaultdict(list)
    for item in rows:
        urls[item["batch_url_key"]].append(item["key"])
        works[item["batch_work_key"]].append(item["key"])
    return {
        "row_count": len(rows), "url_count": len(urls), "work_count": len(works),
        "author_count": len({r["batch_author_key"] for r in rows}),
        "first_failed_gate_counts": dict(Counter(r["first_failed_gate"] for r in rows)),
        "url_batches": [{"url": url, "post_keys": keys, "allow_blanket_url_approval": False}
                        for url, keys in urls.items()],
        "work_batches": [{"work_key": key, "post_keys": keys} for key, keys in works.items()],
        "rows": rows,
    }


def build_review_queues(results):
    """(고유 행 키, 원래 글 ID, 등급 투영)을 입력 순서대로 소비한다."""
    groups = {name: [] for name in QUEUE_NAMES}
    seen = set()
    excluded = 0
    missing_ids = []
    for key, post_id, result in results:
        if key in seen:
            raise ValueError(f"중복 입력 키 {key}")
        seen.add(key)
        missing_id = post_id is None or not str(post_id).strip()
        if missing_id:
            missing_ids.append(key)
        queue, work, product = (result[k] for k in ("review_queue", "work_attribution", "product_tier"))
        if not queue["in_product_queue"]:
            excluded += queue["first_failed_gate"] == "store_rebind_or_hold"
            continue
        entry = {"key": key, "post_id": post_id, "post_id_missing": missing_id,
                 **queue, "official_title": work["official_title"],
                 "canonical_work_id": work["canonical_work_id"], "authors": work["authors"],
                 "product": product}
        groups["product_default"].append(entry)
        if not product["simplified_ds_eligible"]:
            groups["product_simplified"].append(entry)
        if queue["in_work_queue"]:
            groups["work_s"].append({**entry, "first_failed_gate": WEAK_CUE})
    return {
        "input_count": len(seen), "store_excluded": excluded, "allow_blanket_url_approval": False,
        "missing_post_id_keys": missing_ids,
        "approval_scope": "per_post", "shareable_evidence": ["ownership", "edition", "first_episode_date"],
        "priority": list(PRIORITY), "queues": {name: _batch(rows) for name, rows in groups.items()},
    }


DEFAULT_DISCOURSE_ROLES = ("side_mention_only", "community_or_author_meta")


def _discourse_candidate(row, roles):
    container = row.get("analysis_result", row)
    identity = container["identity"]
    if (identity.get("publication_status") != "candidate_held"
            or identity["promotion_decision"].get("publish_allowed") is not False):
        return None
    for layer in (row, container, identity):
        decision = layer.get("promotion_decision", {})
        if any(record.get("publish_allowed", False) is not False
               or record.get("status") in ("publish", "published")
               or record.get("publication_status") in ("publish", "published")
               for record in (layer, decision)):
            return None
    lines = identity["reason_lines"]
    if not isinstance(lines, list) or not all(isinstance(line, str) and line.splitlines() == [line]
                                              and line == line.lstrip() for line in lines):
        return None

    def single(prefix):
        values = [line[len(prefix):] for line in lines if line.startswith(prefix)]
        if len(values) != 1:
            raise ValueError(prefix)
        return values[0]

    role = single("uev_discourse=")
    block = "uev_blocked:discourse=" + role
    if (role not in roles or single("reason=") != block or identity.get("reason", block) != block
            or [s for s in lines if "_blocked:" in s and not s.startswith("reason=")] != [block]
            or "uev_confirmed" in lines or single("uev_identity=") != "matched"
            or single("uev_attr=") not in {"match", "no_conflict", "no_meta"}):
        return None
    receipt = json.loads(single("u1_verified_receipt="), object_pairs_hook=_unique_object)
    title, url = receipt["verified_display_title"], receipt["official_url"]
    if (not isinstance(title, str) or not title.strip() or not isinstance(url, str) or not url.strip()
            or any(layer.get("product_tier", {}).get("u1_url", url) != url
                   for layer in (row, container, identity))):
        return None
    for layer in (row, container, identity):
        explicit = layer.get("u1_verified_receipt", receipt)
        if (not isinstance(explicit, dict) or explicit.get("official_url") != url
                or explicit.get("verified_display_title") != title):
            return None
    candidates = container["analysis"]["detected_titles"]
    if not isinstance(candidates, list):
        return None
    ranks = [rank for rank, item in enumerate(candidates, 1)
             if item.get("source_tier") == "official_detail" and item.get("heretic_url") == url]
    if len(ranks) != 1 or ranks[0] > 5 or candidates[ranks[0] - 1].get("official_title") != title:
        return None
    return dict(discourse_role=role, official_title=title, candidate_rank=ranks[0], official_url=url,
                auto_reapprove_blocked=True, allow_blanket_url_approval=False)


def extract_discourse_review_candidates(rows, *, roles=DEFAULT_DISCOURSE_ROLES):
    """원본 행 또는 (source_key, 원본 행) 쌍을 읽는다. 여러 입력에 걸친 중복 ID도 거절한다."""
    roles = frozenset(roles)
    ids, keys, accepted = Counter(), Counter(), []
    for i, entry in enumerate(rows, 1):
        key, row = entry if isinstance(entry, tuple) else (None, entry)
        if not isinstance(row, dict):
            continue
        pid = row.get("post_id")
        key = key if key is not None else row.get("source_key", str(i))
        if type(pid) not in (int, str) or not str(pid).strip() or not isinstance(key, str) or not key.strip():
            continue
        ids[str(pid)] += 1
        keys[key] += 1
        try:
            candidate = _discourse_candidate(row, roles)
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            continue
        if candidate:
            accepted.append(dict(post_id=pid, source_key=key, **candidate))
    return [r for r in accepted if ids[str(r["post_id"])] == keys[r["source_key"]] == 1]
