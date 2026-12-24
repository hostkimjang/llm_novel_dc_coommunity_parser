"""Decoder 프롬프트에 가져온 페이지의 저자 근거 원문(HTML)이 통째로 들어가지 않는지 확인한다.

문피아 상세의 author_byline은 다시 확인용으로 페이지 HTML 전체(source_text)를 담는다. 2026-11-18 80건 실행에서
상세 두 개가 그대로 Decoder 프롬프트에 들어가 55만 자가 됐고, 모델 한도(256k 토큰)를 넘어 HTTP 400으로 실패했다.
실제 analyze 경로를 쓰고, 첫 LLM 전송 직전에 프롬프트만 잡아 멈춘다.
"""
from __future__ import annotations

import hashlib
import sys
from copy import deepcopy
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from llm_batch.experts.decoder import DecoderExpert  # noqa: E402
from llm_batch.experts.orchestrator import ConversationContext  # noqa: E402

_HTML_MARKER = "MUNPIA_PAGE_HTML_BODY"


class _CapturedRequest(BaseException):
    """첫 전송에서 멈춰 모델 응답을 만들지 않는다."""


class _CaptureOnlyTransport:
    def __init__(self):
        self.calls = []

    def _stream_chat_http(self, **kwargs):
        self.calls.append(deepcopy(kwargs))
        raise _CapturedRequest()


def _munpia_page(novel_id: int, title: str) -> dict:
    url = f"https://www.munpia.com/novel/detail/{novel_id}"
    html = "<!DOCTYPE html><html><body>" + (_HTML_MARKER + " ") * 12000 + "</body></html>"
    return {
        "url": url,
        "structured_info": {
            "page_type": "novel_page",
            "title": title,
            "genre": "현대판타지",
            "content_status": "active",
            "author_byline": {
                "schema_version": "munpia_author_byline_v1",
                "url": url,
                "title": title,
                "source_kind": "html",
                "source_text": html,
                "source_sha256": hashlib.sha256(html.encode("utf-8")).hexdigest(),
                "status": "NO_EXPLICIT_BYLINE",
                "name": None,
                "publication_authority": False,
            },
        },
        "text_preview": f"{title} 작품 소개",
    }


def _decoder_prompt(fetched_page_info: list[dict] | None) -> str:
    ctx = ConversationContext(
        post_id=8933008,
        post_data={"post_id": 8933008, "title": "이거 뭐냐", "content_blocks": [{"type": "text", "text": "좀비수선전"}]},
        comments=[],
    )
    if fetched_page_info is not None:
        ctx.fetched_page_info = fetched_page_info
    transport = _CaptureOnlyTransport()
    with pytest.raises(_CapturedRequest):
        DecoderExpert(llm_client=transport).analyze(
            gatekeeper_result={"_post_id": 8933008, "key_terms": ["좀비수선전"], "context_clues": {}},
            search_results=[],
            slang_dictionary={},
            ctx=ctx,
        )
    assert len(transport.calls) == 1
    return "\n".join(str(message.get("content") or "") for message in transport.calls[0]["messages"])


def test_author_byline_html_stays_out_of_decoder_prompt():
    pages = [_munpia_page(484481, "진좀비무쌍 무한좀비수선전"), _munpia_page(487630, "무한좀비수선전")]
    original = deepcopy(pages)

    with_pages = _decoder_prompt(pages)
    without_pages = _decoder_prompt(None)

    assert len(pages[0]["structured_info"]["author_byline"]["source_text"]) > 200_000
    assert _HTML_MARKER not in with_pages and "<!DOCTYPE" not in with_pages
    # 모델은 원문 대신 요약(지문·상태)과 작품 정보를 본다.
    for page in pages:
        assert page["structured_info"]["author_byline"]["source_sha256"] in with_pages
    assert "NO_EXPLICIT_BYLINE" in with_pages and "진좀비무쌍 무한좀비수선전" in with_pages
    # 페이지 두 개를 넣어도 프롬프트는 몇천 자만 늘어난다(고치기 전에는 48만 자 넘게 늘었다).
    assert len(with_pages) - len(without_pages) < 5_000
    # 다시 확인에 쓰는 원문은 ctx에 그대로 남는다.
    assert pages == original


def test_long_structured_value_is_clipped():
    description = "가" * 5000
    page = {
        "url": "https://novelpia.com/novel/233173",
        "structured_info": {"page_type": "novel_page", "title": "죽었다 깨어도 수선", "genre": "판타지", "description": description},
        "text_preview": "",
    }

    prompt = _decoder_prompt([page])

    assert "description: " + "가" * 1500 + "…(이하 3,500자 생략)" in prompt
    assert "가" * 1501 not in prompt
    # 짧은 값은 그대로 들어간다.
    assert "  genre: 판타지\n" in prompt and "  title: 죽었다 깨어도 수선\n" in prompt

