"""AdaptiveChain 계열 fetch와 source-bound 직접 상세 확인이 ctx.fetched_page_info에 주 경로와 같은 모델용
정보를 넣는지 확인한다.

문피아 상세의 author_byline은 다시 확인용으로 페이지 HTML 전체(source_text)를 담는다. 주 경로는 이번 소비용 복사본의
저자 근거를 다시 확인(qualify_munpia_fetch)하고 요약(model_facing_author_metadata)해 넣는데, AdaptiveChain 경로와
source-bound 직접 상세 확인은 원본 응답을 그대로 넣어 HTML이 ctx에 남았다.
"""
from __future__ import annotations

import hashlib
import json
import sys
from copy import deepcopy
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from llm_batch.experts.orchestrator import ConversationContext, Orchestrator  # noqa: E402
from llm_batch.grounding.munpia_author_byline import byline_evidence  # noqa: E402

URL = "https://www.munpia.com/novel/detail/484481"
TITLE = "진좀비무쌍 무한좀비수선전"
HTML = (
    "<!DOCTYPE html><html><head><title>" + TITLE + " - 문피아</title></head><body>"
    "<div><h1>" + TITLE + "</h1><h2>좀비작가</h2></div>"
    "<p>" + "lorem " * 35000 + "</p></body></html>"
)


def _munpia_result(proof: dict) -> dict:
    return {
        "url": URL,
        "final_url": URL,
        "domain": "www.munpia.com",
        "text": TITLE + " 작품 소개",
        "structured_info": {
            "page_type": "novel_page",
            "title": TITLE,
            "author": "좀비작가",
            "content_status": "active",
            "author_byline": proof,
        },
        "fetch_transport_provenance": {"requested_url": URL, "final_url": URL, "method": "crawl4ai", "status_code": 200},
    }


def test_munpia_byline_html_is_summarized_like_main_path():
    proof = byline_evidence(URL, TITLE, HTML, kind="html")
    assert proof["status"] == "VERIFIED" and len(proof["source_text"]) > 200_000
    result = _munpia_result(proof)
    original = deepcopy(result)

    entry = Orchestrator._model_facing_fetch_result(URL, result)

    structured = entry["structured_info"]
    assert structured["author"] == "좀비작가"
    assert "source_text" not in structured["author_byline"]
    assert structured["author_byline"]["source_sha256"] == proof["source_sha256"]
    assert structured["author_byline"]["status"] == "VERIFIED"
    # 다시 확인한 관찰 기록도 모델에는 상태만 넘긴다(원문 근거 목록 제외).
    assert structured["author_byline_observation"] == {
        "status": "VERIFIED", "url": URL, "title": TITLE, "publication_authority": False,
    }
    assert len(json.dumps(entry, ensure_ascii=False)) < 5_000
    # 다른 판정이 읽는 최상위 값은 그대로 두고, 캐시에 있는 원본 응답은 바꾸지 않는다.
    for key in ("url", "final_url", "domain", "text", "fetch_transport_provenance"):
        assert entry[key] == original[key]
    assert result == original and entry is not result


def test_unverifiable_byline_drops_author_like_main_path():
    proof = byline_evidence(URL, TITLE, HTML, kind="html")
    proof["name"] = "다른작가"  # 원문으로 다시 만들 수 없는 근거
    result = _munpia_result(proof)

    entry = Orchestrator._model_facing_fetch_result(URL, result)

    structured = entry["structured_info"]
    assert "author" not in structured and "author_byline" not in structured
    assert structured["author_byline_observation"]["status"] == "INVALID"
    assert "lorem" not in json.dumps(entry, ensure_ascii=False)


def test_other_platform_result_keeps_content_in_a_copy():
    result = {
        "url": "https://novelpia.com/novel/233173",
        "text": "죽었다 깨어도 수선 소개",
        "structured_info": {"page_type": "novel_page", "title": "죽었다 깨어도 수선", "author": "작가"},
    }
    original = deepcopy(result)

    entry = Orchestrator._model_facing_fetch_result(result["url"], result)

    assert entry == original
    assert entry is not result and entry["structured_info"] is not result["structured_info"]


class _FreshMunpiaDetail:
    """source-bound 직접 상세 확인이 쓰는 fetch 소유자. 네트워크 없이 새로 가져온 문피아 상세를 돌려준다."""

    def __init__(self, result: dict):
        self.result = result

    def fetch(self, url):
        raise AssertionError("metadata-aware fetch must be used")

    def _fetch_with_meta(self, url):
        assert url == URL
        return self.result, {
            "from_cache": False, "enumeration_finished": True, "error_status": "NONE",
            "degraded": False, "possible_throttle": False, "attempted_count": 1, "raw_count": 1,
        }

    def _same_run_fetched_detail_entry_supports_title(self, info, title):
        return info is self.result and title == TITLE


def test_source_bound_direct_detail_enters_ctx_as_model_facing_copy(tmp_path):
    proof = byline_evidence(URL, TITLE, HTML, kind="html")
    result = _munpia_result(proof)
    result["fetch_transport_provenance"]["redirected"] = False
    original = deepcopy(result)
    owner = _FreshMunpiaDetail(result)
    orchestrator = Orchestrator({}, fetch_fn=owner.fetch, page_cache_dir=tmp_path / "cache",
                                page_cache_enabled=False, monitor_enabled=False)
    ctx = ConversationContext(post_id=7, post_data={"title": "", "content": ""}, comments=[])
    ctx.run_id = "run-source-bound"
    receipt = {"engine": "naver", "query": TITLE}
    digest = hashlib.sha256(json.dumps(
        receipt, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    ctx._source_bound_direct_pending = [{
        "run_id": "run-source-bound", "post_id": "7", "source_receipt_sha256": digest,
        "query": TITLE, "purpose": "official_title_verify", "url": URL, "engine": "naver",
    }]

    verified = orchestrator._resolve_source_bound_direct_details(
        ctx, {"query": TITLE, "source_binding": {"source_receipt": receipt}})

    # 채택 판정은 그대로다. 원본 응답으로 확인한 저자와 공식 상세가 후보로 돌아온다.
    assert [item["url"] for item in verified] == [URL]
    assert verified[0]["source_author"] == "좀비작가"
    entry = ctx.fetched_page_info[-1]
    assert entry["url"] == URL and entry["source_url_original"] == URL
    assert entry["_source_bound_direct_redirect_verified"] is False
    assert entry["structured_info"]["author"] == "좀비작가"
    assert "source_text" not in entry["structured_info"]["author_byline"]
    assert len(json.dumps(entry, ensure_ascii=False)) < 5_000
    assert result == original

