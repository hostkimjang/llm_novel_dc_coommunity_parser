"""Wave 48 Stage 1 offline contracts. No production catalogs, providers or listeners."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from llm_batch.hybrid_m3 import output_tiers as tiers, pipeline, uev_verifier as uev
from llm_batch.monitor import run_index as ri, server

URL = "https://series.naver.com/novel/detail.series?productNo=4130558"
BADGE = " [독점]"
RID = "a" * 32


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def test_pilot_2c_b2_and_transport():
    # Pilot 2C RULES substituted into the static Wave 35 prefix, selected by Pilot 2E.
    prefix = uev.SYSTEM_PREFIX_UEV
    assert digest(prefix.encode()) == "fa3673a92a7d849a93823c13ba92dfd73134c27edf7b7a6cb7a6738b9a1bfd2c"
    assert "작품 식별과 중심성은 따로 확인한다." in prefix
    assert "작중 직업을 실제 작가 활동으로 혼동하지 않는다." in prefix
    client = Mock()
    uev.UnifiedEvidenceVerifier(client)._call(uev.build_uev_messages({}), True)
    args, kw = client._stream_chat_http.call_args
    assert args[0][0]["content"] == prefix
    assert kw["max_tokens"] == 200 and kw["enable_thinking"] is False and kw["use_grammar"] is True
    schema = kw["response_format"]["json_schema"]
    assert schema["strict"] is True and schema["schema"]["additionalProperties"] is False
    assert digest(json.dumps(schema["schema"], sort_keys=True).encode()) == (
        "f24a7f73db34b1da3b2d6cce0395bd140195dadfa1784a21d0dba3aab53fdc3a")


def receipt(title, url=URL, author="비가", **extra):
    return dict(verified_display_title=title, official_url=url, author=author, **extra)


def product(title, **kw):
    return dict(dict(title=title, url=URL, authors=["비가"], edition_format="serial"), **kw)


def project(title, proof, url=URL, **kw):
    return tiers.classify_output_tiers(publish_allowed=True, binding_action="keep", official_title=title,
                                       official_url=url, u1_verified_receipt=proof, created_at="2026-01-02", **kw)


@pytest.mark.parametrize("title", ["배드 본 블러드", "화산귀환"])
def test_independent_snapshot_or_graph_preserves_receipt_and_gates(title):
    raw = title + BADGE
    proof = receipt(raw)
    snapshot = product(title)
    graph = SimpleNamespace(resolve_by_url=lambda url: SimpleNamespace(canonical_work_id="work"),
                            get_listings=lambda key: [SimpleNamespace(raw_title=title, authors=["비가"],
                                canonical_url=URL, edition_format="serial", platform="naver_series", product_id="4130558")])
    for rows, source in (([snapshot], None), ([], graph)):
        assert pipeline._series_display_title(raw, URL, proof, rows, source) == title
    result = project(title, proof, l2_product=snapshot)
    assert proof == receipt(raw) and result["work_attribution"]["u1_title_author_match"]
    assert not result["product_tier"]["prior_date_verified"]
    assert not result["product_tier"]["first_episode_verified"]
    assert result["review_queue"]["first_failed_gate"] == tiers.MISSING_DATE
    proof.update(first_published_at="2026-01-01", first_published_source=tiers.REGISTRATION)
    saved = dict(tier="tier2_review", official_url=URL, product_link_public=None)
    replay = project(title, proof, saved_product=saved, l2_product=snapshot)
    assert replay["product_tier"]["prior_date_verified"] and not replay["product_tier"]["first_episode_verified"]
    assert replay["product_tier"]["product_link_public"] is None
    assert replay["review_queue"]["auto_reapprove_blocked"]


@pytest.mark.parametrize("raw", ["[독점] 작품", "작[독점]품", "작품 [독점] [독점]", "작품[독점]", "작품 [완결]",
                                 "작품 [연재]", "작품 [단행본] [독점]", "작품 [웹툰] [독점]", "작품(作品) [독점]",
                                 "작품 [독점] ", "작품  [독점]", "다른 작품 [독점]"])
def test_no_other_title_transform(raw):
    proof = receipt(raw)
    assert pipeline._series_display_title(raw, URL, proof, [product("작품")], None) == raw
    assert not project("작품", proof)["work_attribution"]["u1_title_author_match"]


@pytest.mark.parametrize("url,author,kind", [
    (URL.replace("novel", "comic"), "비가", "serial"), (URL.replace("novel", "ebook"), "비가", "serial"),
    (URL.replace(".com", ".com.invalid"), "비가", "serial"), (URL + "&x=1", "비가", "serial"),
    ("https://page.kakao.com/content/4130558", "비가", "serial"), (URL, " ", "serial"),
    (URL, "비가", "volume"), (URL, "비가", "webtoon"), (URL, "비가", "ebook")])
def test_platform_author_and_format(url, author, kind):
    raw = "작품" + BADGE
    proof = receipt(raw, url, author)
    row = product("작품", url=url, edition_format=kind)
    assert pipeline._series_display_title(raw, url, proof, [row], None) == raw
    assert not project("작품", proof, url, l2_product=row)["work_attribution"]["u1_title_author_match"]


@pytest.mark.parametrize("rows", [[], [product("작품", url=URL+"0")], [product("작품", authors=[])],
                                  [product("작품", authors=["타인"])], [product("작품"), product("다른 작품")],
                                  [product("작품", binding_verified=False)], [product("작품" + BADGE)]])
def test_unproven_display_preserved(rows):
    raw = "작품" + BADGE
    assert pipeline._series_display_title(raw, URL, receipt(raw), rows, None) == raw
    assert not project("작품", receipt(raw, URL+"0"))["work_attribution"]["u1_title_author_match"]


@pytest.mark.parametrize("prior", [True, False])
def test_output_diagnostics_without_fetch(prior):
    instance = object.__new__(pipeline.HybridM3Pipeline)
    instance.work_entity_graph = None
    instance.mcp = Mock()
    instance.meta_cache = Mock()
    proof = receipt("작품" + BADGE)
    if prior:
        proof.update(first_published_at="2025-01-01", first_published_source=tiers.REGISTRATION)
    decision = dict(status="publish", title="작품", url=URL, u1_verified_receipt=proof,
                    contract_identity={"promotion_decision": {"publish_allowed": True}})
    output = instance._to_output_item(pid=1, decision=decision, groups=[], queries_issued=0, fetches_issued=0,
        stage_notes=[], t2_receipt={"retrieval_diagnostics": {}}, elapsed_s=0, created_at="2026-01-01",
        page_entry={"metadata": proof, "from_cache": True}, binding_action="keep", tier_product=product("작품"))
    health = output.identity.search_health
    assert not instance.mcp.mock_calls and not instance.meta_cache.mock_calls
    assert health["retried"] == health["fetches_issued"] == 0
    diag = health["retrieval_diagnostics"].get("date_missing_diagnostics")
    if prior:
        assert diag is None
    else:
        assert diag == dict(platform="naver_series", product_id="4130558", parser_version=14, has_u1=True,
                            u1_title_author_match=True, date_source=None, missing_reason="no_publication_date",
                            from_cache=True)


@pytest.mark.parametrize("field", ["u1", "page", "metadata"])
@pytest.mark.parametrize("bad", ["bad", ["bad"], 1, None])
def test_invalid_date_telemetry_never_changes_publication(monkeypatch, field, bad):
    instance = object.__new__(pipeline.HybridM3Pipeline)
    instance.work_entity_graph = None
    proof = bad if field == "u1" else receipt("작품")
    page = bad if field == "page" else {"metadata": bad if field == "metadata" else proof, "from_cache": True}
    decision = dict(status="publish", title="작품", url=URL, u1_verified_receipt=proof,
                    contract_identity={"promotion_decision": {"publish_allowed": True}})

    def project_item():
        return instance._to_output_item(pid=1, decision=decision, groups=[], queries_issued=0, fetches_issued=0,
            stage_notes=[], t2_receipt={"retrieval_diagnostics": {}}, elapsed_s=0, created_at="2026-01-01",
            page_entry=page, binding_action="keep").identity

    actual = project_item()
    monkeypatch.setattr(pipeline, "_date_missing_diagnostics", lambda *args: None)
    baseline = project_item()
    assert actual.publication_status == baseline.publication_status == "published"
    assert actual.novel_identity == baseline.novel_identity
    assert actual.work_attribution == baseline.work_attribution
    assert actual.product_tier == baseline.product_tier
    diag = actual.search_health["retrieval_diagnostics"]["date_missing_diagnostics"]
    assert diag["from_cache"] is None and diag["has_u1"] is (field != "u1")


@pytest.mark.parametrize("bad", ["bad", ["bad"], 1, None, True, False, ("bad",)])
def test_invalid_diagnostics_container_is_replaced(bad):
    instance = object.__new__(pipeline.HybridM3Pipeline)
    instance.work_entity_graph = None

    def render(diag):
        decision = dict(status="publish", title="작품", url=URL, u1_verified_receipt=receipt("작품"),
                        contract_identity={"promotion_decision": {"publish_allowed": True}})
        return instance._to_output_item(pid=1, decision=decision, groups=[], queries_issued=0, fetches_issued=0,
            stage_notes=[], t2_receipt={"retrieval_diagnostics": diag}, elapsed_s=0, created_at="2026-01-01",
            binding_action="keep").identity

    actual = render(bad)
    assert actual.publication_status == "published"
    assert {"output", "date_missing_diagnostics"} <= actual.search_health["retrieval_diagnostics"].keys()
    assert actual == render({})


@pytest.mark.parametrize("marker", ["(웹툰)", "(단행본)", "(만화)", "(오디오북)", "(e북)", "웹툰", "단행본",
                                    "[WeBtOoN]", "［완결］", "［독점］", "［연재］", "［ＥＢＯＯＫ］", "［ＯＳＴ］", "ABC OsT",
                                    "(전자책)", "[개정판]", "(e-book)", "합본", "3권", "(외전)"])
def test_non_serial_titles_cannot_promote(marker):
    title = "작품 " + marker
    proof = receipt(title + BADGE, first_published_at="2025-01-01", first_published_source=tiers.REGISTRATION)
    assert pipeline._series_display_title(title + BADGE, URL, proof, [product(title)], None) == title + BADGE
    for official_title in (title, title + BADGE):
        result = project(official_title, proof, l2_product=product(title))
        assert not result["work_attribution"]["u1_title_author_match"]
        assert result["product_tier"]["tier"] == "tier2_review"
        assert result["product_tier"]["product_link_public"] is None
    clean = "작품" + BADGE
    assert pipeline._series_display_title(clean, URL, receipt(clean), [product("작품")], None,
                                          decision={"title": title}) == clean


@pytest.mark.parametrize("flag", ["binding_verified", "verified", "no_source", "no_author", "badge_only"])
def test_badge_requires_verified_independent_evidence(flag):
    raw = "작품" + BADGE
    proof = receipt(raw, first_published_at="2025-01-01", first_published_source=tiers.REGISTRATION)
    source = product("작품")
    if flag == "no_source":
        source = None
    elif flag == "no_author":
        source["authors"] = []
    elif flag == "badge_only":
        source["title"] = raw
    else:
        proof[flag] = False
    assert pipeline._series_display_title(raw, URL, proof, [source] if source else [], None) == raw
    result = project("작품", proof, l2_product=source)
    assert not result["work_attribution"]["u1_title_author_match"]
    assert result["product_tier"]["tier"] == "tier2_review"
    assert result["product_tier"]["product_link_public"] is None


@pytest.mark.parametrize("location", ["u1", "l2", "graph"])
@pytest.mark.parametrize("key", ["binding_verified", "verified"])
@pytest.mark.parametrize("value", [0, "false", None, "", "true", False, 1, True])
def test_badge_requires_literal_true_for_present_flags(location, key, value):
    raw = "작품" + BADGE
    proof = receipt(raw, first_published_at="2025-01-01", first_published_source=tiers.REGISTRATION)
    source = product("작품")
    item = SimpleNamespace(raw_title="작품", authors=["비가"], canonical_url=URL, edition_format="serial",
                           platform="naver_series", product_id="4130558")
    graph = SimpleNamespace(resolve_by_url=lambda url: SimpleNamespace(canonical_work_id="work"),
                            get_listings=lambda key: [item])
    {"u1": proof, "l2": source, "graph": vars(item)}[location][key] = value
    shown = pipeline._series_display_title(raw, URL, proof, [source], graph)
    assert shown == ("작품" if value is True else raw)
    for title in ("작품", shown):
        result = project(title, proof, l2_product=source, listing=tiers.graph_listing(graph, URL))
        assert result["work_attribution"]["u1_title_author_match"] is (value is True)
        assert result["product_tier"]["tier"] == ("tier1_auto" if value is True else "tier2_review")
        assert result["product_tier"]["product_link_public"] == (URL if value is True else None)


def test_graph_title_and_author_can_independently_attest_badge():
    graph = SimpleNamespace(resolve_by_url=lambda url: SimpleNamespace(canonical_work_id="work"),
                            get_listings=lambda key: [SimpleNamespace(raw_title="작품", authors=["비가"],
                                canonical_url=URL, edition_format="serial", platform="naver_series", product_id="4130558")])
    proof = receipt("작품" + BADGE, first_published_at="2025-01-01", first_published_source=tiers.REGISTRATION)
    result = project("작품", proof, listing=tiers.graph_listing(graph, URL))
    assert result["work_attribution"]["u1_title_author_match"]
    assert result["product_tier"]["tier"] == "tier1_auto"


SERIES_178 = "https://series.naver.com/novel/detail.series?productNo=11547111"
BADGE_PROOF = "series_badge_corroboration"


def _saved_178(prior=False, author="짤짤", source="official_v3+work_entity_graph", *, title="천마 아포칼립스",
               url=SERIES_178, flag=True):
    proof = receipt(title + BADGE, url, author)
    snapshot = product(title, url=url, authors=[author], binding_verified=flag)
    if prior:
        snapshot.update(first_published_at="2024-11-13", first_published_source=tiers.REGISTRATION)
    products = [snapshot] if "official_v3" in source else []
    instance = object.__new__(pipeline.HybridM3Pipeline)
    instance.work_entity_graph = None
    if "work_entity_graph" in source:
        item = SimpleNamespace(raw_title=title, authors=[author], canonical_url=url, edition_format="serial",
                               platform="naver_series", product_id="11547111")
        instance.work_entity_graph = SimpleNamespace(
            resolve_by_url=lambda _: SimpleNamespace(canonical_work_id="work_1255312295e240dec496cbaa5f7d892a"),
            get_listings=lambda _: [item])
    display = pipeline._series_display_title(title + BADGE, url, proof, products, instance.work_entity_graph)
    promotion = dict(publish_allowed=True, official_title=display, official_url=url)
    decision = dict(status="publish", title=display, url=url, u1_verified_receipt=proof,
                    uev_confirmed=True, uev_approved_url=url, contract_identity={"promotion_decision": promotion})
    notes = ["u1_verified_receipt=" + json.dumps(proof, ensure_ascii=False),
             "uev_triggers=official_platform_snapshot,official_snapshot_prefix,multiple_grounded_candidates,"
             "headline_missing_work_surface,candidate_source_l2", "uev_confirmed"]
    output = instance._to_output_item(
        pid=9558964, decision=decision, groups=[], queries_issued=0, fetches_issued=0, elapsed_s=0,
        stage_notes=notes, created_at="2024-11-14", binding_action="keep", tier_product=next(iter(products), None),
        t2_receipt={"retrieval_diagnostics": {BADGE_PROOF: {"stale": True}}})
    saved = json.loads(output.model_dump_json())
    assert tiers._receipt(saved["identity"]["reason_lines"]) == receipt(title + BADGE, url, author)
    return {"post_id": saved["post_id"], "analysis_result": saved}


@pytest.mark.parametrize("author", ["짤짤", "짤짤이"])
@pytest.mark.parametrize("prior,source", [(False, "official_v3+work_entity_graph"),
                                         (True, "official_v3+work_entity_graph"),
                                         (True, "official_v3"), (False, "work_entity_graph")])
def test_series_178_json_round_trip(author, prior, source):
    saved = _saved_178(prior, author, source)
    identity = saved["analysis_result"]["identity"]
    assert identity["search_health"]["retrieval_diagnostics"][BADGE_PROOF] == dict(
        url=SERIES_178, title="천마 아포칼립스", author=author, source=source, format="serial", binding_verified=True)
    replay = tiers.classify_row(saved)
    assert replay == {key: identity[key] for key in replay}
    assert replay["work_attribution"]["u1_title_author_match"] is True
    assert replay["work_attribution"]["work_s_and_a_eligible"] is True
    assert replay["product_tier"]["tier"] == ("tier1_auto" if prior else "tier2_review")


@pytest.mark.parametrize("change", [
    None, [], "false", {}, {"url": URL}, {"url": SERIES_178 + "&x=1"}, {"author": "짤짤이"},
    {"author": ""}, {"author": None}, {"title": ""}, {"title": "천마 아포칼립스 (웹툰)"},
    {"format": "ebook"}, {"format": "webtoon"}, {"source": "unknown"}, {"source": []}, {"extra": True},
    *[{key: bad} for key in ("binding_verified", "verified") for bad in (0, "false", None, "", "true", 1, False)],
])
def test_series_178_damaged_proof_cannot_restore_a(change):
    saved = _saved_178(prior=True)
    diag = saved["analysis_result"]["identity"]["search_health"]["retrieval_diagnostics"]
    original = diag.pop(BADGE_PROOF)
    if change is not None:
        diag[BADGE_PROOF] = {**original, **change} if isinstance(change, dict) and change else change
    replay = tiers.classify_row(saved)
    assert replay["work_attribution"]["u1_title_author_match"] is False
    assert replay["work_attribution"]["work_s_and_a_eligible"] is False
    assert replay["product_tier"]["tier"] == "tier2_review"
    assert replay["product_tier"]["product_link_public"] is None


def _assert_badge_rejected(saved, prior, *, held=False):
    replay = tiers.classify_row(json.loads(json.dumps(saved)))
    assert replay["work_attribution"]["u1_title_author_match"] is False
    assert replay["work_attribution"]["work_s_and_a_eligible"] is False
    assert replay["product_tier"]["prior_date_verified"] is prior
    assert replay["product_tier"]["tier"] == ("not_applicable" if held else "tier2_review")
    if held:
        assert replay["review_queue"]["binding_action"] == "hold"
    assert replay["product_tier"]["product_link_public"] is None


_PLACEMENTS = ["identity_clean", "identity_bad", "bad_first", "bad_last"]


def _place_receipts(saved, location, clean, changed):
    identity = saved["analysis_result"]["identity"]
    lines = identity["reason_lines"]
    lines[:] = [line for line in lines if not line.startswith("u1_verified_receipt=")]
    if location in ("identity_clean", "identity_bad"):
        identity["u1_verified_receipt"] = clean if location == "identity_clean" else changed
        records = [changed if location == "identity_clean" else clean]
    else:
        records = [changed, clean] if location == "bad_first" else [clean, changed]
    lines.extend("u1_verified_receipt=" + json.dumps(item) for item in records)


@pytest.mark.parametrize("prior", [True, False])
@pytest.mark.parametrize("location", _PLACEMENTS)
@pytest.mark.parametrize("key", ["binding_verified", "verified"])
@pytest.mark.parametrize("value", [False, 0, "false", None, "", 1, "true", True])
def test_series_178_all_receipts_must_verify(prior, location, key, value):
    saved = _saved_178(prior)
    identity = saved["analysis_result"]["identity"]
    clean = tiers._receipt(identity["reason_lines"])
    _place_receipts(saved, location, clean, {**clean, key: value})
    if value is True:
        replay = tiers.classify_row(saved)
        assert replay == {key: identity[key] for key in replay}
    else:
        _assert_badge_rejected(saved, prior)


def _r1_178():
    # Frozen classifier inputs from stress_r1 post 9558964, with only the missing proof restored.
    title, author = "천마 아포칼립스", "짤짤이"
    work_id = "work_1255312295e240dec496cbaa5f7d892a"
    u1 = receipt(title + BADGE, SERIES_178, author)
    proof = dict(url=SERIES_178, title=title, author=author, source="official_v3+work_entity_graph",
                 format="serial", binding_verified=True)
    identity = dict(
        promotion_decision=dict(publish_allowed=True, official_url=SERIES_178, official_title=title),
        primary_work=dict(heretic_url=SERIES_178, official_title=title),
        work_attribution=dict(official_title=title, canonical_work_id=work_id, authors=[author], work_id_bound=True),
        product_tier=dict(tier="tier2_review", product_link_public=None, platform="naver_series", product_id="11547111",
                          edition_format="serial", official_url=SERIES_178, uev_approved_url=SERIES_178, u1_url=SERIES_178,
                          post_date="2024-11-14", l2_first_published_at=None),
        review_queue=dict(binding_action="keep", batch_url_key=SERIES_178, first_failed_gate=tiers.MISSING_DATE),
        reason_lines=["u1_verified_receipt=" + json.dumps(u1, ensure_ascii=False),
                      "uev_triggers=official_platform_snapshot,official_snapshot_prefix,multiple_grounded_candidates,"
                      "headline_missing_work_surface,candidate_source_l2", "uev_confirmed"],
        search_health={"retrieval_diagnostics": {BADGE_PROOF: proof}})
    return dict(post_id=9558964, created_at="2024-11-14 00:18:46", analysis_result={"identity": identity})


@pytest.fixture(params=[True, False], ids=["valid_D", "r1_178"])
def badge_pair(request):
    saved = _saved_178(True, author="짤짤이") if request.param else _r1_178()
    original = tiers._receipt(saved["analysis_result"]["identity"]["reason_lines"])
    return saved, request.param, {**original, "product_id": "11547111"}


_INVALID_FIELDS = [
    (key, value)
    for key in ("product_id", "platform", "format", "edition_format", "edition_kind", "url", "official_url",
                "canonical_url", "title", "official_title", "verified_display_title", "display_title", "author", "authors")
    for value in (0, False, [], {}, "", None, True, " ")
] + [("product_id", value) for value in ("0", "1", "011547111", "11547111x", "x11547111", -1, 11547111, 11547111.0)]
_INVALID_FIELDS += [("edition_kind", "webtoon"), ("authors", ["다른 작가"]), ("authors", "짤짤이")]


@pytest.mark.parametrize("location", _PLACEMENTS)
@pytest.mark.parametrize("key,value", _INVALID_FIELDS)
def test_series_178_invalid_explicit_field(badge_pair, location, key, value):
    saved, prior, clean = badge_pair
    _place_receipts(saved, location, clean, {**clean, key: value})
    # A corrupt primary URL also breaks UEV binding, which holds the entire row.
    held = key == "official_url" and location in ("identity_bad", "bad_first")
    _assert_badge_rejected(saved, prior, held=held)


@pytest.mark.parametrize("location", _PLACEMENTS)
@pytest.mark.parametrize("extra", [{}, {"product_id": "11547111"}, {"product_id": " 11547111 ",
                          "platform": "naver_series", "edition_kind": "novel", "format": "serial",
                          "edition_format": "serial", "authors": ["짤짤이"]}])
def test_series_178_valid_optional_fields(badge_pair, location, extra):
    saved, prior, clean = badge_pair
    original = tiers._receipt(saved["analysis_result"]["identity"]["reason_lines"])
    baseline = tiers.classify_row(saved)
    _place_receipts(saved, location, clean, {**original, **extra})
    replay = tiers.classify_row(json.loads(json.dumps(saved)))
    assert replay == baseline
    assert replay["product_tier"]["tier"] == ("tier1_auto" if prior else "tier2_review")
    assert replay["work_attribution"]["work_s_and_a_eligible"] is True
    assert replay["product_tier"]["product_link_public"] == (SERIES_178 if prior else None)


@pytest.mark.parametrize("key,value", _INVALID_FIELDS)
def test_invalid_fields_veto_independent_badge_evidence(key, value):
    raw = "천마 아포칼립스" + BADGE
    proof = receipt(raw, SERIES_178, "짤짤이")
    clean = product("천마 아포칼립스", url=SERIES_178, authors=["짤짤이"])
    changed = {**clean, "canonical_url": SERIES_178, key: value}
    assert tiers.series_badge_corroboration(SERIES_178, clean["title"], proof, clean, changed) is None
    assert tiers.series_badge_base(SERIES_178, proof, {key: value}) is None
    result = project(clean["title"], proof, SERIES_178, l2_product=changed, listing={**clean, "canonical_url": SERIES_178})
    assert result["work_attribution"]["u1_title_author_match"] is False


@pytest.mark.parametrize("bad", ["{", "null", "false", "[]", '"text"', "{}", "1",
                                 '{"verified":false,"verified":true}'])
def test_series_178_malformed_second_line(bad):
    saved = _saved_178(True)
    saved["analysis_result"]["identity"]["reason_lines"].append("u1_verified_receipt=" + bad)
    _assert_badge_rejected(saved, True)


@pytest.mark.parametrize("extra", ['"verified":false,"verified":true', '"ignored":NaN'])
def test_series_178_invalid_json_in_third_receipt(extra):
    saved = _saved_178(True)
    lines = saved["analysis_result"]["identity"]["reason_lines"]
    clean = next(line for line in lines if line.startswith("u1_verified_receipt="))
    lines.extend([clean, clean[:-1] + "," + extra + "}"])
    _assert_badge_rejected(saved, True)


@pytest.mark.parametrize("bad", [None, False, 0, [], "", "invalid"])
def test_series_178_malformed_explicit_receipt(bad):
    saved = _saved_178(True)
    saved["analysis_result"]["identity"]["u1_verified_receipt"] = bad
    _assert_badge_rejected(saved, True)


@pytest.mark.parametrize("change", [
    {"official_url": URL}, {"url": URL}, {"canonical_url": URL}, {"author": "다른 작가"},
    {"verified_display_title": "다른 작품 [독점]"}, {"display_title": "다른 작품"}, {"title": "다른 작품"},
    {"format": "volume"}, {"edition_format": "webtoon"}, {"platform": "other"}, {"product_id": "1"},
    *[{"display_title": "천마 아포칼립스 " + marker} for marker in
      ("(웹툰)", "[WeBtOoN]", "［완결］", "［독점］", "(단행본)")],
])
def test_series_178_conflicting_receipts_veto_saved_and_external_evidence(change):
    saved = _saved_178(True)
    identity = saved["analysis_result"]["identity"]
    lines = identity["reason_lines"]
    clean = tiers._receipt(lines)
    identity["u1_verified_receipt"] = clean
    entry = "u1_verified_receipt=" + json.dumps({**clean, **change})
    lines[:] = [entry if line.startswith("u1_verified_receipt=") else line for line in lines]
    _assert_badge_rejected(saved, True)
    title = identity["work_attribution"]["official_title"]
    snapshot = product(title, url=SERIES_178, authors=[clean["author"]])
    direct = project(title, clean, SERIES_178, reason_lines=lines, l2_product=snapshot)
    assert direct["work_attribution"]["u1_title_author_match"] is False


def test_conflicting_u1_only_vetoes_the_badge_exception():
    raw = "작품" + BADGE
    clean = receipt(raw)
    lines = ["u1_verified_receipt=" + json.dumps({**clean, "verified": False})]
    for title in ("작품", raw):
        result = project(title, clean, reason_lines=lines, l2_product=product("작품"))
        assert result["work_attribution"]["u1_title_author_match"] is (title == raw)


@pytest.mark.parametrize("lookup", ["l2_lookup", "u6_lookup"])
def test_series_178_external_lookup_supersedes_saved_proof(lookup):
    replay = tiers.classify_row(_saved_178(), **{lookup: lambda _: None})
    assert replay["work_attribution"]["u1_title_author_match"] is False


@pytest.mark.parametrize("marker", [" (웹툰)", " ［Ｗｅｂｔｏｏｎ］", " ［독점］", " [독점]"])
def test_series_178_matching_forged_titles_still_fail_format_checks(marker):
    saved = _saved_178()
    identity = saved["analysis_result"]["identity"]
    title = "천마 아포칼립스" + marker
    for key in ("novel_identity", "promotion_decision", "work_attribution"):
        identity[key]["official_title"] = title
    identity["search_health"]["retrieval_diagnostics"][BADGE_PROOF]["title"] = title
    identity["reason_lines"] = [line.replace("천마 아포칼립스", title) for line in identity["reason_lines"]]
    assert tiers.classify_row(saved)["work_attribution"]["u1_title_author_match"] is False


@pytest.mark.parametrize("kwargs", [{"source": ""}, {"flag": 1}, {"title": "작품 (웹툰)"},
                                   {"title": "작품 ［독점］"}, {"url": SERIES_178 + "#other"}])
def test_series_178_never_keeps_unverified_proof(kwargs):
    identity = _saved_178(**kwargs)["analysis_result"]["identity"]
    assert BADGE_PROOF not in identity["search_health"]["retrieval_diagnostics"]


def row(i=1):
    return {"post_id": i, "identity": {"is_relevant": True, "publication_status": "published",
            "novel_identity": {"official_title": f"제목{i}"}}, "analysis": {"notes": "본문"}}


def save(path, data):
    path.write_bytes(json.dumps(data, ensure_ascii=False).encode())


def official(root, folder="run_root", rows=None, **extra):
    output = root / folder / "results.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    rows = [row()] if rows is None else rows
    save(output, rows)
    manifest = output.with_name("manifest.json")
    payload = dict(output_file=str(output), run_id=RID, run_spec_sha256="a"*64, wal_sha256="b"*64,
                   plan_pin="c"*64, results_sha256=digest(output.read_bytes()), large_run_complete=True,
                   input_post_count=len(rows), completed_count=len(rows), flushed_count=len(rows),
                   failed_count=0, pending_count=0, started_at=1797905282.0)
    payload.update(extra)
    save(manifest, payload)
    return output, manifest, payload


def api(path):
    async def request():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as client:
            return await client.get("/api/" + path)
    return asyncio.run(request())


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    root = tmp_path / "out"
    root.mkdir()
    monkeypatch.setattr(server, "_OUT_DIR", root)
    monkeypatch.setattr(server, "_LOG_DIR", tmp_path)
    monkeypatch.setattr(server, "_run_index", ri.RunIndex(root, ttl=3600))
    monkeypatch.setattr(server, "monitor", SimpleNamespace(get_status=lambda: {}, get_result_summary=lambda pid: None))
    return root


@pytest.mark.parametrize("field,value", [
    ("run_id", "A"*32), ("run_id", "20261201_000000_1"), ("run_id", RID+"0"), ("run_id", None),
    ("run_spec_sha256", "a"*63), ("results_sha256", "G"*64), ("plan_pin", 1), ("wal_sha256", "a"*65),
    ("large_run_complete", 1), ("input_post_count", True), ("completed_count", 1.0),
    ("flushed_count", -1), ("failed_count", False), ("pending_count", 1), ("completed_count", 2)])
def test_strict_manifest(tmp_path, field, value):
    p, _, _ = official(tmp_path, **{field: value})
    assert not ri.RunIndex().records(tmp_path, current_output=p)
    assert ri.bound_manifest(p, tmp_path)["binding_status"] == "MISMATCH"


def test_paths_and_ttl(dashboard):
    root = dashboard
    p, m, data = official(root)
    index = server._run_index
    key, = index.records()
    assert index.resolve(key, root).path == p
    assert not index.resolve("results.json", root) and not index.resolve(str(p), root)
    for bad in [str(p.parent / ".." / "run_root/results.json"), str(root.parent / "results.json"),
                str(root / "other/results.json"), "results.json"]:
        save(m, dict(data, output_file=bad))
        assert not index.resolve(key, root)
        assert ri.bound_manifest(p, root)["binding_status"] == "MISMATCH"
    save(m, dict(data, output_file="out/run_root/results.json"))
    assert index.resolve(key, root)
    alias = root / "out/run_root/results.json"
    alias.parent.mkdir(parents=True)
    save(alias, [])
    assert not index.resolve(key, root)
    save(m, data)
    assert index.resolve(key, root, current_output=p)
    save(m, dict(data, run_id="b"*32))
    assert not index.resolve(key, root)
    save(m, data)
    save(p.with_name("results_manifest.json"), dict(data, run_id="20261201_000000_1"))
    assert not ri.RunIndex().records(root, current_output=p)
    assert not index.resolve(key, root)


@pytest.mark.parametrize("method", ["is_symlink", "is_junction"])
@pytest.mark.parametrize("location", ["parent", "result", "manifest"])
def test_rebind_refuses_links(dashboard, monkeypatch, method, location):
    p, m, _ = official(dashboard)
    index = server._run_index
    key, = index.records(current_output=p)
    bad = {"parent": p.parent, "result": p, "manifest": m}[location]
    original = getattr(Path, method, lambda self: False)
    monkeypatch.setattr(Path, method, lambda self: self == bad or original(self), raising=False)
    assert not index.resolve(key, dashboard, current_output=p)
    with pytest.raises(ValueError):
        index.load_result(p, dashboard)


def test_scan_priority_order_budgets_and_log_isolation(dashboard, monkeypatch):
    root = dashboard
    for name in ri.PRUNED | {"cache_before_used"}:
        folder = root / name
        folder.mkdir()
        for i in range(30):
            (folder / str(i)).touch()
    for i in range(4):
        official(root, f"m3_wave{44+i}_20261222/s3_official_shadow1200/run_root",
                 started_at=1797905282+i, run_id=f"{99-i:032x}")
    index = ri.RunIndex(root, max_entries=30)
    monkeypatch.setattr(server, "_run_index", index)
    response = api("runs")
    runs = response.json()
    assert response.headers["x-run-index-truncated"] == "true"
    assert [v["run_id"] for v in runs] == [f"{i:032x}" for i in range(96, 100)]
    assert len({v["run_key"] for v in runs}) == 4
    assert all(v["execution_mode"] == v["completion_status"] == "UNKNOWN" for v in runs)
    assert all(v["timestamp"] and v["result_format"] == "single_exposure" for v in runs)
    (root.parent / f"expert_run_{runs[0]['run_id']}.log").write_text("private")
    assert api("runs").json()[0]["log_file"] is None
    assert api("runs/" + runs[0]["run_key"] + "/log").status_code == 404
    assert not ri.RunIndex(max_manifests=0).records(root)
    assert len(ri.RunIndex(max_manifests=1).records(root)) == 1
    assert ri.RESULT_LIMIT == 128 * 1024**2 and ri.MANIFEST_LIMIT == 2 * 1024**2


def test_frames_and_exact_names(tmp_path):
    (tmp_path / "frames").mkdir()
    p, _, _ = official(tmp_path, "cache_before_used/run_root")
    index = ri.RunIndex()
    assert [r.path for r in index.records(tmp_path).values()] == [p]
    assert index.truncated


def test_digest_count_cache_and_no_fallback(dashboard):
    p, m, data = official(dashboard)
    official(dashboard, "another/run_root")
    runs = api("runs").json()
    assert len({r["run_key"] for r in runs}) == 2
    key = next(r["run_key"] for r in runs if r["relative_path"] == "run_root/results.json")
    route = "runs/" + key
    assert api(route + "?summary=true").status_code == 200
    assert any(data["results_sha256"] in k for k in server._run_index._result_cache)
    old = p.stat()
    save(p, [row(2)])
    os.utime(p, ns=(old.st_atime_ns, old.st_mtime_ns))
    assert api(route).status_code == api(route + "/posts/1").status_code == 422
    save(m, dict(data, results_sha256=digest(p.read_bytes())))
    assert api(route + "/posts/2").status_code == 200
    assert api(route + "/posts/1").status_code == 404
    save(m, dict(data, results_sha256=digest(p.read_bytes()), input_post_count=2, completed_count=2, flushed_count=2))
    assert api(route).status_code == 422
    m.unlink()
    assert api(route).status_code == 404


@pytest.mark.parametrize("invalid", [1, {"identity": [], "analysis": {}}, {"result": False},
                                     dict(row(), analysis_result=[]), dict(row(), analysis=None)])
def test_bad_official_shape_is_not_repaired(dashboard, invalid):
    official(dashboard, rows=[invalid])
    key = api("runs").json()[0]["run_key"]
    assert api(f"runs/{key}?summary=true").status_code == 422


@pytest.mark.parametrize("case,status", [("identity", 422), ("analysis", 422), ("invalid", 422),
                                          ("extra", 422), ("numeric", 422), ("nested", 422),
                                          ("partial", 422), ("same", 200), ("legacy", 200), ("plain", 200)])
def test_official_summary_and_detail_require_consistent_verdict(dashboard, case, status):
    item = row()
    wrapped = {"identity": item["identity"], "analysis": item["analysis"]}
    if case == "identity":
        wrapped["identity"] = {"is_relevant": False}
    elif case == "analysis":
        wrapped["analysis"] = {}
    elif case == "extra":
        wrapped["extra"] = True
    elif case == "numeric":
        wrapped["identity"] = dict(item["identity"], is_relevant=1)
    elif case == "nested":
        item["analysis"] = {"items": [{"flag": False}]}
        wrapped["analysis"] = {"items": [{"flag": 0}]}
    elif case == "invalid":
        wrapped = []
    elif case == "partial":
        del item["analysis"]
    elif case == "legacy":
        item = {"post_id": 1}
    if case != "plain":
        item["analysis_result"] = wrapped
    official(dashboard, rows=[item])
    route = "runs/" + api("runs").json()[0]["run_key"]
    summary, detail = api(route + "?summary=true"), api(route + "/posts/1")
    assert summary.status_code == detail.status_code == api(route).status_code == status
    if status == 200:
        assert summary.json()["stats"] == {"relevant": 1, "identified": 1, "noise": 0}
        assert detail.json()["analysis_result"]["identity"] == row()["identity"]


def test_bounded_list_and_reads(dashboard, monkeypatch):
    p, m, data = official(dashboard)
    with monkeypatch.context() as mp:
        mp.setattr(ri.RunIndex, "load_result", lambda *a, **kw: pytest.fail("full list read"))
        assert len(api("runs").json()) == 1
    with p.open("ab") as f:
        f.truncate(ri.RESULT_LIMIT+1)
    assert not ri.RunIndex().records(dashboard, current_output=p)
    with pytest.raises(ValueError):
        ri.RunIndex().load_result(p, dashboard)
    save(p, [row()])
    with m.open("ab") as f:
        f.truncate(ri.MANIFEST_LIMIT+1)
    assert not ri.RunIndex().records(dashboard, current_output=p)


def test_official_1200_projection_and_complete_page_binding(dashboard, monkeypatch):
    rows = [row(i) for i in range(1200)]
    rows[1] = {"result": rows[1]}
    rows[2] = {"post_id": 2, "analysis_result": {"identity": {"is_relevant": False}, "analysis": {}}}
    p, m, data = official(dashboard, rows=rows)
    key = api("runs").json()[0]["run_key"]
    route = "runs/" + key
    page = api(route + "?summary=true&offset=1&limit=1").json()
    assert page["total"] == 1200 and page["has_more"]
    assert page["stats"] == {"relevant": 1199, "identified": 1199, "noise": 1}
    assert page["items"][0]["title"] == "" and page["items"][0]["official_title"] == "제목1"
    assert page["run_manifest"]["binding_status"] == "PARTIAL"
    post = api(route + "/posts/1").json()
    assert post["analysis_result"]["identity"]["publication_status"] == "published"
    assert post["analysis_result"]["analysis"]["notes"] == "본문"
    assert "analysis_result" not in server._run_index.load_result(p, dashboard)[0]
    monkeypatch.setattr(server.monitor, "get_status", lambda: {"output_file": str(p)})
    assert api("results/1").json()["official_title"] == "제목1"
    rows[-1]["run_meta"] = {"run_id": "b"*32}
    save(p, rows)
    save(m, dict(data, results_sha256=digest(p.read_bytes())))
    assert api(route+"?summary=true&limit=1").json()["run_manifest"]["binding_status"] == "MISMATCH"


def test_full_projection_and_legacy_order(dashboard):
    official(dashboard, rows=[row(), {"result": row(2)}])
    for ident in ("20250101_000000_1", "20250101_000000_2"):
        save(dashboard / f"expert_result_{ident}.json", [row()])
    runs = api("runs").json()
    assert [v["run_id"] for v in runs] == [RID, "20250101_000000_2", "20250101_000000_1"]
    assert api("runs/" + runs[0]["run_key"]).json()[1]["analysis_result"]["identity"] == row(2)["identity"]
    assert "analysis_result" not in api("runs/" + runs[1]["filename"]).json()[0]


@pytest.mark.parametrize("kind", ["volume", "webtoon", "ebook"])
def test_explicit_nonserial_page_or_decision_vetoes_snapshot(kind):
    raw = "작품" + BADGE
    proof = receipt(raw)
    for name in ("metadata", "decision"):
        assert pipeline._series_display_title(raw, URL, proof, [product("작품")], None,
                                              **{name: {"edition_format": kind}}) == raw
    for change in ({"authors": ["다른 저자"]}, {"binding_verified": False}, {"title": "다른 작품"}):
        candidate = {**product("작품"), **change}
        assert not project("작품", proof, l2_product=candidate)["work_attribution"]["u1_title_author_match"]


def test_explicit_subset_stays_legacy_and_current_can_bypass_budget(dashboard):
    main = dashboard / "legacy.json"
    subset = dashboard / "legacy_completed_subset.json"
    save(subset, [{"post_id": 2, "analysis_result": {"identity": {}, "analysis": {}}}])
    save(subset.with_name("legacy_completed_subset_manifest.json"),
         dict(output_file=str(main), completed_subset_json=str(subset), completed_subset_count=1,
              run_id="20260101_000000_1"))
    p, m, data = official(dashboard)
    index = ri.RunIndex(max_entries=0)
    key, = index.records(dashboard, current_output=p)
    assert index.truncated and index.resolve(key, dashboard).path == p
    records = index.records(dashboard, current_output=subset)
    assert len(records) == 2 and records[key].path == p
    assert ri.bound_manifest(subset, dashboard)["artifact_kind"] == "COMPLETED_SUBSET"
    save(m, dict(data, run_id="f"*32))
    assert not index.resolve(key, dashboard, current_output=subset)


def test_one_raw_read_per_selection_and_stat_change(dashboard, monkeypatch):
    p, _, _ = official(dashboard)
    index = server._run_index
    key, = index.records()
    original = Path.open
    reads = []

    def watch(path, *args, **kwargs):
        if path == p and args and args[0] == "rb":
            reads.append(path)
            if len(reads) == 2:
                stamp = path.stat().st_mtime_ns
                os.utime(path, ns=(stamp, stamp+1_000_000_000))
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", watch)
    assert api(f"runs/{key}?summary=true").status_code == 200
    assert len(reads) == 1
    assert api(f"runs/{key}/posts/1").status_code == 422
    assert len(reads) == 2


def test_priority_ties_and_mtime_fallback(dashboard):
    outputs = []
    for wave in [44, 45, 46, 47]:
        folder = f"m3_wave{wave}_20261222"
        path, _, _ = official(dashboard, folder+"/s3_official_shadow1200/run_root", started_at=False)
        outputs.append(path)
        os.utime(path, (1700000000+wave, 1700000000+wave))
        os.utime(dashboard / folder, (1700000000, 1700000000))
    index = ri.RunIndex(max_manifests=2)
    assert [r.path for r in index.records(dashboard).values()] == outputs[::-1][:2]
    assert index.truncated


def test_official_cache_entry_limits_and_current_integrity(dashboard, monkeypatch):
    index = server._run_index
    for i in range(5):
        p, _, _ = official(dashboard, f"r{i}/run_root")
        assert index.load_result(p, dashboard) == [row()]
    assert len(index._result_cache) == 4
    assert sum(key[2] for key in index._result_cache) <= 32*1024**2
    monkeypatch.setattr(server.monitor, "get_status", lambda: {"output_file": str(p)})
    save(p.with_name("results_pending_snapshot.json"), [{"post_id": 1, "title": "다른 행"}])
    save(p, [row(2)])
    assert api("results/1").status_code == 422


def test_duplicate_json_keys_and_non_official_pairs(dashboard):
    p, m, data = official(dashboard)
    m.write_bytes(b'{"failed_count":1,' + m.read_bytes()[1:])
    assert not ri.RunIndex().records(dashboard, current_output=p)
    save(m, data)
    p.write_bytes(b'[{"identity":{},"identity":{},"analysis":{}}]')
    save(m, dict(data, results_sha256=digest(p.read_bytes())))
    key, = server._run_index.records()
    assert api("runs/"+key).status_code == 422
    m.unlink()
    official(dashboard, "invalid_folder")
    assert not ri.RunIndex().records(dashboard)


def test_no_prior_date_read_only_classification():
    for source, expected in [({}, "no_verified_receipt"),
                             (receipt("작품"), "no_publication_date"),
                             (receipt("작품", first_published_at="2026-01-02",
                                      first_published_source=tiers.REGISTRATION), "not_before_post")]:
        projected = project("작품", source)
        before = json.dumps(projected)
        diag = pipeline._date_missing_diagnostics(projected, source, {})
        assert diag["missing_reason"] == expected and diag["from_cache"] is None
        assert before == json.dumps(projected)
        assert not projected["product_tier"]["first_episode_verified"]
