"""Wave 49 Stage 1. Offline models of the diagnosed rows and rendered Novelpia DOM."""
import json
from time import perf_counter
from types import SimpleNamespace

import pytest

from llm_batch.hybrid_m3 import metadata_gate as gate, output_tiers as tiers, pipeline
from llm_batch.mcp_bridge import server

TITLE = "예언의 아이가 살아남는 법"
URL = "https://novelpia.com/novel/217943"
NOH = "no_headline_surface"
MISS = "headline_missing_work_surface"
SG = "single_character_sole_grounding"
MARK = "s_corroboration="
EVIDENCE = "novelpia_rendered_ep1_v1"


def live(header="다음 화 궁금하다", body="", *, title=TITLE, url=URL, author="홍길동", flags=(NOH,),
         character="백서연", shared=False, l1=True, extra=(), role="primary_story", blocks=None,
         page=None, receipt=None, instance=None, product=None, created="2024-11-11", siblings=()):
    if instance is None:
        instance = object.__new__(pipeline.HybridM3Pipeline)
        instance.work_entity_graph = None
    owners = [dict(binding_verified=True, title=title, url=url)]
    owners.extend(siblings)
    if shared:
        owners.append(dict(binding_verified=True, title="다른 작품", url=URL + "5"))
    instance.catalog = SimpleNamespace(lookup_character=lambda _: owners)
    proof = receipt or dict(official_url=url, verified_display_title=title, author=author)
    post = pipeline.PostInput(post_id=10, title=header, content_blocks=(
        blocks if blocks is not None else [{"type": "text", "text": body}]))
    promotion = dict(publish_allowed=True, official_title=title, official_url=url)
    decision = dict(status="publish", title=title, url=url, u1_verified_receipt=proof,
                    l1_binding_grounded=l1, product_characters=[character],
                    product_aliases=["예언의아이"] if title == TITLE else [],
                    uev_confirmed=True, uev_approved_url=url, contract_identity={"promotion_decision": promotion})
    notes = ["u1_verified_receipt=" + json.dumps(proof, ensure_ascii=False), "uev_triggers=" + ",".join(flags),
             "uev_identity=matched", "uev_attr=match", "uev_discourse=" + role, "uev_confirmed", *extra]
    output = instance._to_output_item(
        pid=10, post=post, decision=decision, groups=[], queries_issued=0, fetches_issued=0, elapsed_s=0,
        stage_notes=notes, created_at=created, binding_action="keep", tier_product=product, page_entry=page,
        t2_receipt={"retrieval_diagnostics": {}})
    row = json.loads(output.model_dump_json())
    for section, projection in tiers.classify_row(row).items():
        assert projection == row["identity"][section]
    return row["identity"]


def weak(identity):
    assert identity["work_attribution"]["strong_cue"] is False
    assert not any(x.startswith(MARK) for x in identity["reason_lines"])


@pytest.mark.parametrize("header,title,flags", [
    pytest.param("회모장 솔리엣은 그냥 비처녀임?", "세계수를 따먹다",
                 (NOH, MISS, "shared_alias_subject", "competing_same_clue_titles"), id="46-1018"),
    pytest.param("무검머는 ㄹㅇ 히로인 조형", "이세계 검은 머리 외국인",
                 (NOH, MISS, "ambiguous_shared_alias"), id="47-1122"),
    pytest.param("회모장 선발대 있음?", "절대 검감", (NOH, MISS, "short_abbrev_only"), id="48-310"),
    pytest.param("빡대용 작가", "오, 이예르! 이예르폴!", (SG, NOH, "single_entity_only"), id="48-750"),
    pytest.param("북부대공 데릴사위 언제부터 잼씀?", "북부대공의 데릴사위가 미쳐날뜀",
                 (NOH, "official_snapshot_fts"), id="48-867"),
    pytest.param("에리카 외전", TITLE, (SG, "author_headline_competitors"), id="48-552"),
    pytest.param("갤라리 규붕이 마음 깨진거 머임", "괴담에 휘말렸다",
                 (SG, "single_character_image_dependent", "single_entity_only"), id="46-786"),
])
def test_false_positive_families(header, title, flags):
    weak(live(header, title, title=title, flags=flags, character=header.split()[-2]))


@pytest.mark.parametrize("header,author", [("나리아타 좋은 기억만 남아있었는데", "나리아타"),
                                          ("합스힙스꺼 머가 재밌음", "합스힙스")], ids=["45-1104", "47-645"])
def test_author_recommendations(header, author):
    weak(live(header, TITLE, author=author, flags=(NOH, MISS)))


def test_45_642_author_even_with_exclusive_badge_and_a():
    url = "https://series.naver.com/novel/detail.series?productNo=11547111"
    title, author = "배드 본 블러드", "백수귀족"
    receipt = dict(official_url=url, verified_display_title=title + " [독점]", author=author)
    product = dict(title=title, url=url, authors=[author], binding_verified=True, platform="naver_series",
                   edition_format="serial", product_id="11547111")
    result = live("개인적으로 백수귀족<<<<필력 부동의 0티어라 생각", title, url=url, title=title,
                  author=author, receipt=receipt, product=product, flags=(NOH, MISS))
    assert result["work_attribution"]["u1_title_author_match"]
    weak(result)


@pytest.mark.parametrize("header,title,flag", [
    ("최종보스가 어떤 인물이려나", "마법소녀물 야겜 속 최종보스가 되었다", "l1_fastpass_uncorroborated"),
    ("무한전생 작가 유명한 사람임?", "무한전생-아서 허트", "author_identity_or_gallery_meta_cue"),
], ids=["34-94", "35-370"])
def test_single_generic_term_or_series_name(header, title, flag):
    weak(live(header, title=title, flags=(NOH, flag)))
    weak(live(header, title=title))


def test_no_positive_headline_check():
    weak(live())
    assert live("화약고 천재대공 본 사람?", title="화약고 제국의 천재 대공")["work_attribution"]["strong_cue"]
    weak(live("예언의아이 리뷰", flags=(NOH, MISS)))
    weak(live("예언의아이 리뷰", flags=(NOH, "l1_fastpass_uncorroborated")))
    weak(live("예언의아이 리뷰", flags=(NOH, "author_identity_or_gallery_meta_cue")))


@pytest.mark.parametrize("body", [
    "마녀의 도시 안 읽어봤음", "마녀의 도시 본 적 없음", "마녀의 도시 하차",
    "마녀의 도시 " + URL + "1", "마녀의 도시 https://page.kakao.com/content/123456",
    "외전마녀의 도시", "마녀의 도시락", URL + "?fake=1", URL + "12", "> " + URL,
    "&gt; 마녀의 도시", "<blockquote>마녀의 도시</blockquote>", "“마녀의 도시”", "[quote]" + URL + "[/quote]",
])
def test_40_208_and_46_901_no_positive_op_anchor(body):
    weak(live(body=body, title="마녀의 도시", flags=(NOH, MISS)))


@pytest.mark.parametrize("rival", [
    "> " + URL + "1", "https://novelpia.com/viewer/123", "novelpia.com/novel/99",
    "HTTPS://NOVELPIA.COM/novel/99", "“" + URL + "1”", "page.kakao.com/content/123456",
])
def test_c2_rival_before_quote_removal(rival):
    weak(live(body=TITLE + "\n" + rival, flags=(NOH, MISS)))
    weak(live(header=rival, body=TITLE, flags=(NOH, MISS)))


@pytest.mark.parametrize("phrase", ["본 적은 없음", "보지는 않음", "읽다 말았음", "드랍함", "제목만 들어봄", "거름"])
def test_c2_unread_or_dropped(phrase):
    weak(live(body=TITLE + " " + phrase, flags=(NOH, MISS)))


def test_46_1007_filter_is_not_a_skip():
    url = "https://novelpia.com/novel/95998"
    item = live("착한 메갈 히로인은 모르겠고", "제목 거름망\n" + url, flags=(NOH, MISS),
                title="30세 도태남과 25세 페미니스트", url=url)
    assert f"{MARK}v1:C2;url={url};signal=url" in item["reason_lines"]
    assert item["work_attribution"]["strong_cue"]


def test_47_847_and_excluded_blocks():
    weak(live(body="타락 재밌네", title="타락", flags=(NOH, MISS)))
    for kind in ("quote", "comment", "ocr", "image"):
        weak(live(blocks=[dict(type=kind, text=TITLE + " " + URL)], flags=(NOH, MISS)))


@pytest.mark.parametrize("flag", ["t2_discovery", "t2_character_lookup", "candidate_source_t2", "pre_post_listing",
                                  "l1_product_rebound", "direct_url_preserved", "zero_stub_alternative",
                                  "single_entity_only", "store_edition_rebound"])
def test_35_166_40_235_44_421_no_t2_or_swaps(flag):
    weak(live("백서연 까고 나니까", flags=(SG, flag)))


@pytest.mark.parametrize("name,title,number,other,verified", [
    pytest.param("근홍이", "괴담에 휘말렸다", 363195, "https://novelpia.com/novel/376628", True, id="48-52"),
    pytest.param("진철햄", "괴담 호텔 탈출기", 102155, "https://novelpia.com/novel/325355", False, id="48-1013"),
    pytest.param("연민하", "아카데미 악당영애 교정하기", 264382, "https://ridibooks.com/books/6038046308", True, id="45-850"),
])
def test_c3_same_work_listings(name, title, number, other, verified):
    url = f"https://novelpia.com/novel/{number}"
    siblings = [dict(title=title.replace(" ", ""), url=other, binding_verified=verified)]
    args = dict(header=name + " 리뷰", title=title, character=name, flags=(SG,), siblings=siblings, url=url)
    item = live(**args)
    assert f"{MARK}v1:C3;url={url};signal=character" in item["reason_lines"]
    assert item["work_attribution"]["strong_cue"]
    weak(live(**args, shared=True))
    siblings.append(dict(title="별개 작품", binding_verified=False))
    weak(live(**args))


@pytest.mark.parametrize("name,title,flags", [
    pytest.param("에리카", TITLE, ("author_title_other_official_work", "author_headline_competitors", SG), id="48-552"),
    pytest.param("규붕이", "괴담에 휘말렸다", ("single_entity_only", "image_dependent_short_body",
                 "single_character_image_dependent", "single_character_uncorroborated_headline", SG), id="46-786"),
])
def test_c3_rival_or_image_risks_survive_sibling_grouping(name, title, flags):
    weak(live(name + " 리뷰", title=title, character=name, flags=flags,
              siblings=[dict(title=title, url=URL + "2", binding_verified=True)]))
    weak(live(name + " 리뷰", title=title, character=name, flags=(SG,), shared=True))


def test_character_requires_unique_l1_owner_and_headline():
    weak(live("백서연 리뷰", flags=(SG,), shared=True))
    weak(live("백서연 리뷰", flags=(SG,), l1=False))
    weak(live(body="백서연 리뷰", flags=(SG,)))
    weak(live("백서연 리뷰", flags=(SG,), role="primary_work_meta"))
    # 47#210. A wrong unique L1 registration is still trusted. Catalogue repair is separate.
    known = live("오혜서는 모르니까 용감하네", title="죽었다 깨어도 수선", flags=(SG,), character="오혜서")
    assert known["work_attribution"]["strong_cue"]


@pytest.mark.parametrize("rule,header,body,flags", [
    ("C1", "예언의아이 리뷰", "", (NOH,)), ("C1", "백서연 리뷰", "", (NOH,)),
    ("C2", "읽는 중", TITLE, (NOH, MISS)), ("C2", "읽는 중", URL, (NOH, MISS)),
    ("C3", "백서연 리뷰", "", (SG,)),
])
@pytest.mark.parametrize("prior", [False, True])
def test_live_json_offline_all_fields(rule, header, body, flags, prior):
    proof = dict(official_url=URL, verified_display_title=TITLE, author="작가명")
    if prior:
        proof.update(first_published_at="2023-01-01", first_published_source=tiers.OWNED,
                     first_episode_published_at="2023-01-01", first_episode_published_source=tiers.OWNED)
    item = live(header, body, flags=flags, receipt=proof)
    markers = [x for x in item["reason_lines"] if x.startswith(MARK)]
    assert len(markers) == 1 and markers[0].startswith(f"{MARK}v1:{rule};url={URL};signal=")
    assert item["work_attribution"]["strong_cue"] and item["work_attribution"]["u1_title_author_match"]
    assert item["product_tier"]["prior_date_verified"] is prior
    assert item["product_tier"]["first_episode_verified"] is prior
    assert item["review_queue"]["product_defer_reason"] is None
    weak(live(header, body, flags=flags, receipt=proof, extra=("product_defer=" + tiers.STORE_USE_MISMATCH,)))


@pytest.mark.parametrize("alter", [
    "duplicate", "conflict", "C4", "v2", "malformed", "nonstring", "unknown", "extra", "url", "approved",
    "uev_confirmed", "uev_identity", "uev_attr", "uev_discourse", "u1_verified_receipt", "defer",
    "uev_triggers", "bad_a", "saved_a", "wrong_rule", "missing_approval", "mixed_trigger", "false_confirmation",
])
def test_replay_rejects_tampering(alter):
    item = live("백서연 리뷰", flags=(SG,))
    lines = item["reason_lines"]
    line = lines[-1]
    if alter == "duplicate":
        lines.append(line)
    elif alter == "conflict":
        lines.append(line.replace("C3", "C1"))
    elif alter == "nonstring":
        lines.append({"bad": True})
    elif alter in {"C4", "v2", "url", "wrong_rule", "malformed"}:
        lines[-1] = {"C4": line.replace("C3", "C4"), "v2": line.replace("v1", "v2"),
                     "url": line.replace(URL, URL + "7"), "wrong_rule": line.replace("C3", "C1"),
                     "malformed": " " + line}[alter]
    elif alter in {"unknown", "extra", "mixed_trigger"}:
        idx = lines.index("uev_triggers=" + SG)
        lines[idx] += "," + {"unknown": "future_flag", "extra": "single_new", "mixed_trigger": NOH}[alter]
    elif alter == "approved":
        item["product_tier"]["uev_approved_url"] = URL + "7"
    elif alter == "missing_approval":
        item["product_tier"].pop("uev_approved_url")
    elif alter == "false_confirmation":
        item["uev_confirmed"] = False
    elif alter == "defer":
        lines.append("product_defer=bad")
    elif alter == "saved_a":
        item["work_attribution"]["u1_title_author_match"] = False
    elif alter == "bad_a":
        lines[:] = [x.replace("홍길동", "") for x in lines]
    else:
        lines[:] = [x for x in lines if not x.startswith(alter)]
    assert not tiers.classify_row({"identity": item})["work_attribution"]["strong_cue"]


@pytest.mark.parametrize("rule", ["C1", "C2", "C3"])
def test_process_post_to_json_and_back(rule):
    from test_wave32_uev_verifier import BODY, WORK, _RoleLLM, _StubCatalog, _cand, _post, _t1

    header = "요즘 감상" if rule == "C2" else "하윤슬 표정이 대박이던데"
    body = {"C1": BODY, "C2": WORK + " 보다가 울었다", "C3": "오늘 진짜 재밌었다"}[rule]
    candidate = _cand(aliases=(), match_type="character", matched_surface="하윤슬") if rule == "C3" else _cand()
    catalog = _StubCatalog([candidate])
    catalog.lookup_character = lambda key: [candidate] if key == "하윤슬" else []
    text = f"# {WORK}\n작가 솔바람붓\n" + "아주 재미난 우편선 소설입니다. " * 10
    info = dict(title=WORK, author="솔바람붓", page_type="novel_page", fetch_method="crawl4ai")
    client = SimpleNamespace(fetch=lambda url: dict(url=url, text=text, structured_info=info))
    llm = _RoleLLM(_t1("하윤슬", "title") if rule == "C3" else _t1(body, "body"))
    instance = pipeline.HybridM3Pipeline(llm=llm, mcp=client, catalog=catalog, enable_t2=False,
                                         verifier_mode="hybrid_routed")
    row = json.loads(instance.process_post(_post(header, body)).model_dump_json())
    identity = row["identity"]
    assert identity["reason_lines"][-1].startswith(f"{MARK}v1:{rule};")
    assert identity["work_attribution"]["strong_cue"]
    assert all(identity[k] == value for k, value in tiers.classify_row(row).items())


def episode(ordinal, key, title="이 년차 무림인의 하루", day="23.08.03", adult=False):
    badge = '<span class="b_adult">19</span>' if adult else ""
    return (f'<tr data-episode-no="{key}"><td><span class="b_free">무료</span>{badge}'
            f'<b><i id="bookmark_{key}" style="display:none"></i>{title}</b>'
            f'<span>EP.{ordinal}</span></td><td>{day}</td></tr>')


def rendered(number="217943", rows=None):
    if rows is None:
        rows = [episode(0, 2670147, "무림초출"), episode(1, 2670148), episode(2, 2670150, "다음 날", "23.08.04")]
    return (f'<html><head><title>{TITLE}</title></head><body><h1>{TITLE}</h1>'
            f'<p>작가 홍길동</p><p>{"주인공의 첫 모험을 그린 소설입니다. " * 6}</p>'
            '<script>async function episode_list() { const params = {'
            f'"novel_no":"{number}", "sort":"DOWN"'
            '}; }</script><div id="episode_list"><table id="episode_table"><tbody>'
            + "".join(rows) + '</tbody></table>'
            + f"""<a onclick="localStorage['novel_page_{number}']=1">1</a></div></body></html>""")


def fetch(monkeypatch, url, raw, final=None):
    calls = []

    def crawl(target, **kwargs):
        calls.append(target)
        return dict(html=raw, markdown=f"# {TITLE}\n작가 홍길동\n" + "새로운 연재 소설입니다. " * 8,
                    status_code=200, final_url=final or url)

    monkeypatch.setattr(server, "_crawl4ai_fetch", crawl)
    monkeypatch.setattr(server.httpx.Client, "send", lambda *a, **k: pytest.fail("extra HTTP request"))
    result = server.mcp_fetch(server.FetchRequest(url=url))
    assert calls == [url]
    return result


@pytest.mark.parametrize("number,rows,day", [
    ("217943", None, "2023-08-03"),
    ("309830", [episode(1, 3926507, "내다버린 3년", "24.10.04", True)], "2024-10-04"),
    ("1082", [episode(1, 15681, "코볼트 사냥", "21.01.28", True)], "2021-01-28"),
    ("4715", [episode(1, 74955, "1화", "21.03.06")], "2021-03-06"),
])
def test_rendered_through_cache_live_output_and_replay(monkeypatch, number, rows, day):
    url = "https://novelpia.com/novel/" + number
    raw = rendered(number, rows)
    assert not gate.page_publication_fields(url, html_text=raw).get("first_episode_published_at")
    response = fetch(monkeypatch, url, raw)
    info = response["structured_info"]
    assert info["first_episode_evidence"] == EVIDENCE
    assert info["first_episode_published_source"] == tiers.OWNED
    assert info["first_episode_published_at"] == day
    cache = gate.OfficialMetaCache()
    instance = pipeline.HybridM3Pipeline(llm=None, mcp=SimpleNamespace(fetch=lambda _: response), meta_cache=cache)
    page = cache.get_or_fetch(url, instance.mcp, current_run=True)
    assert page["status"] == "verified"
    receipt = cache.live_receipt(url, page)
    assert receipt["first_episode_published_at"] == day
    for created, expected in [(day, False), ("2025-01-01", True)]:
        identity = live("예언의아이 리뷰", url=url, instance=instance, page=page, receipt=receipt, created=created)
        assert identity["product_tier"]["first_episode_verified"] is expected
        assert identity["search_health"]["retrieval_diagnostics"]["first_episode_evidence"] == EVIDENCE


@pytest.mark.parametrize("old,new", [
    ("novel_page_217943", "novel_page_1"),
    ("novel_page_217943", "novel_page_217943 novel_page_2"),
    ('"novel_no":"217943"', '"novel_no":"9"'),
    ('"novel_no"', '"other"'), ("episode_list()", "unused()"),
    ('"DOWN"', '"UP"'), ("EP.1", "EP.5"), ("EP.2", "EP.4"),
    ("2670150", "2670147"), ("2670150", "2670148"), ("23.08.04", "23.07.01"),
    ("23.08.04", "23.02.30"), ("23.08.04", "99.01.01"),
    ("23.08.03", "99.08.03"), ("23.08.03", "23.08.03 23.08.04"),
    ("23.08.03", "23.08.03<span>23.08.04</span>"),
    ('<div id="episode_list">', '<div id="episode_list"></div><div id="episode_list">'),
    ('<body>', '<body hidden>'), ("<tbody>", '<table id="episode_table"></table><tbody>'),
    ("이 년차 무림인의 하루", "비공개"), ("이 년차 무림인의 하루", "2화"),
    ("이 년차 무림인의 하루", ""), ("bookmark_2670148", "bookmark_999"),
    ("<tr ", '<tr hidden '), ("<tr ", '<tr style="display:none" '),
    ("<tr ", '<tr data-episode-no="98" '), ("23.08.03", ""),
])
def test_bad_dom_fails_closed(old, new):
    assert old in rendered()
    assert not server._novelpia_first_episode_fields(rendered().replace(old, new), URL, URL)


def test_blank_script_lines_are_linear():
    raw = rendered().replace("<script>", "<script>" + "\n" * 60_000)
    start = perf_counter()
    fields = server._novelpia_first_episode_fields(raw, URL, URL)
    assert perf_counter() - start < 0.5
    assert fields["first_episode_published_at"] == "2023-08-03"


@pytest.mark.parametrize("start", [0, 1])
def test_later_notice_does_not_advance_or_reset_episode_order(start):
    pair = [episode(start, 10), episode(start + 1, 11)]
    notice = episode(2, 12, "휴재 안내").replace("EP.2", "공지")
    tail = episode(start + 2, 13)
    raw = rendered(rows=[*pair, notice, tail])
    assert server._novelpia_first_episode_fields(raw, URL, URL)["first_episode_published_at"] == "2023-08-03"
    for rows in ([notice, tail], [pair[0], notice, tail], [episode(0, 10), episode(2, 11), notice],
                 [episode(2, 10), episode(1, 11), notice], [*pair, notice, episode(start + 3, 13)],
                 [*pair, notice, episode(start + 2, 11)], [*pair, notice, episode(start + 2, 13, day="23.08.02")],
                 [*pair, notice.replace("공지", "EP.02"), tail],
                 [*pair, notice.replace("23.08.03", "23.08.03<span>23.08.03</span>"), tail]):
        assert not server._novelpia_first_episode_fields(rendered(rows=rows), URL, URL)


def test_275975_title_verbatim_rejected_by_pinned_gate(monkeypatch):
    url = "https://novelpia.com/novel/275975"
    title = "002. 저 버튜버가 하고 싶은데요 (2)"
    raw = rendered("275975", [episode(1, 3507704, title, "24.05.09")])
    seen = []
    original = gate.page_publication_fields

    def record(url, *, html_text):
        seen.append(html_text)
        return original(url, html_text=html_text)

    monkeypatch.setattr(gate, "page_publication_fields", record)
    assert not server._novelpia_first_episode_fields(raw, url, url)
    assert len(seen) == 1 and "EP.1 " + title in seen[0] and "bookmark" not in seen[0]


@pytest.mark.parametrize("url", [URL + "?id=2", URL + "/", URL + "#fragment", URL + "abc", URL + "１",
                                 URL.replace(".com", ".com.invalid"), URL.replace("https:", "http:")])
def test_exact_url(url):
    assert not server._novelpia_first_episode_fields(rendered(), url, url)


def test_limits_and_missing_or_descending_list():
    for raw in [rendered() + " " * 3_000_000, rendered(rows=[]),
                rendered(rows=[episode(2, 102), episode(1, 101)]), rendered(rows=[episode(0, 50)]),
                "작성된 글을 찾을 수 없습니다", '<script>{"lastVolumeUpdateDate":"2020-01-01"}</script>']:
        assert not server._novelpia_first_episode_fields(raw, URL, URL)
    assert not server._novelpia_first_episode_fields(rendered(), URL, URL + "1")
    assert not server._novelpia_first_episode_fields(rendered(), URL, None)


def test_update_date_injection_ignored():
    raw = rendered() + '<script>{"lastVolumeUpdateDate":"2020-01-01"}</script>'
    assert server._novelpia_first_episode_fields(raw, URL, URL)["first_episode_published_at"] == "2023-08-03"


@pytest.mark.parametrize("message", ["삭제된 작품", "비공개 작품", "작성된 글을 찾을 수 없습니다"])
def test_inactive_bridge_page(monkeypatch, message):
    info = fetch(monkeypatch, URL, rendered().replace("<body>", "<body>" + message))["structured_info"]
    assert not info.get("first_episode_published_at") and "first_episode_evidence" not in info


def test_wave41_existing_date_takes_precedence(monkeypatch):
    raw = (f'<html><head><title>{TITLE}</title></head><body><h1>{TITLE}</h1><p>{"소설 소개 " * 40}</p>'
           '<ul class="episode-list" data-novel-no="217943"><li data-episode-no="1">'
           'EP.1 첫 만남 <span>23.05.01</span> 무료</li></ul></body></html>')
    original = gate.page_publication_fields(URL, html_text=raw)
    assert original["first_episode_published_at"] == "2023-05-01"
    monkeypatch.setattr(server, "_novelpia_first_episode_fields", lambda *a: pytest.fail("fallback ran"))
    info = fetch(monkeypatch, URL, raw)["structured_info"]
    assert all(info[key] == value for key, value in original.items())
    assert "first_episode_evidence" not in info
