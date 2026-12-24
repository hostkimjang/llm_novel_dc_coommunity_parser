"""Expert 대시보드 서버(FastAPI + SSE).

``expert_main``의 데몬 스레드나 ``tools/dashboard_server.py``의 독립 프로세스로 실행한다.
expert_main은 같은 포트의 /api/health에서 독립 서버를 확인하면 이벤트를 그 서버로 보낸다.
현재 상태는 event_bus.monitor에서 읽고, 저장 결과와 이력은 run_index로 범위를 제한해 찾는다.
서버는 결과와 원장 파일을 읽어 화면에 표시만 한다.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import Body, FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .event_bus import monitor
from .run_index import RunIndex, bound_manifest, bound_manifest_rows, direct_path, inside, official_result, row_meta
from .recovery_view import bind_recovery_view_row, read_recovery_view
from .recovery_provider_view import bind_recovery_provider_view_row, read_recovery_provider_view
from .recovery_native_view import bind_recovery_native_view_row, read_recovery_native_view
from .slang_view import (  # 기존 private helper 이름도 서버 모듈에서 그대로 찾을 수 있게 둔다.
    _build_pending_kind_counts,
    _extract_conflict_terms,
    _extract_example_preview,
    _extract_family_alias_terms,
    _extract_pending_terms,
    _extract_slang_terms,
    _extract_term_list,
    build_slang_db_payload,
)

_run_index = RunIndex()

# ─── FastAPI 앱 ────────────────────────────────────────────

app = FastAPI(title="Expert Pipeline Monitor", docs_url=None, redoc_url=None)

# 프로젝트 루트 (expert_main.py 위치)
_REPO_ROOT = Path(__file__).resolve().parents[3]
_OUT_DIR = _REPO_ROOT / "out"
_LOG_DIR = _REPO_ROOT / "logs"
_STATIC_DIR = Path(__file__).resolve().parent / "static"
_SLANG_DB_PATH = _REPO_ROOT / "slang_db" / "slang_db.json"


def configure_disk_roots(*, output_root: Path | None, log_root: Path | None) -> None:
    """독립 서버를 시작할 때 운영자가 지정한 기준 디렉터리를 설정한다."""
    global _OUT_DIR, _LOG_DIR
    resolved_output = output_root.expanduser().resolve(strict=True) if output_root else _OUT_DIR
    resolved_logs = log_root.expanduser().resolve(strict=True) if log_root else _LOG_DIR
    if (output_root and not resolved_output.is_dir()) or (log_root and not resolved_logs.is_dir()):
        raise ValueError("Dashboard output and log roots must be directories")
    _OUT_DIR, _LOG_DIR = resolved_output, resolved_logs


# 프런트엔드 자산만 제공한다. 결과·로그 등 저장소의 다른 파일은 포함하지 않는다.
app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="dashboard-static")

# 감지 핸드셰이크 마커 — expert_main이 같은 포트의 무관한 앱을 오인하지 않게 한다.
_HEALTH_SERVICE_MARKER = "expert-pipeline-monitor"


def _is_standalone_mode() -> bool:
    """tools/dashboard_server.py로 실행한 독립 서버인지 확인한다."""
    return os.environ.get("DASHBOARD_STANDALONE", "0").strip() == "1"


# 독립 서버는 이벤트 수신 응답에 재개 요청을 담아 expert_main에 전달한다.
_pending_resume_lock = threading.Lock()
_pending_resume_requested = False

# ─── REST API ──────────────────────────────────────────────


@app.get("/", response_class=HTMLResponse)
async def index():
    """대시보드 메인 페이지"""
    html_file = _STATIC_DIR / "index.html"
    if html_file.exists():
        return HTMLResponse(html_file.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>Dashboard index.html not found</h1>", status_code=404)


@app.get("/api/health")
async def api_health():
    """expert_main이 서버 유형을 확인할 수 있도록 식별 정보를 반환한다.

    내장 대시보드도 이 경로로 응답한다. standalone=False이면 expert_main은
    이벤트를 외부로 보내지 않는다.
    """
    return JSONResponse({
        "ok": True,
        "service": _HEALTH_SERVICE_MARKER,
        "standalone": _is_standalone_mode(),
        "pid": os.getpid(),
    })


def _ingest_token_ok(request: Request) -> bool:
    expected = os.environ.get("DASHBOARD_INGEST_TOKEN", "").strip()
    if not expected:
        return True
    return request.headers.get("X-Ingest-Token", "") == expected


def _verified_failed_runner_binding(data):
    """기존 결과 전용 화면에서는 로컬 확인 기록, 실행 계획과 매니페스트를 직접 읽어야 한다."""
    try:
        from tools.attach_manifest_dashboard import _failure_item
        ref, manifest_ref = data["receipt_ref"], data["manifest_ref"]
        rebuilt = _failure_item(Path(manifest_ref["path"]), Path(ref["path"]),
                                expected_run_id=data["run_id"], started_at=(data["started_at_epoch"]
                                    if data.get("start_time_source") == "RUNNER_EPOCH" else None))
        return rebuilt["data"] == data
    except Exception:
        return False


@app.post("/api/ingest")
def api_ingest(request: Request, payload: Dict[str, Any] = Body(...)):
    """expert_main에서 묶어 보낸 이벤트, 로그와 스냅샷을 반영한다.

    동기 함수로 선언해 FastAPI 스레드 풀에서 실행한다. expert_main 워커가
    emit을 호출할 때와 마찬가지로 이벤트 루프 밖에서 call_soon_threadsafe를 사용한다.
    """
    # 독립 서버가 종료된 뒤 다른 실행의 내장 대시보드가 같은 포트를 쓸 수 있다.
    # 실행 간 이벤트가 섞이지 않도록 내장 대시보드는 외부 이벤트를 받지 않는다.
    if not _is_standalone_mode():
        return JSONResponse(
            {"ok": False, "error": "ingest is only accepted in standalone mode"},
            status_code=403,
        )
    if not _ingest_token_ok(request):
        return JSONResponse({"ok": False, "error": "invalid ingest token"}, status_code=403)

    items = payload.get("items") or []
    accepted = 0
    for item in items:
        try:
            kind = item.get("kind")
            if kind == "event":
                event_type = str(item.get("type") or "")
                event_data = item.get("data") or {}
                if event_type == "batch_failed":
                    verified = _verified_failed_runner_binding(event_data)
                    core_notice = (event_data.get("failure_origin") == "CORE_EXCEPTION"
                                   and event_data.get("reason_code") == "CORE_EXCEPTION"
                                   and event_data.get("process_exited") is False
                                   and event_data.get("exit_code") is None)
                    if not core_notice and not verified:
                        continue
                    applied = monitor.ingest_failure(event_data, legacy_receipt_bound=verified)
                else:
                    applied = monitor.ingest_event(event_type, event_data, ts=item.get("ts"))
                if applied is not False:
                    accepted += 1
            elif kind == "log":
                raw_worker_id = item.get("worker_id")
                monitor.ingest_log(
                    str(item.get("line") or ""),
                    worker_id=-1 if raw_worker_id is None else int(raw_worker_id),
                )
                accepted += 1
            elif kind == "status_snapshot":
                if monitor.load_status_snapshot(item.get("data") or {}) is not False:
                    accepted += 1
        except Exception:
            continue

    global _pending_resume_requested
    with _pending_resume_lock:
        resume_requested = _pending_resume_requested
        _pending_resume_requested = False

    return JSONResponse({
        "ok": True,
        "received": len(items),
        "accepted": accepted,
        "resume_requested": resume_requested,
    })


@app.get("/api/status")
async def api_status():
    """현재 배치 실행 상태"""
    return JSONResponse(monitor.get_status())


@app.post("/api/llm/resume")
async def api_llm_resume(
    source: str = Query("web_dashboard", pattern="^[a-z_]{1,32}$"),
):
    """대시보드에서 일시 중지한 LLM 처리를 재개한다."""
    # 독립 서버에서는 expert_main이 일시 중지 상태를 관리한다.
    # 다음 이벤트 수신 응답에 재개 요청을 담도록 표시한다.
    if _is_standalone_mode():
        if not monitor.llm_suspended:
            return JSONResponse(
                {"ok": False, "error": "llm suspend 상태가 아닙니다.", "source": source},
                status_code=409,
            )
        global _pending_resume_requested
        with _pending_resume_lock:
            _pending_resume_requested = True
        return JSONResponse({"ok": True, "source": source, "forwarded": True})

    try:
        from llm_batch.llm.client import request_llm_server_resume

        ok = request_llm_server_resume(source=source)
    except Exception as exc:
        return JSONResponse(
            {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
            status_code=500,
        )

    if not ok:
        return JSONResponse(
            {"ok": False, "error": "llm suspend 상태가 아닙니다.", "source": source},
            status_code=409,
        )

    return JSONResponse({"ok": True, "source": source})


@app.get("/api/results")
async def api_results(
    offset: int = Query(0, ge=0),
    limit: int = Query(200, ge=1, le=1000),
    order: str = Query("desc", pattern="^(asc|desc)$"),
    q: str = Query("", max_length=200),
    relevance: str = Query("all", pattern="^(all|relevant|noise)$"),
):
    """현재 실행의 게시글별 결과 요약 (페이지 단위 + 검색/필터)"""
    return JSONResponse(
        _build_live_results_payload(offset=offset, limit=limit, order=order, q=q, relevance=relevance)
    )


@app.get("/api/results/{post_id}")
async def api_result_detail(post_id: int):
    """현재 실행 결과에서 특정 post_id의 상세 정보를 반환"""
    summary = monitor.get_result_summary(post_id)

    for path in _candidate_result_paths():
        if not path.exists():
            continue
        try:
            item = await asyncio.to_thread(_find_post_in_result_file, path, post_id)
        except (OSError, ValueError, RecursionError):
            return JSONResponse({"error": "result unavailable or invalid"}, status_code=422)
        if item is not None:
            output, _ = _current_output_binding()
            return JSONResponse(await asyncio.to_thread(_to_live_detail, item, summary=summary, output_path=output or path))

    if summary:
        return JSONResponse(summary)
    return JSONResponse({"error": "not found"}, status_code=404)


@app.get("/api/logs")
async def api_logs(
    n: int = Query(200, ge=1, le=2000),
    worker: int = Query(-1, ge=-1, le=64),
):
    """최근 로그 n줄 (worker=-1: 전체, 0+: 워커별)"""
    return JSONResponse(monitor.get_logs(n, worker_id=worker))


@app.get("/api/slang-db")
async def api_slang_db(
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=1000),
):
    """slang_db titles 버킷을 페이지 단위로 반환"""
    return JSONResponse(_build_slang_db_payload(offset=offset, limit=limit))


# ─── 과거 실행 이력 ──────────────────────────────────────


_TS_RE = re.compile(r"(\d{8}_\d{6})")
_FINAL_RESULT_RE = re.compile(r"^expert_result_(\d{8}_\d{6}_\d+)\.json$")
_FULL_RUN_ID_RE = re.compile(r"^\d{8}_\d{6}_\d+$")


def _parse_run_ts(filename: str) -> Optional[str]:
    """파일명에서 타임스탬프 추출 → 사람이 읽기 쉬운 형태"""
    m = _TS_RE.search(filename)
    if not m:
        return None
    raw = m.group(1)
    try:
        dt = datetime.strptime(raw, "%Y%m%d_%H%M%S")
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return raw


def _load_result_file(filepath: Path, *, record=None) -> List[Dict[str, Any]]:
    if not official_result(filepath):
        return _run_index.load_result(filepath, _OUT_DIR)
    rows = _run_index.load_result(filepath, _OUT_DIR, record=record)
    return [_official_item(row) for row in rows]


def _same_json(left, right):
    """파이썬에서 값이 같아도 bool, int, float를 구분해 디코딩한 JSON을 비교한다."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same_json(value, right[key]) for key, value in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(_same_json(a, b) for a, b in zip(left, right))
    return left == right


def _official_item(raw):
    """검증한 결과만 복사해 화면용으로 변환한다. 잘못된 중첩 구조는 임의로 고치지 않는다."""
    if "result" in raw and not isinstance(raw["result"], dict):
        raise ValueError("invalid result wrapper")
    item = _unwrap_result_item(raw)
    analysis = item.get("analysis_result", item)
    if not isinstance(analysis, dict) or not all(isinstance(analysis.get(k), dict) for k in ("identity", "analysis")):
        raise ValueError("invalid official row")
    novel = analysis["identity"].get("novel_identity")
    if novel is not None and not isinstance(novel, dict):
        raise ValueError("invalid novel identity")
    if "result" in item:
        raise ValueError("nested result wrapper")
    if "analysis_result" in item:
        if ("identity" in item or "analysis" in item) and (
                set(analysis) != {"identity", "analysis"}
                or not all(_same_json(item.get(key), analysis[key]) for key in ("identity", "analysis"))):
            raise ValueError("conflicting official row projections")
        return dict(item)
    return {**item, "analysis_result": {"identity": item["identity"], "analysis": item["analysis"]}}


def _unwrap_result_item(item: Dict[str, Any]) -> Dict[str, Any]:
    """중간 스냅샷이면 실제 결과가 담긴 result를 꺼낸다."""
    if not isinstance(item, dict):
        return {}
    nested = item.get("result")
    if isinstance(nested, dict):
        return nested
    return item


def _find_post_in_result_file(filepath: Path, post_id: int, record=None) -> Optional[Dict[str, Any]]:
    try:
        data = (_load_result_file(filepath, record=record) if official_result(filepath)
                else _load_result_file(filepath))
    except (OSError, ValueError, RecursionError):
        if official_result(filepath):
            raise
        return None

    for raw_item in data:
        item = _unwrap_result_item(raw_item)
        if item.get("post_id") == post_id:
            return item
    return None


def _is_final_result_file(path_or_name: Any) -> bool:
    name = Path(str(path_or_name or "")).name
    return bool(_FINAL_RESULT_RE.fullmatch(name))


def _current_output_binding() -> tuple[Optional[Path], bool]:
    """저장소 안의 현재 결과 경로와 조회 범위 지정 여부를 반환한다.

    현재 결과 경로가 지정됐다면 최종 JSON이 없어도 해당 경로만 사용한다.
    경로를 신뢰할 수 없을 때는 (None, True)를 반환해 다른 실행의 결과를 읽지 않게 한다.
    """

    status = monitor.get_status()
    output_name = str(status.get("output_file") or "").strip()
    if not output_name:
        return None, False

    output_path = Path(output_name)
    if not output_path.is_absolute():
        output_path = _OUT_DIR / output_path
    output_path = direct_path(output_path, _OUT_DIR)
    if output_path is None or output_path.suffix.lower() != ".json":
        return None, True
    return output_path, True


def _run_id_from_current_output(output_path: Path) -> Optional[str]:
    """과거 실행의 시각을 가져오지 않고 현재 실행의 정확한 ID를 찾는다."""
    match = _FINAL_RESULT_RE.fullmatch(output_path.name)
    binding = bound_manifest(output_path, _OUT_DIR)
    if binding["binding_status"] == "MISMATCH":
        return None
    run_id = binding["summary"].get("run_id") or (match.group(1) if match else "")
    if not isinstance(run_id, str) or not _FULL_RUN_ID_RE.fullmatch(run_id):
        return None
    if output_path.exists():
        try:
            rows = _load_result_file(output_path)
            for item in rows:
                item = _unwrap_result_item(item)
                if row_meta(item).get("run_id") not in (None, "", run_id):
                    return None
            if binding["summary"] and bound_manifest_rows(output_path, _OUT_DIR, rows)["binding_status"] == "MISMATCH":
                return None
        except (OSError, ValueError, UnicodeError):
            return None
    return run_id


def _recent_final_result_paths() -> List[Path]:
    if not _OUT_DIR.exists():
        return []
    return [
        path
        for path in sorted(_OUT_DIR.glob("expert_result_*.json"), reverse=True)
        if _is_final_result_file(path)
    ]


def _candidate_result_paths() -> List[Path]:
    candidate_paths: List[Path] = []
    output_path, current_scope_declared = _current_output_binding()
    if current_scope_declared:
        if output_path is None:
            return []
        candidate_paths.append(output_path)
        if official_result(output_path):
            return candidate_paths

        # 실행 중에는 최종 JSON을 쓰고 있을 수 있어 같은 디렉터리의 현재 실행 스냅샷만
        # 대체 자료로 사용한다. post_id가 같아도 과거 실행 결과로 넘어가지 않는다.
        pending_snapshot = output_path.with_name(f"{output_path.stem}_pending_snapshot.json")
        if pending_snapshot not in candidate_paths:
            candidate_paths.append(pending_snapshot)
        return candidate_paths

    for path in _recent_final_result_paths():
        if path not in candidate_paths:
            candidate_paths.append(path)
        if len(candidate_paths) >= 4:
            break
    return candidate_paths


def _load_slang_db_file() -> Dict[str, Any]:
    if not _SLANG_DB_PATH.exists():
        return {"updated_at": None, "titles": {}, "family_aliases": {}}

    try:
        payload = json.loads(_SLANG_DB_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"updated_at": None, "titles": {}, "family_aliases": {}}

    if not isinstance(payload, dict):
        return {"updated_at": None, "titles": {}, "family_aliases": {}}

    titles = payload.get("titles")
    if not isinstance(titles, dict):
        titles = {}
    family_aliases = payload.get("family_aliases")
    if not isinstance(family_aliases, dict):
        family_aliases = {}

    return {
        "updated_at": payload.get("updated_at"),
        "titles": titles,
        "family_aliases": family_aliases,
    }


def _build_slang_db_payload(offset: int = 0, limit: int = 100) -> Dict[str, Any]:
    """Slang DB 파일을 읽어 화면 payload로 조립한다. 변환은 ``slang_view``가 맡는다."""
    return build_slang_db_payload(_load_slang_db_file(), offset=offset, limit=limit)


def _has_text(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, set, dict)):
        return bool(value)
    return True


def _summary_needs_identity_enrichment(item: Dict[str, Any]) -> bool:
    missing_structure = not any(item.get(key) for key in ("topicality", "subtype", "work_resolution"))
    missing_scope = not all(key in item for key in (
        "identity_state",
        "is_novel_related",
        "is_resolved_work_discussion",
        "title_resolution_state",
        "title_resolution_allowed",
        "primary_subject_type",
        "primary_subject_text",
    ))
    missing_reason = not (
        _has_text(item.get("reason"))
        or _has_text(item.get("reason_lines"))
        or _has_text(item.get("analysis_notes"))
    )
    return missing_structure or missing_scope or missing_reason


def _build_live_results_payload(
    offset: int = 0,
    limit: int = 200,
    order: str = "desc",
    q: str = "",
    relevance: str = "all",
) -> Dict[str, Any]:
    payload = monitor.get_results(offset=offset, limit=limit, order=order, q=q, relevance=relevance)
    items = payload.get("items") or []

    if not items or not any(_summary_needs_identity_enrichment(item) for item in items):
        return payload

    for path in _candidate_result_paths():
        if not path.exists():
            continue
        try:
            raw_items = _load_result_file(path)
        except Exception:
            continue
        by_post_id = {}
        for raw_item in raw_items:
            item = _unwrap_result_item(raw_item)
            post_id = item.get("post_id")
            if post_id is not None:
                by_post_id[post_id] = raw_item
        enriched_items = []
        changed = False
        for summary in items:
            raw_item = by_post_id.get(summary.get("post_id"))
            if raw_item is not None and _summary_needs_identity_enrichment(summary):
                enriched_items.append(_enrich_summary_from_result(summary, raw_item))
                changed = True
            else:
                enriched_items.append(summary)
        if changed:
            payload["items"] = enriched_items
            break

    return payload


def _enrich_summary_from_result(summary: Dict[str, Any], item: Dict[str, Any]) -> Dict[str, Any]:
    item = _unwrap_result_item(item)
    identity = (item.get("analysis_result") or {}).get("identity") or {}
    novel = identity.get("novel_identity") or {}
    enriched = dict(summary)
    enriched.update({
        "is_relevant": identity.get("is_relevant", summary.get("is_relevant")),
        "identity_state": identity.get("identity_state", summary.get("identity_state")),
        "is_novel_related": identity.get("is_novel_related", summary.get("is_novel_related")),
        "is_resolved_work_discussion": identity.get("is_resolved_work_discussion", summary.get("is_resolved_work_discussion")),
        "title_resolution_state": identity.get("title_resolution_state", summary.get("title_resolution_state")),
        "title_resolution_allowed": identity.get("title_resolution_allowed", summary.get("title_resolution_allowed")),
        "primary_subject_type": identity.get("primary_subject_type", summary.get("primary_subject_type")),
        "primary_subject_text": identity.get("primary_subject_text", summary.get("primary_subject_text")),
        "official_title": novel.get("official_title", summary.get("official_title")),
        "confidence": novel.get("confidence", summary.get("confidence")),
        "discussion_type": identity.get("discussion_type", summary.get("discussion_type")),
        "topicality": identity.get("topicality"),
        "relevance_scope": identity.get("relevance_scope"),
        "subtype": identity.get("subtype"),
        "work_resolution": identity.get("work_resolution"),
        "anchor_type": identity.get("anchor_type"),
        "anchor_strength": identity.get("anchor_strength"),
        "context_sources": identity.get("context_sources"),
        "consistency_flags": identity.get("consistency_flags"),
        "primary_work": identity.get("primary_work"),
        "title_candidates": identity.get("title_candidates"),
        "mentioned_works": identity.get("mentioned_works"),
        "comparison_target": identity.get("comparison_target"),
        "recommendation_candidates": identity.get("recommendation_candidates"),
        "novel_identity": novel,
        "reason": identity.get("reason") or summary.get("reason"),
        "reason_lines": identity.get("reason_lines") or summary.get("reason_lines"),
        "analysis_notes": ((item.get("analysis_result") or {}).get("analysis") or {}).get("notes") or summary.get("analysis_notes"),
    })
    return enriched


def _to_history_summary(item: Dict[str, Any]) -> Dict[str, Any]:
    item = _unwrap_result_item(item)
    identity = (item.get("analysis_result") or {}).get("identity") or {}
    novel = identity.get("novel_identity") or {}
    return {
        "post_id": item.get("post_id"),
        "title": item.get("title", ""),
        "is_relevant": identity.get("is_relevant"),
        "official_title": novel.get("official_title"),
        "confidence": novel.get("confidence"),
        "discussion_type": identity.get("discussion_type"),
        "topicality": identity.get("topicality"),
        "relevance_scope": identity.get("relevance_scope"),
        "subtype": identity.get("subtype"),
        "work_resolution": identity.get("work_resolution"),
        "primary_work": identity.get("primary_work"),
        "title_candidates": identity.get("title_candidates"),
        "novel_identity": novel,
    }


def _to_live_detail(item: Dict[str, Any], summary: Optional[Dict[str, Any]] = None,
                    *, output_path: Optional[Path] = None) -> Dict[str, Any]:
    item = _unwrap_result_item(item)
    identity = (item.get("analysis_result") or {}).get("identity") or {}
    novel = identity.get("novel_identity") or {}
    detail = {
        # 상세 화면은 현재 identity 계약 전체를 받는다. 목록/SSE의 크기는 유지한다.
        **identity,
        "post_id": item.get("post_id"),
        "title": item.get("title", ""),
        "author": item.get("author"),
        "created_at": item.get("created_at"),
        "url": item.get("url"),
        "content": item.get("content") or [],
        "comments": item.get("comments") or [],
        "is_relevant": identity.get("is_relevant"),
        "official_title": novel.get("official_title"),
        "confidence": novel.get("confidence"),
        "discussion_type": identity.get("discussion_type"),
        "topicality": identity.get("topicality"),
        "relevance_scope": identity.get("relevance_scope"),
        "subtype": identity.get("subtype"),
        "work_resolution": identity.get("work_resolution"),
        "anchor_type": identity.get("anchor_type"),
        "anchor_strength": identity.get("anchor_strength"),
        "context_sources": identity.get("context_sources"),
        "consistency_flags": identity.get("consistency_flags"),
        "reason_lines": identity.get("reason_lines"),
        "title_candidates": identity.get("title_candidates"),
        "primary_work": identity.get("primary_work"),
        "mentioned_works": identity.get("mentioned_works"),
        "future_watch_target": identity.get("future_watch_target"),
        "comparison_target": identity.get("comparison_target"),
        "recommendation_candidates": identity.get("recommendation_candidates"),
        "entity_mentions": identity.get("entity_mentions"),
        "reason": identity.get("reason", ""),
        "analysis_notes": ((item.get("analysis_result") or {}).get("analysis") or {}).get("notes"),
        "slang_insight": identity.get("slang_insight"),
        "analysis": (item.get("analysis_result") or {}).get("analysis"),
        "novel_identity": novel,
        "run_meta": row_meta(item),
    }
    if output_path is not None:
        detail["run_manifest"] = bound_manifest(output_path, _OUT_DIR, item=item)
    if output_path is not None and not official_result(output_path):
        detail["recovery_execution"] = read_recovery_view(output_path, _OUT_DIR, item=item)
        detail["recovery_provider_execution"] = read_recovery_provider_view(output_path, _OUT_DIR, item=item)
        detail["recovery_native_execution"] = read_recovery_native_view(output_path, _OUT_DIR, item=item)
        # WAL 재생 행의 원래 run_id와 현재 export를 합치지 않는다.
        detail["recovery_native_export_manifest"] = bound_manifest(output_path, _OUT_DIR)
    if summary:
        for key in ("elapsed", "token_usage", "flow_log", "flow_dropped", "worker_id"):
            if key in summary and summary.get(key) is not None:
                detail[key] = summary.get(key)
    return detail


@app.get("/api/runs")
async def api_runs():
    """기존 최상위 결과와 검증된 중첩 sidecar를 제한된 캐시로 조회한다."""
    current_output, _ = _current_output_binding()
    records = await asyncio.to_thread(_run_index.records, _OUT_DIR, current_output=current_output)
    runs = [_run_public(record) for record in records.values()]
    return JSONResponse(runs, headers={"X-Run-Index-Truncated": str(_run_index.truncated).lower()})


def _run_public(record):
    public = dict(record.public)
    if official_result(record.path):
        return public
    public["timestamp"] = _parse_run_ts(public.get("run_id") or public["filename"])
    run_id = public.get("run_id")
    if run_id and _FULL_RUN_ID_RE.fullmatch(run_id):
        log = inside(_LOG_DIR / f"expert_run_{run_id}.log", _LOG_DIR)
        if log is not None and log.is_file():
            public["log_file"] = log.name
    return public


def _history_record(filename):
    if ".." in filename or "/" in filename or "\\" in filename:
        return None, JSONResponse({"error": "invalid run key"}, status_code=400)
    current_output, _ = _current_output_binding()
    record = _run_index.resolve(filename, _OUT_DIR, current_output=current_output)
    if record is None:
        return None, JSONResponse({"error": "not found"}, status_code=404)
    return record, None


def _history_item(item, record, recovery_view=None, provider_view=None, native_view=None):
    result = dict(_unwrap_result_item(item))
    if official_result(record.path):
        result["run_meta"] = row_meta(result)
        result["run_manifest"] = record.row_binding(result)
        return result
    recovery = (read_recovery_view(record.path, _OUT_DIR, item=result) if recovery_view is None
                else bind_recovery_view_row(recovery_view, result))
    provider = (read_recovery_provider_view(record.path, _OUT_DIR, item=result) if provider_view is None
                else bind_recovery_provider_view_row(provider_view, result))
    native = (read_recovery_native_view(record.path, _OUT_DIR, item=result) if native_view is None
              else bind_recovery_native_view_row(native_view, result))
    result["run_meta"] = row_meta(result)
    result["run_manifest"] = bound_manifest(record.path, _OUT_DIR, item=result, manifest_path=record.manifest)
    result["recovery_execution"] = recovery
    result["recovery_provider_execution"] = provider
    result["recovery_native_execution"] = native
    result["recovery_native_export_manifest"] = bound_manifest(record.path, _OUT_DIR, manifest_path=record.manifest)
    return result


def _history_detail(filename, offset, limit, summary):
    record, error = _history_record(filename)
    if error is not None:
        return error
    try:
        data = (_load_result_file(record.path, record=record) if official_result(record.path)
                else _load_result_file(record.path))
        if not summary:
            if official_result(record.path):
                return JSONResponse([_history_item(item, record) for item in data])
            recovery = read_recovery_view(record.path, _OUT_DIR)
            provider = read_recovery_provider_view(record.path, _OUT_DIR)
            native = read_recovery_native_view(record.path, _OUT_DIR)
            return JSONResponse([_history_item(item, record, recovery, provider, native) for item in data])
        data = [_unwrap_result_item(item) for item in data]
        binding = bound_manifest_rows(record.path, _OUT_DIR, data, manifest_path=record.manifest)
        relevant = sum(1 for item in data if ((item.get("analysis_result") or {}).get("identity") or {}).get("is_relevant"))
        identified = sum(1 for item in data if ((((item.get("analysis_result") or {}).get("identity") or {}).get("novel_identity") or {}).get("official_title")))
        return JSONResponse({
            "items": [_to_history_summary(item) for item in data[offset:offset + limit]],
            "total": len(data), "offset": offset, "limit": limit,
            "has_more": offset + limit < len(data),
            "stats": {"relevant": relevant, "identified": identified, "noise": len(data) - relevant},
            "run": _run_public(record),
            "run_manifest": binding,
            **({} if official_result(record.path) else {
                "recovery_native_execution": read_recovery_native_view(record.path, _OUT_DIR),
                "recovery_native_export_manifest": bound_manifest(record.path, _OUT_DIR, manifest_path=record.manifest),
            }),
        })
    except (OSError, ValueError, RecursionError):
        return JSONResponse({"error": "result unavailable or invalid"}, status_code=422)


@app.get("/api/runs/{filename}")
async def api_run_detail(
    filename: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(200, ge=1, le=1000),
    summary: bool = Query(False),
):
    """불투명 실행 키와 기존 최상위 filename을 모두 지원한다."""
    return await asyncio.to_thread(_history_detail, filename, offset, limit, summary)


@app.get("/api/runs/{filename}/posts/{post_id}")
async def api_run_post_detail(filename: str, post_id: int):
    """특정 과거 실행에서 post_id 상세 결과 반환"""
    record, error = await asyncio.to_thread(_history_record, filename)
    if error is not None:
        return error
    try:
        item = await asyncio.to_thread(_find_post_in_result_file, record.path, post_id, record)
    except (OSError, ValueError, RecursionError):
        return JSONResponse({"error": "result unavailable or invalid"}, status_code=422)
    if item is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(await asyncio.to_thread(_history_item, item, record))


@app.get("/api/runs/{filename}/log")
def api_run_log(filename: str, tail: int = Query(300, ge=1, le=5000)):
    """선택한 실행 ID의 로그만 읽고 큰 로그는 마지막 2 MiB로 제한한다."""
    record, error = _history_record(filename)
    if error is not None:
        return error
    run_id = _run_id_from_current_output(record.path)
    if not run_id:
        return JSONResponse({"lines": [], "source": None, "run_id": None}, status_code=404)
    path = inside(_LOG_DIR / f"expert_run_{run_id}.log", _LOG_DIR)
    if path is None or not path.is_file():
        return JSONResponse({"lines": [], "source": None, "run_id": run_id}, status_code=404)
    try:
        with path.open("rb") as stream:
            size = stream.seek(0, 2)
            start = max(0, size - 2 * 1024 * 1024)
            stream.seek(start)
            raw = stream.read(2 * 1024 * 1024)
        lines = raw.decode("utf-8-sig", errors="replace").splitlines()
        if start and lines:
            lines = lines[1:]
        return JSONResponse({"lines": lines[-tail:], "source": path.name, "run_id": run_id, "truncated": bool(start)})
    except OSError:
        return JSONResponse({"lines": [], "source": None, "run_id": run_id}, status_code=404)


@app.get("/api/logs/{filename}")
async def api_log_detail(filename: str, tail: int = Query(300, ge=1, le=5000)):
    """특정 로그 파일의 마지막 n줄"""
    if ".." in filename or "/" in filename or "\\" in filename:
        return JSONResponse({"error": "invalid filename"}, status_code=400)

    filepath = inside(_LOG_DIR / filename, _LOG_DIR)
    if filepath is None or not filepath.exists() or not filepath.name.startswith("expert_run_"):
        return JSONResponse({"error": "not found"}, status_code=404)

    try:
        lines = filepath.read_text(encoding="utf-8-sig").splitlines()
        return JSONResponse(lines[-tail:])
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# ─── 게시글별 로그 추출 ────────────────────────────────────


def _extract_post_log_from_file(filepath: Path, post_id: int) -> Optional[List[str]]:
    """로그 파일에서 지정한 게시글의 처리 구간을 추출한다.
    시작 배너부터 완료 메시지 뒤의 토큰 요약과 구분선까지 포함한다.
    """
    filepath = inside(filepath, _LOG_DIR)
    if filepath is None:
        return None
    try:
        # 대용량 통합 로그를 한꺼번에 읽으면 파일 크기의 2~3배까지 메모리를 쓸 수 있다.
        # 워커 로그부터 찾고 DASHBOARD_POST_LOG_MAX_FILE_MB를 초과한 파일은 건너뛴다.
        try:
            max_mb = float(os.environ.get("DASHBOARD_POST_LOG_MAX_FILE_MB", "200"))
        except Exception:
            max_mb = 200.0
        if max_mb > 0 and filepath.stat().st_size > max_mb * 1024 * 1024:
            return None
        text = filepath.read_text(encoding="utf-8-sig")
    except Exception:
        return None

    lines = text.splitlines()
    total = len(lines)

    # 과거 로그에는 게시글 번호와 완료 문구 앞에 기호가 붙고, 새 로그에는 시각·워커 접두사가 붙을 수 있다.
    post_id_header_re = re.compile(r"(?:^|[\]\s]|\U0001f4cc\s*)Post ID:\s*(\d+)\s*$")

    def header_id(line: str) -> str:
        match = post_id_header_re.search(line)
        if match:
            return match.group(1)
        if "\U0001f4cc Post ID: " in line:
            return line.partition("Post ID: ")[2].strip()
        return ""

    post_id_str = str(post_id)
    marker_end = f"Post {post_id_str} 완료"

    start_idx = None
    for i, line in enumerate(lines):
        if header_id(line) == post_id_str:
            # 배너 시작(===…) 줄로 역추적 (최대 5줄)
            banner_start = i
            for back in range(1, 6):
                if i - back >= 0 and lines[i - back].strip().startswith("=" * 10):
                    banner_start = i - back
                    break
            start_idx = banner_start
            break

    if start_idx is None:
        return None

    # 완료 메시지 뒤의 구분선까지 찾는다.
    end_idx = total  # 기본값: 파일 끝
    found_end_marker = False
    for i in range(start_idx + 1, total):
        if f"[OK] {marker_end}" in lines[i] or f"\u2705 {marker_end}" in lines[i]:
            found_end_marker = True
            # 완료 마커 이후 추가 줄 포함 (토큰 요약, 구분선 등)
            end_idx = i + 1
            for j in range(i + 1, min(i + 80, total)):
                end_idx = j + 1
                # 다음 게시글 배너 시작이면 중단
                if header_id(lines[j]) not in ("", post_id_str):
                    end_idx = j  # 다음 게시글 배너 전까지
                    break
                if lines[j].strip().startswith("=" * 10):
                    # 다음 게시글의 배너는 포함하지 않는다.
                    if j + 1 < total and "Agentic Pipeline 시작" in lines[j + 1]:
                        end_idx = j
                        break
            break

    if not found_end_marker:
        # 완료 마커를 못 찾은 경우 — 다음 게시글 시작 전까지
        for i in range(start_idx + 5, total):
            if header_id(lines[i]) not in ("", post_id_str):
                end_idx = i
                for back in range(1, 6):
                    if i - back > start_idx and lines[i - back].strip().startswith("=" * 10):
                        end_idx = i - back
                        break
                break

    return lines[start_idx:end_idx]


@app.get("/api/post_log/{post_id}")
def api_post_log(post_id: int, source: str = Query("auto", pattern="^(auto|file)$")):
    """지정한 게시글의 처리 로그를 반환한다.

    대용량 로그 파일을 읽는 동안에도 SSE와 상태 API가 응답해야 한다.
    동기 함수로 선언하면 FastAPI가 스레드 풀에서 실행하므로 uvicorn 이벤트 루프를 막지 않는다.

    검색 순서:
    1. 현재 실행 중인 배치의 로그 (인메모리) — source=file이면 건너뜀
    2. 워커별 로그 파일 (가장 최근 것부터)
    3. 통합 로그 파일 (가장 최근 것부터)

    인메모리 로그는 post_start 이후 워커 라인만 수집되어 시작 배너 등
    앞부분이 빠질 수 있다. 전체 구간이 필요하면 source=file로 호출하면
    로그 파일에서 배너~완료 요약까지 추출해 반환한다.
    """
    try:
        # 1) 인메모리 (현재 실행 중인 배치)
        if source != "file":
            in_memory = monitor.get_post_logs(post_id)
            if in_memory:
                return JSONResponse({
                    "post_id": post_id,
                    "source": "memory",
                    "lines": in_memory,
                })

        output_path, current_scope_declared = _current_output_binding()
        current_run_id = (
            _run_id_from_current_output(output_path)
            if output_path is not None
            else None
        )

        # 2) 워커별 로그 파일 탐색. current output이 선언된 경우 동일 run id로만
        # 범위를 고정하며, 연결 정보가 없다고 과거 실행으로 넘어가지 않는다.
        if _LOG_DIR.exists():
            try:
                worker_pattern = (
                    f"expert_run_{current_run_id}_W*.log"
                    if current_scope_declared and current_run_id
                    else "expert_run_*_W*.log"
                )
                worker_logs = (
                    sorted(
                        _LOG_DIR.glob(worker_pattern),
                        key=lambda p: p.stat().st_mtime,
                        reverse=True,
                    )
                    if (not current_scope_declared or current_run_id)
                    else []
                )
            except OSError:
                worker_logs = []

            for wlog in worker_logs[:32]:  # 최근 32개까지만
                extracted = _extract_post_log_from_file(wlog, post_id)
                if extracted:
                    return JSONResponse({
                        "post_id": post_id,
                        "source": wlog.name,
                        "lines": extracted,
                    })

            # 3) 통합 로그 파일 탐색
            try:
                if current_scope_declared:
                    main_logs = (
                        [_LOG_DIR / f"expert_run_{current_run_id}.log"]
                        if current_run_id
                        else []
                    )
                    main_logs = [path for path in main_logs if path.exists()]
                else:
                    main_logs = sorted(
                        _LOG_DIR.glob("expert_run_*.log"),
                        key=lambda p: p.stat().st_mtime,
                        reverse=True,
                    )
                    main_logs = [p for p in main_logs if "_W" not in p.name]
            except OSError:
                main_logs = []
            for mlog in main_logs[:5]:
                extracted = _extract_post_log_from_file(mlog, post_id)
                if extracted:
                    return JSONResponse({
                        "post_id": post_id,
                        "source": mlog.name,
                        "lines": extracted,
                    })

        return JSONResponse({"post_id": post_id, "source": None, "lines": []}, status_code=404)
    except Exception as exc:
        return JSONResponse(
            {"post_id": post_id, "error": f"{type(exc).__name__}: {exc}"},
            status_code=500,
        )


# ─── SSE 스트림 ────────────────────────────────────────────


@app.get("/sse")
async def sse_stream():
    """Server-Sent Events 스트림"""
    queue = monitor.subscribe()

    async def event_generator():
        try:
            # 브라우저 재연결 간격 안내 (2초)
            yield "retry: 2000\n\n"
            # 연결 즉시 현재 상태 전송
            status = monitor.get_status()
            yield f"event: status\ndata: {json.dumps(status, ensure_ascii=False)}\n\n"
            # 현재까지의 결과도 전송 (재연결 시 누락 복구)
            # limit 200이면 초기 페이로드가 ~240KB에 달해 접속/재연결마다 부담 —
            # 50건이면 첫 화면 채우기에 충분하고 나머지는 /api/results 페이지로.
            results = _build_live_results_payload(offset=0, limit=50, order="desc")
            if results["items"]:
                yield f"event: restore\ndata: {json.dumps(results['items'], ensure_ascii=False, default=str)}\n\n"

            while True:
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=25)
                    yield f"data: {msg}\n\n"
                except asyncio.TimeoutError:
                    # keepalive — 연결 유지 확인
                    yield ": heartbeat\n\n"
        except (asyncio.CancelledError, GeneratorExit):
            pass
        finally:
            monitor.unsubscribe(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "Access-Control-Allow-Origin": "*",
        },
    )


# ─── 서버 기동 헬퍼 ────────────────────────────────────────


def start_dashboard(host: str = "0.0.0.0", port: int = 0) -> threading.Thread:
    """
    별도 데몬 스레드에서 대시보드 서버를 기동합니다.
    expert_main.py 에서 호출합니다.

    Returns:
        기동된 Thread 객체
    """
    if port == 0:
        port = int(os.environ.get("DASHBOARD_PORT", "8080"))

    # 포트 충돌 시 자동으로 다음 포트를 탐색한다.
    # (Windows에서 10048 발생 시 대시보드가 조용히 죽는 문제 방지)
    def _is_port_available(bind_host: str, bind_port: int) -> bool:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((bind_host, bind_port))
            return True
        except OSError:
            return False
        finally:
            s.close()

    preferred_port = int(port)
    selected_port = preferred_port
    if not _is_port_available(host, selected_port):
        for candidate in range(preferred_port + 1, preferred_port + 32):
            if _is_port_available(host, candidate):
                selected_port = candidate
                break
        else:
            raise RuntimeError(
                f"Dashboard port unavailable: {host}:{preferred_port} (fallback failed)"
            )

    def _run():
        import uvicorn
        uvicorn.run(
            app,
            host=host,
            port=selected_port,
            log_level="warning",  # uvicorn 자체 로그는 최소화
            access_log=False,
        )

    t = threading.Thread(target=_run, daemon=True, name="dashboard")
    # 호출부에서 실제 바인드 포트를 로깅할 수 있게 노출
    setattr(t, "dashboard_port", selected_port)
    t.start()
    return t
