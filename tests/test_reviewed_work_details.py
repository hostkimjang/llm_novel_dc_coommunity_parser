from types import SimpleNamespace

import pytest

from llm_batch.agentic_pipeline import AgenticPipeline
from llm_batch.domain.models import DetectedTitle
from llm_batch.experts.orchestrator import ConversationContext, ExpertType, Orchestrator
from llm_batch.grounding.reviewed_work_details import (
    REVIEWED_WORK_DETAILS,
    match_reviewed_work,
    rendered_kakao_novel,
)


@pytest.mark.parametrize(("headline", "body", "comments", "has_image", "title"), [
    ("빌환 표지 바뀌었네", "시엘이랑 세냐가 같이 있는 일러", "", True, "빌어먹을 환생"),
    ("괴담동 7연참", "오직재미 사랑한다", "", False, "괴담 동아리"),
    ("이번 화 이티알이 참 좋았음", "", "", False, "이세계 TRPG 게임마스터"),
    ("악당영애 교정은 하렘임?", "왜 여주가 떠날 수밖에 없었는지", "", False, "아카데미 악당영애 교정하기"),
    ("마왕의게임도 그런가?", "중도 하차했음", "RTS 내용 아니었나", False, "마왕의 게임"),
    ("마좋좋좋 엔딩 감상", "", "", False, "마법 좋아좋아좋아"),
    ("세종파딱 고증 말 많았는데 노벨피아 공모전 대상", "", "", False, "세종의 종신재상이 되었다"),
])
def test_requires_independent_work_cue(headline, body, comments, has_image, title):
    rule = match_reviewed_work(headline, body, comments, has_image=has_image)
    assert rule and rule.title == title


@pytest.mark.parametrize(("headline", "body", "comments", "has_image"), [
    ("빌환 표지 변경", "시엘이랑 세냐", "", False),
    ("빌환 표지 변경", "시엘만 있네", "", True),
    ("괴담동 5연참", "다른 작품 얘기도 함", "", False),
    ("괴담동 웹툰 5연참", "오직재미 원작", "", False),
    ("이티알 뭔 뜻임", "이번화 좋았음", "", False),
    ("악당영애 교정 하렘임?", "로판 장르 말하는 거", "", False),
    ("마왕의게임 어떤가", "중도하차", "게임이었나", False),
    ("마좋좋좋 결말 비교", "", "", False),
    ("세종파딱이 게시판 관리 잘함", "노피아 1위", "", False),
    ("무친년 연재 바라지도 않음", "일기라도 올려달라", "이틀만 더 쉬겠습니다", False),
])
def test_bare_alias_or_competing_context_is_not_enough(headline, body, comments, has_image):
    assert match_reviewed_work(headline, body, comments, has_image=has_image) is None


def test_kakao_render_requires_matching_byline_novel_media_and_chapters():
    rule = next(rule for rule in REVIEWED_WORK_DETAILS if rule.surface == "괴담동")
    detail = "본문 바로가기\n괴담 동아리오직재미\n\n웹소설현판\n홈탭\n## 전체 806\n* 괴담 동아리 1화 20.04.01"
    assert rendered_kakao_novel(detail, rule)
    assert not rendered_kakao_novel(detail.replace("웹소설현판", "웹툰"), rule)
    assert not rendered_kakao_novel(detail.replace("오직재미", "동명작가"), rule)
    assert not rendered_kakao_novel(detail.split("##")[0], rule)


@pytest.mark.parametrize(("headline", "body", "comments", "expected"), [
    ("갤질의사 괜히봤네", "벌써다봤는데", "", "댓글 보는 천재 의사"),
    ("뭐지? 버근가?", "갤질의사 분명 보기시작한지 얼마 안됐는데 왜 벌써 마지막화임?", "", "댓글 보는 천재 의사"),
    ("갤질의사 괜히봤네", "갤질의사 보기시작했는데 벌써 다 봤고 마지막화임", "", "댓글 보는 천재 의사"),
    ("그러면 회귀썰에선 산에 있는 바위에 올라가면 어케되냐?", "수상할정도로 중력이 강해지는거임?",
     "고요리 죽이는데 쓸수있을까 당서린이나 너도하가 뒤에서 밀듯", "무한 회귀자인데 썰 푼다"),
    ("ts)마조도사가 걸레물은 아니지 않나", "주인공이 걸레냐 하면 조금 애매", "", "마조 도사는 패배하지 않는다"),
    ("전1시 부유성 초반부터 묵힌거 벌써 다 읽었네", "제국 에피소드 기다려야 하나", "", "전지적 1인칭 시점"),
    ("죽깨수 세계관 선계는 이집트 같네", "ㄹㅇ", "수도자들 출산이 줄면 좋겠네", "죽었다 깨어도 수선"),
    ("박정우 암타 정사는 왜", "전튜버 정사는 주서연이 mma 데뷔하는 엔딩이 나와야 한다", "", "전 버튜버가 하고 싶은데요"),
    ("게이살 명장면은 아리샤 영역전개지", "간지나는 장면임", "미르암도 짠하더라", "아카데미 플레이어를 죽였다"),
    ("이종족 아내들 << ㄹㅇ 갈수록 불쾌해져서 안봄", "얘네들 다 이어지고 행복한거도 보기 싫엇음",
     "후피집 볼 이유가 없네", "섞일 수 없는 이종족 아내들"),
    ("이종족 아내들 << ㄹㅇ 갈수록 불쾌해져서 안봄", "요즘 자주 보이는 소재다", "후피집 볼 이유가 없네", None),
    ("이종족 아내들 나오는 작품 추천좀", "얘네들 다 이어지고 행복한거도 보기 싫엇음", "후피집 볼 이유가 없네", None),
    ("전1독시 회사설은 드리프트 당했다 하는거 이해되는데", "표지부터 보고 굳이 쳐봤으면서 왜 당했다고 함?", "연재 초기부터 그랬음", "전지적 독자 시점"),
    ("중요) 장삐들아 급함", "헌터대장장이 볼만함?",
     "몸파는용가리보다 별로야 대장장이 아니고 가챠긴 한데", "헌터들이 집착하는 유일 대장장이가 되었다"),
    ("중요) 장삐들아 급함", "헌터대장장이 볼만함? - dc official App",
     "몸파는용가리보다 별로야 대장장이 아니고 가챠긴 한데", "헌터들이 집착하는 유일 대장장이가 되었다"),
    ("중요) 장삐들아 급함", "헌터대장장이 볼만함?", "대장장이 아니고 가챠긴 한데", None),
    ("중요) 장삐들아 급함", "헌터대장장이 같은 작품 추천좀",
     "몸파는용가리보다 별로야 대장장이 아니고 가챠긴 한데", None),
    ("장붕이들아 이 작품 뭐임", "헌터대장장이 볼만함?",
     "몸파는용가리보다 별로야 대장장이 아니고 가챠긴 한데", None),
    ("박정우 암타 정사는 왜", "전튜버 결말만 기억남", "", None),
    ("게이살 명장면은 아리샤 영역전개지", "장면임", "다른 소설 추천", None),
    ("전1독시 회사설 중 뭐 볼까", "표지 봤으면서 왜 당했다고 함?", "연재 초기부터 그랬음", None),
    ("헌살법 장웨이 쎄네", "", "장붕아 날 낚았어?", None),
    ("괴담동 한 10월 30일쯤 다시 장기휴재각일듯", "크리스마스때 복귀할듯", "", None),
    ("바르바로이 이티알 같은 작품 추천좀", "", "", None),
    ("회귀썰에선 산에 있는 바위에 올라가면 어케 되냐?", "중력이 강해지나", "일반적인 회귀물 질문", None),
])
def test_expanded_sample_requires_the_authored_work_context(headline, body, comments, expected):
    match = match_reviewed_work(headline, body, comments, has_image=True)
    assert (match.title if match else None) == expected


@pytest.mark.parametrize("reviewed", [True, False])
def test_short_post_semantic_demotion_only_defers_with_reviewed_source(monkeypatch, reviewed):
    post = {"post_id": 11657012, "title": "갤질의사 괜히봤네",
            "content_blocks": [{"type": "text", "text": "벌써다봤는데"}]}
    rule = match_reviewed_work(post["title"], "벌써다봤는데", "", has_image=False)
    search_calls = []
    def search(query, purpose):
        search_calls.append((query, purpose))
        return []

    orchestrator = Orchestrator(experts={ExpertType.DISCOURSE: object()},
                                search_fn=search, max_iterations=1, monitor_enabled=False)
    execute_searches = orchestrator._execute_searches

    def expert(kind, context, _config):
        if kind is ExpertType.GATEKEEPER:
            result = {"is_noise": False, "post_type": "community_banter",
                      "detected_entities": {}, "search_requests": []}
        else:
            result = {"discourse_analysis": {
                "primary_domain": "novel_literature", "intent": "community_banter",
                "warnings": ["semantic_seed_review_specific_work_denied"],
                "semantic_seed_review": {"is_specific_work_discussion": False},
            }}
        context.set_expert_output(kind, result)
        return result

    class InitialSearchReached(Exception):
        pass

    def verify_search(requests, post_id, **kwargs):
        assert post_id == 11657012
        execute_searches(requests, post_id, **kwargs)
        assert ('site:novelpia.com "댓글 보는 천재 의사" "렛츠두딧스"', "reviewed_work_detail_verify") in search_calls
        raise InitialSearchReached

    monkeypatch.setattr(orchestrator, "_try_fast_path", lambda *_: None)
    monkeypatch.setattr(orchestrator, "_call_expert", expert)
    monkeypatch.setattr(orchestrator, "_execute_searches", verify_search)
    if reviewed:
        with pytest.raises(InitialSearchReached):
            orchestrator.process(post, [], {}, reviewed_work=rule)
    else:
        ctx = orchestrator.process(post, [], {})
        assert ctx.get_expert_output(ExpertType.GATEKEEPER)["is_noise"]


def _chapter_post():
    return {
        "title": "보통 심법은 내공을 얻는 게 목적아님?",
        "content": ["대체 분양심법, NTR 심법은 무슨 목적으로 만든 거야"],
        "image_enrichment": [{
            "explicit_work_title": "무한 회귀자인데 썰 푼다",
            "explicit_author_name": "신노아",
            "promotion_eligible": True,
            "title_role": "work_title",
            "focus_role": "work_anchor",
            "evidence_type": "explicit_text",
            "surface_type": "quoted_text_screenshot",
            "ocr_text": "이른바 분양심법. 무한 회귀자인데 썰 푼다 신노아 | 481화 KAKAOPAGE",
        }],
    }


@pytest.mark.parametrize("variant", [
    "exact", "missing_character", "summary_only_character", "wrong_author",
    "wrong_body", "missing_comment", "conflicting_image_title", "separate_images",
])
def test_reviewed_saint_excerpt_requires_both_names_in_one_source(variant):
    headline = "ts) 진짜 papapa 미친 새끼임???"
    body = "내연녀는 시발아 ㅋㅋㅋㅋㅋ"
    comment = "살아있던 남동생 몸에\n죽은 여동생이랑 죽은 성녀 영혼이 들어감"
    item = {
        "surface_type": "quoted_text_screenshot",
        "evidence_type": "scene_inference_only",
        "focus_role": "incidental_visual",
        "promotion_eligible": False,
        "ocr_text": "어셔는 베르시아를 봤다. 남동생이 여동생이자 내연녀가 됐다는 말이네요.",
    }
    images = [item]
    if variant == "missing_character":
        item["ocr_text"] = item["ocr_text"].replace("베르시아를", "그녀를")
    elif variant == "summary_only_character":
        item["summary"] = "베르시아가 등장함"
        item["ocr_text"] = item["ocr_text"].replace("베르시아를", "그녀를")
    elif variant == "wrong_author":
        headline = headline.replace("papapa", "other")
    elif variant == "wrong_body":
        body = "그림 예쁘네"
    elif variant == "missing_comment":
        comment = ""
    elif variant == "conflicting_image_title":
        item["explicit_work_title"] = "다른 작품"
    elif variant == "separate_images":
        images = [dict(item, ocr_text=item["ocr_text"].replace(name, "인물"))
                  for name in ("어셔", "베르시아")]
    match = match_reviewed_work(headline, body, comment, has_image=True, image_items=images)
    if variant == "exact":
        assert match.title == "성녀님, 천박하세요!"
        assert match.anchor_type == "image"
        assert match.url == "https://novelpia.com/novel/314912"
    else:
        assert match is None


@pytest.mark.parametrize("variant", [
    "exact", "reviewed_ocr_variant", "unreviewed_typo", "different_image_title",
    "missing_title_in_ocr", "other_body", "different_author", "conflicting_image",
    "explicitly_mentioned_sequel", "unbound_image_variant",
])
def test_ocr_recovery_only_replaces_an_unbound_model_choice(variant, monkeypatch):
    post = _chapter_post()
    image = post["image_enrichment"][0]
    selected = "무한 회귀자인데 또 썰 푼다"
    if variant in {"reviewed_ocr_variant", "unreviewed_typo", "unbound_image_variant"}:
        ocr_title = image["explicit_work_title"].replace("푼다", "푼디" if variant == "unreviewed_typo" else "풀다")
        if variant != "unbound_image_variant":
            image["ocr_text"] = image["ocr_text"].replace(image["explicit_work_title"], ocr_title)
        image["explicit_work_title"] = ocr_title
    elif variant == "different_image_title":
        image["explicit_work_title"] = selected
    elif variant == "missing_title_in_ocr":
        image["ocr_text"] = "분양심법 신노아 | 481화 KAKAOPAGE"
    elif variant == "other_body":
        post["content"] = ["어제 읽은 일반 무협 이야기"]
    elif variant == "different_author":
        image["explicit_author_name"] = "다른 작가"
    elif variant == "conflicting_image":
        post["image_enrichment"].append(dict(image, explicit_work_title=selected))
    elif variant == "explicitly_mentioned_sequel":
        post["content"].append(selected)

    pipeline = AgenticPipeline.__new__(AgenticPipeline)
    pipeline.enable_heretic_live_fetch = True
    rule = next(rule for rule in REVIEWED_WORK_DETAILS if rule.surface == "분양심법")
    transport = {"requested_url": rule.url, "final_url": rule.url, "method": "crawl4ai",
                 "redirected": False, "status_code": 200}
    detail = {"title": rule.title, "author": rule.author, "page_type": "novel_page", "content_status": "active"}
    fetched = []

    def fetch(url):
        fetched.append(url)
        return {"fetch_transport_provenance": transport, "structured_info": detail}

    pipeline.mcp = SimpleNamespace(fetch=fetch)
    monkeypatch.setattr(pipeline, "_record_context_fetch_outcome_from_meta", lambda *args: None)
    ctx = ConversationContext(post_id=11077600, post_data=post, comments=[])
    result = pipeline._recover_reviewed_official_detail(ctx, [], selected_title=selected)
    if variant in {"exact", "reviewed_ocr_variant"}:
        assert fetched == [rule.url]
        assert result and result[1].official_title == rule.title
        assert result[0].anchor_type == "image"
        assert ctx._last_publish_contract.decision.publish_allowed
    else:
        assert result is None
        assert fetched == []


@pytest.mark.parametrize("variant", ["matching_byline", "different_byline", "existing_conflict", "redirect"])
def test_reviewed_munpia_recovers_only_a_bound_rendered_byline(variant, monkeypatch):
    rule = next(rule for rule in REVIEWED_WORK_DETAILS if rule.surface == "게이살")
    info = {"title": rule.title, "page_type": "novel_page", "content_status": "active"}
    if variant == "existing_conflict":
        info["author_byline"] = {"status": "CONFLICT"}
    author = "다른작가" if variant == "different_byline" else "사람살려."
    response = {
        "structured_info": info,
        "text": f"# {rule.title}\n글\n{author}\n총305화\n완결\n조회수\n",
        "fetch_transport_provenance": {
            "requested_url": rule.url, "final_url": rule.url, "method": "crawl4ai",
            "redirected": variant == "redirect", "status_code": 200,
        },
    }
    pipe = AgenticPipeline.__new__(AgenticPipeline)
    pipe.mcp = SimpleNamespace(fetch=lambda url: response)
    pipe.enable_heretic_live_fetch = True
    monkeypatch.setattr(pipe, "_record_context_fetch_outcome_from_meta", lambda *args: None)
    ctx = ConversationContext(
        post_id=9194277, post_data={"title": "게이살 명장면은 아리샤 영역전개지", "content": "좋아하는 장면이다"},
        comments=["미르암 이야기도 좋았다"],
    )
    recovered = pipe._recover_reviewed_official_detail(ctx, [])
    assert bool(recovered) is (variant == "matching_byline")
    assert "author" not in info


@pytest.mark.parametrize("variant", [
    "exact", "headline_echo", "unverified_edition", "different_author", "redirect", "unavailable",
    "different_selection", "prior_insufficient", "prior_conflict",
])
def test_reviewed_official_detail_uses_verified_title_and_typed_publication_gate(variant, monkeypatch):
    pipeline = AgenticPipeline.__new__(AgenticPipeline)
    pipeline.enable_heretic_live_fetch = True
    rule = next(rule for rule in REVIEWED_WORK_DETAILS if rule.surface == "마왕의 게임")
    ctx = SimpleNamespace(
        post_id=123, post_data={"title": "마왕의게임도 그런가?", "content": "중도 하차했음"},
        comments=["RTS 내용 아니었나"],
    )
    transport = {
        "requested_url": rule.url, "final_url": rule.url, "method": "crawl4ai",
        "redirected": False, "status_code": 200,
    }
    detail = {"title": rule.title, "author": rule.author, "page_type": "novel_page", "content_status": "active"}
    if variant == "different_author":
        detail["author"] = "동명작가"
    if variant == "redirect":
        transport.update(redirected=True, final_url="https://series.naver.com/novel/home.series")
    if variant == "unavailable":
        detail["content_status"] = "deleted"

    def fetch(url):
        assert url == rule.url
        return {"fetch_transport_provenance": transport, "structured_info": detail}

    pipeline.mcp = SimpleNamespace(fetch=fetch)
    monkeypatch.setattr(pipeline, "_fetch_with_meta", lambda _: pytest.fail("discovery cache used"))
    monkeypatch.setattr(pipeline, "_record_context_fetch_outcome_from_meta", lambda *args: None)
    if variant in {"prior_insufficient", "prior_conflict"}:
        ctx._last_promotion_gate_state = {
            "candidate_title": rule.title, "candidate_url": rule.url,
            "semantic_publication": {"evidence_status": variant.removeprefix("prior_"),
                                     "media_domain_class": "novel_work", "primary_work_status": "unique"},
        }
    selected = {
        "different_selection": "기존 확정 작품", "headline_echo": ctx.post_data["title"],
        "unverified_edition": f"{rule.title} [E]",
    }.get(variant)
    result = pipeline._recover_reviewed_official_detail(ctx, [], selected_title=selected)
    if variant in {"exact", "headline_echo", "unverified_edition", "prior_insufficient"}:
        assert result[1].official_title == rule.title
        assert ctx._last_publish_contract.decision.publish_allowed
        assert ctx._last_publish_contract.decision.official_url == rule.url
    elif variant == "prior_conflict":
        assert result is None
        assert not ctx._last_publish_contract.decision.publish_allowed
        assert "evidence_conflict" in ctx._last_publish_contract.decision.reason_codes
    else:
        assert result is None
        assert not hasattr(ctx, "_last_publish_contract")
    if variant == "different_selection":
        assert not hasattr(ctx, "_reviewed_official_detail_entry")


@pytest.mark.parametrize("surface", ["이종족 아내들", "어셔·베르시아"])
@pytest.mark.parametrize("bound_to_other_work", [False, True])
def test_reviewed_scope_recovers_only_an_unbound_source_echo(surface, bound_to_other_work, monkeypatch):
    rule = next(rule for rule in REVIEWED_WORK_DETAILS if rule.surface == surface)
    if rule.reviewed_image_characters:
        echo = rule.author
        post = {
            "title": "ts) 진짜 papapa 미친 새끼임???",
            "content_blocks": [{"type": "text", "text": "내연녀는 시발아 ㅋㅋㅋㅋㅋ"},
                               {"type": "image", "url": "https://example.test/scene.png"}],
            "image_enrichment": [{"surface_type": "quoted_text_screenshot",
                                  "ocr_text": "어셔는 베르시아를 봤다. 남동생이 여동생이자 내연녀가 됐다."}],
        }
        comment = "살아있던 남동생 몸에\n죽은 여동생이랑 죽은 성녀 영혼이 들어감"
    else:
        echo = rule.surface
        post = {"title": "이종족 아내들 << ㄹㅇ 갈수록 불쾌해져서 안봄",
                "content": "얘네들 다 이어지고 행복한거도 보기 싫엇음"}
        comment = "후피집 볼 이유가 없네"
    ctx = ConversationContext(post_id=1, post_data=post, comments=[comment])
    candidate = DetectedTitle(official_title=echo,
                              heretic_url="https://novelpia.com/novel/1" if bound_to_other_work else None)
    fetched = []

    def fetch(url):
        fetched.append(url)
        return {
            "fetch_transport_provenance": {"requested_url": url, "final_url": url, "method": "crawl4ai",
                                           "redirected": False, "status_code": 200},
            "structured_info": {"title": rule.title, "author": rule.author, "page_type": "novel_page",
                                "content_status": "active"},
        }

    pipeline = AgenticPipeline.__new__(AgenticPipeline)
    pipeline.enable_heretic_live_fetch = True
    pipeline.mcp = SimpleNamespace(fetch=fetch)
    monkeypatch.setattr(pipeline, "_record_context_fetch_outcome_from_meta", lambda *args: None)
    result = pipeline._recover_reviewed_official_detail(ctx, [candidate], selected_title=echo)
    if bound_to_other_work:
        assert result is None
        assert fetched == []
    else:
        assert fetched == [rule.url]
        assert result[1].official_title == rule.title
        assert ctx._last_publish_contract.decision.official_url == rule.url


@pytest.mark.parametrize(("surface", "headline", "body", "comments", "anchor"), [
    ("마좋좋좋", "마좋좋좋 엔딩 감상", "마지막 전개가 재밌었어", [], "title_alias"),
    ("마왕의 게임", "마왕의게임도 그런가?", "중도 하차했음", ["RTS 내용 아니었나"], "title_exact"),
    ("헌터대장장이", "중요) 장삐들아 급함", "헌터대장장이 볼만함?",
     ["몸파는용가리보다 별로야", "대장장이 아니고 가챠긴 한데"], "title_alias"),
    ("이종족 아내들", "이종족 아내들 << ㄹㅇ 갈수록 불쾌해져서 안봄", "얘네들 다 이어지고 행복한거도 보기 싫엇음",
     ["후피집 볼 이유가 없네"], "title_alias"),
])
def test_serializer_publishes_verified_reviewed_work(surface, headline, body, comments, anchor, tmp_path):
    rule = next(rule for rule in REVIEWED_WORK_DETAILS if rule.surface == surface)

    def fetch(url):
        if url != rule.url:
            return None
        return {
            "fetch_transport_provenance": {"requested_url": url, "final_url": url, "method": "crawl4ai",
                                           "redirected": False, "status_code": 200},
            "structured_info": {"title": rule.title, "author": rule.author, "page_type": "novel_page",
                                "content_status": "active"},
        }

    pipe = AgenticPipeline(llm=SimpleNamespace(), mcp=SimpleNamespace(fetch=fetch, search=lambda *a, **k: []),
                           output_dir=tmp_path, max_iterations=1)
    pipe.enable_heretic_live_fetch = True
    ctx = ConversationContext(post_id=987, post_data={"title": headline, "content": body}, comments=comments)
    identity = pipe._context_to_output(ctx).model_dump(mode="json")["identity"]
    assert identity["publication_status"] == "published"
    assert identity["is_resolved_work_discussion"] is True
    assert identity["anchor_type"] == anchor
    assert identity["novel_identity"]["official_title"] == rule.title
    assert identity["novel_identity"]["heretic_url"] == rule.url
