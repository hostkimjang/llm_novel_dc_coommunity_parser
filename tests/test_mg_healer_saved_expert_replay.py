"""《망겜의 힐러》(11718097) 15:00·21:31 라이브 런 기록을 최종 단계까지 재생한다.

두 라이브 런은 같은 글을 보류했다. 15:00은 노벨피아 13336의 판본 표시 '[연재본]'이 제목에 붙어
보류됐고, 21:31은 Decoder가 작가명 분기로 term을 먼저 통과시키면서 본문 인물-작품 연결 기록이 빠져
보류됐다. 이 테스트는 그때 저장된 전문가 출력과 가져오기 기록만으로 같은 판단 경로를 매번 다시 밟는다.

- Gatekeeper·Discourse·Verifier·Synthesizer·Arbiter 출력은 로그의 결과 JSON을 그대로 넣는다.
- Decoder는 로그에 남은 LLM 원문 응답을 돌려주는 가짜 LLM으로 실제 DecoderExpert.analyze를 실행한다.
- 이미지 분석은 실제 _maybe_enrich_post_images에 로그에서 복원한 VLM 응답을 넣어 만든다.
- 검색 행은 Decoder 직전 근거 카탈로그(증거 ID 순)와 result.json 근거 목록으로 복원해
  실제 add_search_results로 넣는다. 라이브에서 실행한 검색어와 반복 횟수도 ctx에 넣는다.
- 가져온 페이지는 라이브 런 URL 캐시 응답을 쓰고, 오케스트레이터 Phase32와 같은 순서로 항목·검색 행
  본문 보강·page_analyzer(라이브 캐시) 결과를 만든다. 최종 단계 직접 가져오기도 같은 캐시 응답을 돌려준다.
- 스니펫 분석은 로그에 남은 snippet_analyzer 원문 응답으로 실제 `_llm_analyze_snippets`를 다시 돌려
  `llm_snippet_analysis`를 만든다. `snippet_hints`는 실제 `_extract_hints_from_snippets`·`_merge_snippet_hints`를
  라이브와 같은 단계 순서(첫 검색 → 정식 제목 검증 → 별칭 브리지 → Phase32 페이지 → 추가 검색)와 그 시점의
  검색 행(증거 ID 구간)으로 불러 다시 만든다. Decoder에는 라이브처럼 은어 사전과 대화 요약을 넘긴다.
- 새 LLM 응답, 새 검색 결과, 네트워크 연결은 쓰지 않는다. 기록되지 않은 요청은 기록으로 남겨 검사한다.

수정 전 동작으로 되돌린 재생이 라이브의 공개 계약 경계 네 단계, Decoder 출력과 내부 가드 분기 로그,
스니펫 분석 로그, 최종 단계 페이지 가져오기 순서와 URL 평가 로그를 그대로 재현하는지가 재생 충실도의 기준이다.
재현하지 못한 상태와 그 영향은 fixture의 replay_limits에 적었다.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import re
import socket
import sys
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import llm_batch.agentic_pipeline as ap  # noqa: E402
import llm_batch.experts.orchestrator as orchestrator_module  # noqa: E402
from llm_batch.agentic_pipeline import AgenticPipeline  # noqa: E402
from llm_batch.domain.alias_learning import capture_alias_source  # noqa: E402
from llm_batch.domain.models import PostInput  # noqa: E402
from llm_batch.experts.decoder import DecoderExpert  # noqa: E402
from llm_batch.experts.orchestrator import ConversationContext, ExpertType  # noqa: E402
from llm_batch.grounding.munpia_author_byline import (  # noqa: E402
    compact_byline,
    model_facing_author_metadata,
    qualify_munpia_fetch,
)
from llm_batch.ledger.publication_commit import compute_publication_decision_commit  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "mg_healer_11718097_saved_experts_replay.json"
EDITION_CASE = "run_1500_edition_lock"
DECODER_CASE = "run_2131_author_branch"
# Phase32 상수(orchestrator와 같은 값). 이 재생의 페이지 본문은 모두 상한보다 짧다.
MAX_TEXT_PREVIEW = 12000
MAX_ENRICHED_CONTENT = 8000
PINNED_ENV = {
    "PIPELINE_PAGE_ANALYZER_CACHE": "1",
    "PIPELINE_HERETIC_LIVE_FETCH": "1",
    "PIPELINE_HERETIC_URL_FAST_EXACT_OFFICIAL": "1",
    "PIPELINE_HERETIC_URL_EVAL_MAX": "8",
    "PIPELINE_HERETIC_LIVE_FETCH_MAX_PER_POST": "6",
    "LLM_VLM": "1",
    "LLM_OCR": "1",
    "LLM_ENABLE_LATE_TOTAL_SEARCH_BUDGET": "1",
    "LLM_ENABLE_LATE_SEARCH_BUDGET": "1",
}
UNPINNED_ENV = (
    "LLM_LATE_TOTAL_SEARCH_MIN_ITERATION",
    "LLM_MAX_TOTAL_SEARCH_QUERIES_CORE_FAST",
    "LLM_MAX_TOTAL_SEARCH_QUERIES_QUARANTINE",
    "LLM_MAX_SEARCH_QUERIES",
)
HINT_KEYS = ("title_hints", "author_hints", "abbreviation_hints")
EXTRACT_AUTHOR_DEDUPE = "[_extract_hints] [WARN] 작품명과 중복된 작가명 제거"
DECODER_LOG_TAG = "[DEC]"
# fixture의 라이브 로그는 장식 이모지를 쓰던 때의 기록이다. 줄 맨 앞 표식 하나와 줄 끝 도구 표시만 지금 표기로 바꾼다.
# 표에 없는 표식이나 줄 중간의 글자는 바꾸지 않으므로, 본문이 한 글자라도 다르면 비교가 실패한다.
LOG_LEAD_MARKS = {
    "✅ ": "[OK] ", "⚠️ ": "[WARN] ",
    **dict.fromkeys(("ℹ️ ", "📥 ", "📊 ", "📋 ", "📌 ", "🔎 ", "🔒 ", "🛡️ ", "🤖 ", "🧠 ", "🧯 "), ""),
}
LOG_FETCHER_TAG = ("[🤖 crawl4ai]", "[browser crawl4ai]")
FINAL_STAGE_START = "final title correction fast-path("
FINAL_STAGE_EVENT = re.compile(
    r"final title correction fast-path\(|직접 fetch 보강|LLM 페이지 판정|제목 불일치|live fetch skip|"
    r"약칭-제목|제목 드리프트 스킵|heretic_url 교체|fast exact|후보 기각|budget cap|official fetch lock")
# Phase32 뒤 가져온 본문에서 약칭을 더 캐는 정규식(orchestrator와 같은 값).
POST_FETCH_ABBREVIATION_PATTERNS = (
    re.compile(r"줄여서\s+([\uac00-\ud7a3A-Za-z0-9]{2,10})(?:라고|로|이라)"),
    re.compile(r"통칭\s+([\uac00-\ud7a3A-Za-z0-9]{2,10})"),
    re.compile(r"약칭\s*[:\uff1a]?\s*([\uac00-\ud7a3A-Za-z0-9]{2,10})"),
)


class ReplayLLM:
    """기록된 응답만 돌려준다. 기록에 없는 호출은 실패로 끝난다."""

    backend = "http"
    server_type = "vllm"
    max_tokens = 8192

    def __init__(self, case):
        self.case = case
        self.calls = []
        self.page_alive_urls = []
        self.prompt_chars = {}
        self.verdicts = {f["url"]: f["verdict"] for f in case["final_stage_fetches"]}

    def _stream_chat_http(self, *args, **kwargs):
        tag = kwargs.get("tag")
        self.calls.append(tag)
        if tag in ("decoder", "snippet_analyzer"):
            self.prompt_chars.setdefault(tag, []).append(
                sum(len(m.get("content", "")) for m in kwargs.get("messages") or []))
        if tag == "decoder":
            return self.case["decoder_llm_raw"]
        if tag == "snippet_analyzer":
            return self.case["snippet_state"]["analyzer"]["raw_response"]
        if tag == "page_alive_check":
            user = next(m["content"] for m in kwargs["messages"] if m.get("role") == "user")
            url = re.search(r"^URL: (\S+)$", user, re.M).group(1)
            self.page_alive_urls.append(url)
            if url not in self.verdicts:
                raise AssertionError("unrecorded page_alive_check: " + url)
            return json.dumps(self.verdicts[url], ensure_ascii=False)
        raise AssertionError("unrecorded LLM call: " + str(tag))

    def complete_multimodal_json(self, system, user, chunk, *, tag, **kwargs):
        self.calls.append(tag)
        vlm = self.case["vlm"]
        if tag.startswith("vlm_ocr_retry_post_"):
            return deepcopy(vlm["ocr_retry"]["response"])
        if tag.startswith("vlm_post_"):
            return deepcopy(vlm["first_read"]["response"])
        raise AssertionError("unrecorded VLM call: " + str(tag))


class ReplayMCP:
    """최종 단계 검색은 기록이 없으므로 빈 결과로 답하고 요청만 남긴다."""

    def __init__(self):
        self.calls = []

    def search(self, query, *args, **kwargs):
        self.calls.append(("search", query))
        return {"results": [], "total": 0, "degraded": False}

    def fetch(self, url, *args, **kwargs):
        self.calls.append(("fetch", url))
        return None


def _apply_phase32(pipeline, ctx, case, post_dict):
    """오케스트레이터 Phase32가 가져온 페이지를 ctx에 넣는 과정을 같은 순서로 따른다."""
    orch = pipeline.orchestrator
    recorded = case["recorded_fetches"]
    url_to_idx = {row.get("url"): i for i, row in enumerate(ctx.search_results)}
    entries, enrichment = [], {}
    hints = {key: [] for key in HINT_KEYS}
    for url in case["phase32_fetch_urls"]:
        original = deepcopy(recorded[url]["result"])
        result = qualify_munpia_fetch(url, original)
        structured = result.get("structured_info") or {}
        # 재생 대상 페이지는 모두 살아 있는 작품 상세다. 삭제·커뮤니티 글 처리는 재현하지 않는다.
        assert structured.get("content_status", "active") not in ("deleted", "unavailable")
        assert structured.get("page_type") != "community_post"
        # orchestrator _deep_search_enrich 2단계: 가져온 페이지의 구조 정보에서 힌트를 모은다.
        if structured.get("page_title"):
            hints["title_hints"].append(
                {"title": _clean_namu_rev(structured["page_title"]), "source": "url_fetch", "url": url})
        if structured.get("title"):
            hints["title_hints"].append(
                {"title": _clean_namu_rev(structured["title"]), "source": "url_fetch_platform", "url": url})
        if structured.get("author"):
            author_hint = {"name": structured["author"], "source": "url_fetch"}
            if structured.get("author_byline"):
                author_hint.update(url=url, title=structured.get("title"),
                                   author_byline=compact_byline(structured["author_byline"]))
            hints["author_hints"].append(author_hint)
        for abbr in structured.get("abbreviations") or []:
            hints["abbreviation_hints"].append({"full": _clean_namu_rev(structured.get("page_title", "")),
                                                "abbrev": abbr, "source": "url_fetch", "url": url})
        observation = structured.get("author_byline_observation")
        if isinstance(observation, dict):
            observations = list(getattr(ctx, "_munpia_author_byline_observations", ()) or ())
            if observation not in observations:
                observations.append(observation)
            ctx._munpia_author_byline_observations = observations
        text_preview = result.get("text") or ""
        assert len(text_preview) <= MAX_TEXT_PREVIEW
        entry = orch._phase32_fetched_entry(ctx, url, original, text_preview)
        entry["structured_info"] = model_facing_author_metadata(structured)
        entries.append(entry)
        raw_text = result.get("text")
        if isinstance(raw_text, str) and raw_text and not entry["_candidate_preservation_untrusted_fetch"]:
            receipts = getattr(ctx, "_candidate_preservation_raw_detail_receipts", None)
            if receipts is None:
                receipts = {}
                ctx._candidate_preservation_raw_detail_receipts = receipts
            receipts[id(entry)] = orchestrator_module._candidate_preservation_raw_detail_receipt(url, raw_text)
        if url in url_to_idx and text_preview:
            row = ctx.search_results[url_to_idx[url]]
            old = row.get("content", "")
            if len(text_preview) > len(old) + 50:
                enriched = old.rstrip()
                if enriched and not enriched.endswith("."):
                    enriched += " "
                remaining = MAX_ENRICHED_CONTENT - len(enriched) - 10
                enriched += f"[본문] {text_preview[:remaining]}" if remaining > 200 else f"[본문] {text_preview[:500]}"
                row["content"] = enriched
                enrichment[result.get("domain", "")] = [len(old), len(enriched)]
    need = [e for e in entries if e.get("text_preview") and len(e["text_preview"]) >= 100]
    page_keys = {}
    for entry in need:
        si = entry.get("structured_info") or {}
        page_keys[entry["url"]] = orch._page_analyzer_cache_key(
            url=str(entry.get("url", "") or ""), page_type_hint=str(si.get("page_type", "unknown") or ""),
            title=str(si.get("title", "") or "(제목 없음)"), text_preview=str(entry.get("text_preview", "") or ""))
    for rec in case["page_analyzer_cache"].values():
        (orch.page_analyzer_cache_dir / rec["cache_file"]).write_text(
            json.dumps(rec["analysis"], ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    gatekeeper = case["experts"]["gatekeeper"]
    analyses = orch._llm_analyze_fetched_pages(post_dict, gatekeeper.get("key_terms") or [], need, gatekeeper) if need else []
    for entry, analysis in zip(need, analyses or []):
        if not analysis:
            continue
        si = entry.get("structured_info") or {}
        source = str(analysis.get("analysis_source") or "llm").strip().lower()
        if analysis.get("page_type", ""):
            si["page_type"] = analysis["page_type"]
            si["page_type_source"] = source
        status = analysis.get("content_status", "")
        if status in ("deleted", "unavailable"):
            si["content_status"] = status
        elif status == "active" and si.get("content_status") in ("deleted", "unavailable"):
            si["content_status"] = "active"
        novel_title = analysis.get("novel_title", "")
        if novel_title and len(novel_title) >= 2:
            si["llm_identified_title"] = novel_title
        # 구조 정보만 본 fast-path 분석과 삭제 판정 페이지는 힌트를 더하지 않는다(orchestrator와 같다).
        if source != "structured_fast_path" and si.get("content_status") not in ("deleted", "unavailable"):
            if novel_title and len(novel_title) >= 2:
                hints["title_hints"].append({"title": novel_title, "source": "llm_page_analysis", "url": entry["url"]})
            page_author = analysis.get("author", "")
            if page_author and len(page_author) >= 2:
                hints["author_hints"].append({"name": page_author, "source": "llm_page_analysis"})
            for mapping in analysis.get("abbreviation_mappings") or []:
                if isinstance(mapping, dict) and mapping.get("abbrev") and mapping.get("full"):
                    hints["abbreviation_hints"].append({"full": mapping["full"], "abbrev": mapping["abbrev"],
                                                        "source": "llm_page_analysis", "url": entry["url"]})
        entry["structured_info"] = si
    if not isinstance(getattr(ctx, "fetched_page_info", None), list):
        ctx.fetched_page_info = []
    ctx.fetched_page_info.extend(entries)
    # 2.4단계: 가져온 본문에서 약칭을 더 캐고, 인물·연재 정보·플랫폼을 ctx에 남긴다.
    for entry in entries:
        si = entry.get("structured_info") or {}
        if si.get("characters"):
            if not hasattr(ctx, "fetched_characters"):
                ctx.fetched_characters = []
            for name in si["characters"]:
                if name not in ctx.fetched_characters:
                    ctx.fetched_characters.append(name)
        for key in ("serialization_status", "episode_count", "genre"):
            if si.get(key):
                if not hasattr(ctx, "fetched_metadata"):
                    ctx.fetched_metadata = {}
                ctx.fetched_metadata[key] = si[key]
        text_preview = entry.get("text_preview") or ""
        if text_preview and not si.get("abbreviations"):
            for pattern in POST_FETCH_ABBREVIATION_PATTERNS:
                match = pattern.search(text_preview)
                if match and len(match.group(1).strip()) >= 2:
                    hints["abbreviation_hints"].append({
                        "full": si.get("page_title") or si.get("title") or "", "abbrev": match.group(1).strip(),
                        "source": "post_fetch_mining", "url": entry.get("url", "")})
                    break
        if si.get("platforms"):
            if not hasattr(ctx, "fetched_platforms"):
                ctx.fetched_platforms = []
            for platform in si["platforms"]:
                if platform not in ctx.fetched_platforms:
                    ctx.fetched_platforms.append(platform)
    return page_keys, enrichment, hints


def _clean_namu_rev(text):
    return re.sub(r"\s*\(r\d+\s*\)\s*$", "", text).strip() if text else text


def _replay_snippet_state(pipeline, ctx, case, post_dict, keep_snippet_analysis=True):
    """_deep_search_enrich가 Decoder 전에 남긴 스니펫 상태를 라이브와 같은 단계 순서로 다시 만든다.

    단계마다 ctx.search_results를 그 시점에 있던 검색 행(증거 ID 구간)으로 잠시 바꿔 실제 함수를 부른다.
    정식 제목 검증·별칭 브리지 단계는 그때까지의 행 전체에서, 추가 검색 단계는 새 행에서 힌트를 뽑는다.
    정식 제목 검증 단계의 병합이 앞서 모은 스니펫 분석 힌트를 ctx 힌트로 덮는 것도 orchestrator와 같다.
    """
    orch = pipeline.orchestrator
    state = case["snippet_state"]
    gatekeeper = case["experts"]["gatekeeper"]
    key_terms = [t for t in (gatekeeper.get("key_terms") or []) if isinstance(t, str)]
    all_rows = ctx.search_results
    by_id = {row.get("_evidence_id"): row for row in all_rows}
    visible = [by_id[eid] for eid in state["analyzer"]["input_evidence_ids"]]
    page_keys = enrichment = None
    try:
        ctx.search_results = list(visible)
        analysis = orch._llm_analyze_snippets(post_dict, key_terms, list(visible), gatekeeper, ctx=ctx)
        if keep_snippet_analysis:
            ctx.llm_snippet_analysis = analysis
        for stage in state["hint_stages"]:
            if stage["stage"] == "phase32":
                ctx.search_results = list(visible)
                page_keys, enrichment, fetched_hints = _apply_phase32(pipeline, ctx, case, post_dict)
                current = getattr(ctx, "snippet_hints", None) or {}
                merged = {key: list(current.get(key) or []) + fetched_hints[key] for key in HINT_KEYS}
                orch._merge_snippet_hints(ctx, merged, key_terms, post_data=post_dict)
                continue
            added = [by_id[eid] for eid in stage["evidence_ids"]]
            visible.extend(added)
            ctx.search_results = list(visible)
            source_rows = added if stage["stage"] == "deep_search" else list(visible)
            hints = orch._extract_hints_from_snippets(source_rows, key_terms, ctx=ctx)
            orch._merge_snippet_hints(ctx, hints, key_terms, post_data=post_dict)
    finally:
        ctx.search_results = all_rows
    assert [row.get("_evidence_id") for row in visible] == [row.get("_evidence_id") for row in all_rows]
    return analysis, page_keys, enrichment


def _plain_log_marks(line):
    """장식 표식만 지금 로그 표기로 바꾼다. 기록과 재생 로그 양쪽에 똑같이 적용한다."""
    for mark, plain in LOG_LEAD_MARKS.items():
        if line.startswith(mark):
            line = plain + line[len(mark):]
            break
    old, new = LOG_FETCHER_TAG
    return line[:-len(old)] + new if line.endswith(old) else line


def _decoder_log_lines(text):
    """Decoder 로그 줄에서 시각·글자 수처럼 실행마다 달라지는 값만 지워 비교한다."""
    out = []
    for line in text.splitlines():
        k = line.find(DECODER_LOG_TAG)
        if k < 0:
            continue
        message = line[k + len(DECODER_LOG_TAG):].strip()
        message = re.sub(r"sr_json=[\d,]+자", "sr_json=*자", message)
        message = re.sub(r"최종 user_prompt=[\d,]+자", "최종 user_prompt=*자", message)
        message = re.sub(r"Decoder 완료 \([\d.]+s\)", "Decoder 완료 (*s)", message)
        out.append(_plain_log_marks(message))
    return out


def _final_stage_events(text):
    """최종 단계(제목 최종 교정 빠른 경로부터 첫 제목 드리프트 판정까지)의 URL 평가·가져오기 로그를 시각 없이 모은다."""
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if FINAL_STAGE_START in line), None)
    if start is None:
        return []
    out = []
    for line in lines[start:]:
        if FINAL_STAGE_EVENT.search(line):
            out.append(_plain_log_marks(re.sub(r"^\[[^\]]*\]\s*", "", line)))
            if "제목 드리프트 스킵" in line:
                break
    return out


def _boundaries(log_text):
    decoder = json.JSONDecoder()
    out = []
    for line in log_text.splitlines():
        k = line.find("publish contract boundary: ")
        if k < 0:
            continue
        obj = decoder.raw_decode(line[k + len("publish contract boundary: "):])[0]
        decision = obj.get("decision") or {}
        out.append({"stage": obj.get("stage"), "candidate_title": obj.get("candidate_title"),
                    "title_resolution_state": (obj.get("resolution_scope_fields") or {}).get("title_resolution_state"),
                    "decision_status": decision.get("status"), "reason_codes": list(decision.get("reason_codes") or [])})
    return out


def _no_network(*args, **kwargs):
    raise AssertionError("network forbidden in saved expert replay")


def _replay(case, tmp_dir, disable=None, snippet_analysis=True):
    """disable: None | edition_binding | edition_title_support | decoder | decoder_post_pass.

    snippet_analysis=False는 스니펫 분석 결과를 ctx에 두지 않는다(원인 대조용).
    """
    tmp_dir = Path(tmp_dir)
    llm, mcp = ReplayLLM(case), ReplayMCP()
    fetch_calls, fetch_misses, bindings = [], [], []
    env = pytest.MonkeyPatch()
    try:
        return _replay_with_env(case, tmp_dir, disable, env, llm, mcp, fetch_calls, fetch_misses, bindings,
                                snippet_analysis)
    finally:
        env.undo()


def _replay_with_env(case, tmp_dir, disable, env, llm, mcp, fetch_calls, fetch_misses, bindings, snippet_analysis):
    # 실행 중에 다시 읽는 설정(검색 예산 등)도 있으므로 재생이 끝날 때까지 고정한다.
    for key, value in PINNED_ENV.items():
        env.setenv(key, value)
    for key in UNPINNED_ENV:
        env.delenv(key, raising=False)
    env.setenv("PIPELINE_PAGE_ANALYZER_CACHE_DIR", str(tmp_dir / "page_analyzer_cache"))
    post = PostInput(**deepcopy(case["post"]))
    pipeline = AgenticPipeline(llm=llm, mcp=mcp, output_dir=tmp_dir, max_iterations=2, native_recovery=False)
    pipeline.enable_vlm = True
    pipeline.enable_ocr = True
    pipeline.enable_heretic_live_fetch = True
    pipeline.enable_url_fetch_disk_cache = False
    pipeline._use_session_knowledge = False
    assert Path(pipeline.orchestrator.page_analyzer_cache_dir) == tmp_dir / "page_analyzer_cache"
    recorded = case["recorded_fetches"]

    def fetch_with_meta(url):
        fetch_calls.append(url)
        rec = recorded.get(url)
        if rec is None:
            fetch_misses.append(url)
            return None, {"attempted_count": 1, "raw_count": 0, "enumeration_finished": True,
                          "error_status": "REPLAY_NOT_RECORDED", "degraded": False}
        return deepcopy(rec["result"]), deepcopy(rec["meta"])

    def fetch_image(*, source_url, referer, fetch_cache):
        return {"data": b"", "size": case["vlm"]["image_size_bytes"], "mime_type": "image/jpeg",
                "width": None, "height": None}

    original_binding = pipeline._official_detail_display_title_binding

    def binding_spy(ctx_, title, url, **kwargs):
        out = original_binding(ctx_, title, url, **kwargs)
        bindings.append((str(title), str(url), out.get("status"), out.get("reason_code")))
        return out

    patches = [patch.object(socket.socket, "connect", _no_network),
               patch.object(pipeline, "_fetch_with_meta", fetch_with_meta),
               patch.object(pipeline, "_fetch_image_binary", fetch_image),
               patch.object(pipeline, "_official_detail_display_title_binding", binding_spy)]
    if disable == "edition_binding":
        patches.append(patch.object(ap, "unnamed_edition_suffix_markers", lambda *a, **k: ()))
    elif disable == "edition_title_support":
        patches.append(patch.object(AgenticPipeline, "_official_detail_edition_variant_title_support", lambda *a, **k: {}))
    elif disable in ("decoder", "decoder_post_pass"):
        patches.append(patch.object(DecoderExpert, "_record_accepted_term_character_work_links", lambda *a, **k: None))
        if disable == "decoder":
            # 수정 전 정렬은 길이만 보고 같은 길이 후보는 set 순서(해시 시드)에 맡겼다.
            # 라이브 로그가 고른 앵커(title_anchor=...)를 같은 길이 후보 중 맨 앞에 둔다.
            live_anchor = case["decoder_live_title_anchor"][0]
            patches.append(patch.object(DecoderExpert, "_order_title_anchor_candidates", staticmethod(
                lambda candidates, **kw: sorted(set(candidates), key=lambda t: (-len(t), t != live_anchor, t)))))
    elif disable is not None:
        raise ValueError(disable)
    log = io.StringIO()
    with contextlib.ExitStack() as stack:
        for item in patches:
            stack.enter_context(item)
        with contextlib.redirect_stderr(log), contextlib.redirect_stdout(log):
            alias_source = capture_alias_source(post)
            original_inputs = pipeline._capture_final_source_original_inputs(post)
            comment_refs = tuple(post.comments or ())
            nsfw_carrier = pipeline._capture_source_bound_nsfw_carrier(post)
            post_dict = pipeline._post_to_dict(post)
            comments = pipeline._extract_comments(post)
            post_dict = pipeline._maybe_enrich_post_images(post_dict=post_dict, comments=comments)
            ctx = ConversationContext(post_id=post.post_id, post_data=post_dict, comments=comments)
            image_catalog = pipeline._build_image_evidence_catalog(ctx)
            for name in ("gatekeeper", "discourse"):
                ctx.set_expert_output(ExpertType(name), deepcopy(case["experts"][name]))
            discourse = case["experts"]["discourse"]["discourse_analysis"]
            ctx.primary_domain = discourse.get("primary_domain")
            ctx.discourse_intent = discourse.get("intent")
            keep = ("title", "url", "content", "_purpose", "_query")
            ctx.add_search_results([{k: deepcopy(r[k]) for k in keep if r.get(k) is not None}
                                    for r in case["search_rows_at_decoder"]])
            evidence_ids = [row.get("_evidence_id") for row in ctx.search_results]
            for item in case["executed_queries_before_final_stage"]:
                ctx.mark_executed_query(item["query"])
                ctx.searched_queries.add(item["query"])
            snippet_result, page_keys, enrichment = _replay_snippet_state(
                pipeline, ctx, case, post_dict, keep_snippet_analysis=snippet_analysis)
            ctx.iteration = 1
            decoded = DecoderExpert(llm_client=llm).analyze(
                deepcopy(case["experts"]["gatekeeper"]), ctx.non_diagnostic_search_results(),
                deepcopy(pipeline.rules_config.get("slang_dictionary", {})),
                conversation_context=ctx.get_conversation_summary(compact=True), ctx=ctx)
            ctx.set_expert_output(ExpertType.DECODER, decoded)
            ctx.iteration = case["orchestrator_iterations"]
            for name in ("verifier", "synthesizer", "arbiter"):
                ctx.set_expert_output(ExpertType(name), deepcopy(case["experts"][name]))
            ctx._batch_alias_original_source = alias_source
            ctx._final_source_original_inputs = original_inputs
            ctx._final_source_original_comment_refs = comment_refs
            ctx._source_bound_nsfw_original_carrier = nsfw_carrier
            output = pipeline._context_to_output(ctx)
            payload = output.model_dump(mode="json")
            pipeline.verify_final_source_context_serialization(output, payload, stage="saved_expert_replay_11718097")
            commit = compute_publication_decision_commit(
                payload, publication_scope_id=hashlib.sha256(b"saved-expert-replay-11718097").hexdigest(),
                attempt_run_id="saved-expert-replay", input_index=1, post_id=post.post_id)
    text = log.getvalue()
    return {"payload": payload, "identity": payload["identity"], "commit": commit, "ctx": ctx, "log": text,
            "decoded": decoded, "llm_calls": llm.calls, "page_alive_urls": llm.page_alive_urls,
            "mcp_calls": mcp.calls, "fetch_calls": fetch_calls, "fetch_misses": fetch_misses,
            "bindings": bindings, "page_keys": page_keys, "enrichment": enrichment,
            "image_catalog": image_catalog, "evidence_ids": evidence_ids, "boundaries": _boundaries(text),
            "snippet_analysis": snippet_result, "snippet_hints": deepcopy(getattr(ctx, "snippet_hints", None)),
            "prompt_chars": llm.prompt_chars}


@pytest.fixture(scope="module")
def recorded():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def replay(recorded, tmp_path_factory):
    cache = {}

    def run(case_name, disable=None, snippet_analysis=True):
        key = (case_name, disable, snippet_analysis)
        if key not in cache:
            cache[key] = _replay(recorded[case_name], tmp_path_factory.mktemp("replay"), disable,
                                 snippet_analysis=snippet_analysis)
        return cache[key]

    return run


def _assert_recorded_inputs_only(res, case):
    """기록된 응답 밖으로 나가지 않았는지 본다."""
    assert res["fetch_misses"] == []
    allowed_tags = {"decoder", "page_alive_check", "snippet_analyzer"}
    assert all(tag in allowed_tags or str(tag).startswith(("vlm_post_", "vlm_ocr_retry_post_")) for tag in res["llm_calls"])
    assert res["llm_calls"].count("snippet_analyzer") == 1
    assert set(res["page_alive_urls"]) <= {f["url"] for f in case["final_stage_fetches"]}
    assert all(kind == "search" for kind, _ in res["mcp_calls"])
    assert res["evidence_ids"] == [r["_evidence_id"] for r in case["search_rows_at_decoder"]]
    live_keys = {url: rec["cache_file"][:-5] for url, rec in case["page_analyzer_cache"].items()}
    assert {url: key for url, key in res["page_keys"].items() if url in live_keys} == live_keys
    assert res["enrichment"] == {k: [v["before"], v["after"]] for k, v in case["phase32_content_enrichment_log"].items()}
    assert res["image_catalog"] == case["live_outcome"]["image_evidence_catalog"]
    _assert_snippet_state_matches_live(res, case)


def _assert_snippet_state_matches_live(res, case):
    """스니펫 분석과 힌트 재구성이 라이브 로그와 같은 흔적을 남겼는지 본다."""
    state = case["snippet_state"]
    logged = state["analyzer"]["logged"]
    log = res["log"]
    assert "snippet_analyzer 입력 정제: " + logged["input_refine"] in log
    assert f"증거 정합성 분석: {logged['evidence_analysis_lines']}줄 생성" in log
    assert f"identified_author 근거 부족 제거: '{logged['author_removed']}'" in log
    assert "LLM snippet 분석 완료: " + logged["summary"] in log
    assert log.count(EXTRACT_AUTHOR_DEDUPE) == state["extract_hints_author_dedupe_lines"]
    assert res["prompt_chars"].get("snippet_analyzer") == [logged["prompt_chars"]]


@pytest.mark.parametrize("case_name", [EDITION_CASE, DECODER_CASE])
def test_log_mark_conversion_keeps_recorded_text(recorded, case_name):
    """표식 변환이 기록에 나온 장식 표식을 빠짐없이 다루고 본문 글자는 그대로 두는지 본다."""
    case = recorded[case_name]
    emoji = r"[\u2139\u2600-\u27bf\ufe0f\U0001f300-\U0001faff]+ "
    for line in case["snippet_state"]["decoder_log_lines"] + case["final_stage_log_events"]:
        plain = _plain_log_marks(line)
        assert not re.search(emoji.rstrip(" "), plain), plain
        assert _plain_log_marks(plain) == plain
        assert re.sub(r"^\[(?:OK|WARN)\] |(?<=\[)browser (?=crawl4ai\]$)", "", plain) == re.sub(emoji, "", line)


@pytest.mark.parametrize("case_name,disable", [(EDITION_CASE, "edition_binding"), (DECODER_CASE, "decoder")])
def test_replay_without_fix_reproduces_live_hold(replay, recorded, case_name, disable):
    case = recorded[case_name]
    res = replay(case_name, disable)
    live = case["live_outcome"]
    _assert_recorded_inputs_only(res, case)
    assert res["decoded"] == case["decoder_logged_output"]
    assert res["boundaries"] == [{k: v for k, v in b.items() if k != "log_line"} for b in live["contract_boundaries"]]
    identity = res["identity"]
    assert identity["publication_status"] == live["publication_status"] == "candidate_held"
    assert identity["title_resolution_state"] == live["title_resolution_state"]
    assert identity["promotion_decision"]["reason_codes"] == live["reason_codes"]
    assert res["commit"].publish_allowed is False
    assert res["fetch_calls"] == [f["url"] for f in case["final_stage_fetches"]]
    assert _decoder_log_lines(res["log"]) == [_plain_log_marks(x) for x in case["snippet_state"]["decoder_log_lines"]]
    assert _final_stage_events(res["log"]) == [_plain_log_marks(x) for x in case["final_stage_log_events"]]


def test_author_branch_replay_without_snippet_analysis_locks_ridi_first(replay, recorded):
    """21:31 최종 단계에서 라이브가 후보 6건을 가져온 것은 스니펫 분석 결과 때문이다.

    그 결과가 있으면 약칭 가드의 의미 판정이 공식 상세 6건을 먼저 확인하고, 없으면 리디 425353717 고정이
    먼저 일어나 나머지를 건너뛴다. 판정 자체는 같다.
    """
    case = recorded[DECODER_CASE]
    res = replay(DECODER_CASE, "decoder", snippet_analysis=False)
    live_order = [f["url"] for f in case["final_stage_fetches"]]
    assert res["fetch_calls"] == live_order[:2]
    assert "live fetch skip(official_lock): locked='https://ridibooks.com/books/425353717'" in res["log"]
    assert res["decoded"] == case["decoder_logged_output"]
    assert res["identity"]["publication_status"] == "candidate_held"


def test_edition_lock_replay_takes_edition_binding_and_publishes(replay, recorded):
    case = recorded[EDITION_CASE]
    res = replay(EDITION_CASE)
    _assert_recorded_inputs_only(res, case)
    assert ("망겜의 힐러", "https://book.novelpia.com/novel/13336", "unavailable",
            "official_detail_display_edition_variant_unverified") in res["bindings"]
    identity = res["identity"]
    assert "weak_public_title_bridge_official_detail_edition_variant_exempt" in identity["consistency_flags"]
    assert identity["publication_status"] == "published"
    assert identity["novel_identity"]["official_title"] == "망겜의 힐러"
    assert identity["promotion_decision"]["status"] == "publish"
    assert "[연재본]" not in json.dumps(identity["novel_identity"], ensure_ascii=False)
    assert res["commit"].publish_allowed is True
    assert res["decoded"] == case["decoder_logged_output"]
    assert res["fetch_calls"] == [f["url"] for f in case["final_stage_fetches"]]


def test_edition_lock_without_title_support_still_holds(replay, recorded):
    res = replay(EDITION_CASE, "edition_title_support")
    identity = res["identity"]
    assert ("망겜의 힐러", "https://book.novelpia.com/novel/13336", "unavailable",
            "official_detail_display_edition_variant_unverified") in res["bindings"]
    assert "weak_source_exact_title_without_official_support_public_title_bridge" in identity["consistency_flags"]
    assert identity["publication_status"] == "candidate_held"
    assert identity["title_resolution_state"] == "author_new_work_context"
    assert res["commit"].publish_allowed is False


def test_author_branch_replay_records_character_link_and_publishes(replay, recorded):
    case = recorded[DECODER_CASE]
    res = replay(DECODER_CASE)
    _assert_recorded_inputs_only(res, case)
    assert "본문 작가명이 해당 작품의 작가로 Decoder 검증됨" in res["log"]
    assert "통과 분기 보강" in res["log"]
    links = getattr(res["ctx"], "verified_character_work_links", None) or []
    assert {"abbreviation": "망겜힐", "title": "망겜의 힐러", "source": "decoder", "verified_character": "오행복",
            "verification": "accepted_term_work_row_character"} in links
    assert "캐릭터 드리프트 가드" not in res["log"]
    kept = {t["original"]: (t.get("best_match") or {}).get("title") for t in res["decoded"]["decoded_terms"]}
    assert kept["오행복"] == kept["박태양"] == "망겜의 힐러"
    identity = res["identity"]
    assert identity["publication_status"] == "published"
    assert identity["novel_identity"]["official_title"] == "망겜의 힐러"
    assert identity["promotion_decision"]["status"] == "publish"
    assert res["commit"].publish_allowed is True


def test_author_branch_without_post_pass_still_holds(replay, recorded):
    case = recorded[DECODER_CASE]
    res = replay(DECODER_CASE, "decoder_post_pass")
    assert "통과 분기 보강" not in res["log"]
    assert not any(isinstance(link, dict) and link.get("verification") == "accepted_term_work_row_character"
                   for link in (getattr(res["ctx"], "verified_character_work_links", None) or []))
    identity = res["identity"]
    assert identity["publication_status"] == "candidate_held"
    assert identity["promotion_decision"]["reason_codes"] == case["live_outcome"]["reason_codes"]
    assert res["commit"].publish_allowed is False

