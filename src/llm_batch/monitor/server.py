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
from collections import deque
from functools import lru_cache
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Dict, List, Optional

from fastapi import Body, FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .event_bus import monitor
from .run_index import (
    COMMENT_PREVIEW_LIMIT, RESULT_LIMIT, RunIndex, _row_bindings, bound_manifest, bound_manifest_rows,
    direct_path, history_checkpoint_path, inside, official_result, post_metadata, row_meta,
)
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


@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> Response:
    return Response(status_code=204)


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
                    _schedule_checkpoint_restore(monitor)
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
        await asyncio.to_thread(_build_live_results_payload, offset=offset, limit=limit,
                                order=order, q=q, relevance=relevance)
    )


@app.get("/api/results/{post_id}")
async def api_result_detail(post_id: int):
    """현재 실행 결과에서 특정 post_id의 상세 정보를 반환"""
    status = monitor.get_status()
    summary = monitor.get_result_summary(post_id)
    output, _ = _current_output_binding(status)
    checkpoint_tried = False
    for path in _candidate_result_paths(status):
        if not path.exists():
            continue
        try:
            if path == output and not official_result(path) and path.stat().st_size > RESULT_LIMIT:
                checkpoint_tried = True
                detail = await asyncio.to_thread(_checkpoint_detail, status, output, post_id, summary)
                if detail is not None and _binding_key(status) == _binding_key(monitor.get_status()):
                    return JSONResponse(detail)
                continue
            item = await asyncio.to_thread(_find_post_in_result_file, path, post_id)
        except (OSError, ValueError, RecursionError):
            return JSONResponse({"error": "result unavailable or invalid"}, status_code=422)
        if item is not None:
            return JSONResponse(await asyncio.to_thread(_to_live_detail, item, summary=summary, output_path=output or path))

    if output and not official_result(output) and not checkpoint_tried:
        detail = await asyncio.to_thread(_checkpoint_detail, status, output, post_id, summary)
        if detail is not None and _binding_key(status) == _binding_key(monitor.get_status()):
            return JSONResponse(detail)

    if summary and _binding_key(status) == _binding_key(monitor.get_status()):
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
        if type(item.get("post_id")) is int and item["post_id"] == post_id:
            return item
    return None


def _is_final_result_file(path_or_name: Any) -> bool:
    name = Path(str(path_or_name or "")).name
    return bool(_FINAL_RESULT_RE.fullmatch(name))


def _current_output_binding(status=None) -> tuple[Optional[Path], bool]:
    """저장소 안의 현재 결과 경로와 조회 범위 지정 여부를 반환한다.

    현재 결과 경로가 지정됐다면 최종 JSON이 없어도 해당 경로만 사용한다.
    경로를 신뢰할 수 없을 때는 (None, True)를 반환해 다른 실행의 결과를 읽지 않게 한다.
    """

    status = monitor.get_status() if status is None else status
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


def _run_id_from_current_output(output_path: Path, binding=None) -> Optional[str]:
    """과거 실행의 시각을 가져오지 않고 현재 실행의 정확한 ID를 찾는다."""
    match = _FINAL_RESULT_RE.fullmatch(output_path.name)
    binding = binding or bound_manifest(output_path, _OUT_DIR)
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


def _binding_key(status):
    return status.get("output_file"), status.get("run_id"), status.get("publication_scope_id")


def _log_run_id(output: Path, status, binding) -> Optional[str]:
    """작은 결과와 공식 결과는 기존 행 검증을 그대로 거친다."""
    _, live_run, scope = _binding_key(status)
    meta = binding["summary"]
    if binding["binding_status"] == "MISMATCH" or (scope and meta.get("publication_scope_id") != scope):
        return None
    if output.is_file() and not official_result(output) and output.stat().st_size > RESULT_LIMIT:
        if (binding.get("artifact_kind") == "RESULT" and isinstance(live_run, str)
                and _FULL_RUN_ID_RE.fullmatch(live_run) and meta.get("run_id") == live_run
                and isinstance(meta.get("publication_scope_id"), str) and meta["publication_scope_id"]):
            return live_run
        return None
    run_id = _run_id_from_current_output(output, binding)
    return run_id if not live_run or live_run == run_id else None


class _AppendIndex:
    """파일 핸들을 보관하지 않고 완결된 줄의 다음 바이트부터 갱신한다."""

    def __init__(self):
        self.lock = threading.Lock()
        self.stamp = None
        self.offset = 0
        self.entries = {}

    def reset(self):
        self.entries.clear()
        self.offset = 0

    def update(self, stream):
        st = os.fstat(stream.fileno())
        stamp = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
        if stamp == self.stamp:
            return st.st_size
        if self.stamp and (stamp[:2] != self.stamp[:2] or st.st_size <= self.stamp[3]):
            self.reset()
        stream.seek(self.offset)
        while self.offset < st.st_size:
            raw = stream.readline(st.st_size - self.offset)
            if not raw.endswith(b"\n"):
                break
            self.accept(raw)
            self.offset += len(raw)
        self.stamp = stamp
        return st.st_size


def _worker_number(value):
    return value if type(value) is int and value >= 0 else None


class _CheckpointIndex(_AppendIndex):
    def __init__(self, path, run_id, scope):
        super().__init__()
        self.path, self.run_id, self.scope = path, run_id, scope

    def parse(self, raw):
        try:
            row = json.loads(raw)
            if row["status"] != "completed":
                return None
            item, commit, pid = row["result"], row["publication_commit"], row["post_id"]
            meta = item["run_meta"]
            if (type(pid) is not int or type(item["post_id"]) is not int or type(commit["post_id"]) is not int
                    or item["post_id"] != pid or commit["post_id"] != pid
                    or meta["run_id"] != self.run_id or commit["attempt_run_id"] != self.run_id
                    or commit["publication_scope_id"] != self.scope
                    or meta.get("publication_scope_id", self.scope) != self.scope
                    or row.get("run_id", self.run_id) != self.run_id
                    or row.get("publication_scope_id", self.scope) != self.scope
                    or _row_bindings(meta, "run_id") != {self.run_id}
                    or _row_bindings(meta, "publication_scope_id") - {self.scope}
                    or row.get("global_idx") != commit.get("input_index")):
                return None
            worker = _worker_number(meta.get("worker_id"))
            if (("worker_id" in row and row["worker_id"] != worker)
                    or ("worker_id" in commit and commit["worker_id"] != worker)
                    or ("worker_id" in meta and worker is None)):
                return None
            return item, worker, row.get("global_idx")
        except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
            return None

    def accept(self, raw):
        parsed = self.parse(raw)
        if not parsed:
            return
        item, worker, _ = parsed
        try:
            summary = _to_history_summary(item)
            summary["worker_id"] = worker
            identity = (item.get("analysis_result") or {}).get("identity") or {}
            for key in ("identity_state", "is_novel_related", "is_resolved_work_discussion",
                        "title_resolution_state", "title_resolution_allowed", "primary_subject_type",
                        "primary_subject_text", "reason"):
                summary[key] = identity.get(key)
        except (TypeError, AttributeError):
            return
        self.entries[item["post_id"]] = self.offset, len(raw), summary

    def cached_worker(self, post_id):
        # 로그 한 건 때문에 체크포인트 전체를 스캔하거나 복구 스레드를 기다리지 않는다.
        if not self.lock.acquire(blocking=False):
            return None
        try:
            entry = self.entries.get(post_id)
            if self.stamp and entry:
                st = self.path.stat()
                if ((st.st_dev, st.st_ino) == self.stamp[:2]
                        and (st.st_size > self.stamp[3] or (st.st_mtime_ns, st.st_size) == self.stamp[2:])):
                    return entry[2]["worker_id"]
        finally:
            self.lock.release()

    def lookup(self, post_id=None, *, post_ids=None):
        with self.lock, self.path.open("rb") as stream:
            self.update(stream)
            if post_ids is not None:
                return {pid: self.entries[pid][2] for pid in post_ids if pid in self.entries}
            if post_id is None:
                return [entry[2] for entry in self.entries.values()]
            entry = self.entries.get(post_id)
            if entry is None:
                return None
            offset, size, _ = entry
            stream.seek(offset)
            parsed = self.parse(stream.read(size))
            if parsed and parsed[0]["post_id"] == post_id:
                return parsed[:2]


@lru_cache(maxsize=2)
def _checkpoint_index(path, run_id, scope):
    return _CheckpointIndex(path, run_id, scope)


def _bound_checkpoint(output, status, binding, run_id):
    _, live_run, scope = _binding_key(status)
    if (not run_id or live_run != run_id or not isinstance(scope, str) or not scope
            or official_result(output) or binding.get("artifact_kind") != "RESULT"
            or binding["summary"].get("publication_scope_id") != scope
            or binding["summary"].get("run_id") != run_id):
        return None
    path = direct_path(output.with_name(output.stem + "_checkpoint.jsonl"), _OUT_DIR)
    if path and path.is_file():
        return _checkpoint_index(path, run_id, scope)


def _current_checkpoint(output, status):
    if not status.get("run_id") or not status.get("publication_scope_id"):
        return None
    binding = bound_manifest(output, _OUT_DIR)
    index = _bound_checkpoint(output, status, binding, status["run_id"])
    if index and _log_run_id(output, status, binding) == status["run_id"]:
        return index


def _checkpoint_detail(status, output, post_id, summary):
    try:
        index = _current_checkpoint(output, status)
        parsed = index and index.lookup(post_id)
        if parsed:
            item, worker = parsed
            detail = _to_live_detail(item, summary=summary, output_path=output)
            manifest = detail["run_manifest"]
            if (manifest["binding_status"] in ("BOUND", "PARTIAL")
                    and _binding_key(manifest["summary"])[1:] == _binding_key(status)[1:]):
                detail["worker_id"] = worker
                return detail
    except (OSError, ValueError, RecursionError):
        return None


_restore_lock = threading.Lock()
_restoring = set()


def _schedule_checkpoint_restore(state):
    status = state.get_status()
    if (not all(isinstance(v, str) and v for v in _binding_key(status))
            or status["done_count"] <= state.get_results(limit=0)["total"]):
        return
    key = _binding_key(status)

    def restore():
        try:
            output, _ = _current_output_binding(status)
            if not output or official_result(output):
                return
            index = _current_checkpoint(output, status)
            if index:
                summaries = index.lookup()
                if _binding_key(bound_manifest(output, _OUT_DIR)["summary"])[1:] == key[1:]:
                    state.restore_completed(key, summaries)
        except (OSError, ValueError, RecursionError):
            # 파일 교체 중이면 다음 스냅샷에서 재시도한다.
            return
        finally:
            with _restore_lock:
                _restoring.discard(key)

    with _restore_lock:
        if key in _restoring:
            return
        _restoring.add(key)
    thread = threading.Thread(target=restore, name="dashboard-checkpoint", daemon=True)
    thread.start()
    return thread


def _recent_final_result_paths() -> List[Path]:
    if not _OUT_DIR.exists():
        return []
    return [
        path
        for path in sorted(_OUT_DIR.glob("expert_result_*.json"), reverse=True)
        if _is_final_result_file(path)
    ]


def _candidate_result_paths(status=None) -> List[Path]:
    candidate_paths: List[Path] = []
    output_path, current_scope_declared = _current_output_binding(status)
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


def _checkpoint_page(output, status, post_ids):
    """완료 이벤트에서 생략된 원글 정보를 현재 실행의 색인으로만 보완한다."""
    try:
        index = _current_checkpoint(output, status)
        if index:
            return index.lookup(post_ids=post_ids)
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def _build_live_results_payload(
    offset: int = 0,
    limit: int = 200,
    order: str = "desc",
    q: str = "",
    relevance: str = "all",
) -> Dict[str, Any]:
    status = monitor.get_status()
    payload = monitor.get_results(offset=offset, limit=limit, order=order, q=q, relevance=relevance)
    items = payload.get("items") or []

    if not items:
        return payload

    output, _ = _current_output_binding(status)
    if not output and not any(_summary_needs_identity_enrichment(item) for item in items):
        return payload

    # 상세 조회와 같은 순서로 결과·저장 대기 목록·체크포인트에서 누락분을 찾는다.
    # bool은 정수와 같은 키로 조회될 수 있고 객체형 식별자는 해시할 수 없다.
    # 구형 이벤트의 댓글 수가 미리보기 한도와 같으면 전체 건수를 확인해야 한다.
    remaining = {
        item["post_id"] for item in items
        if type(item.get("post_id")) in (int, str)
        and (
            _summary_needs_identity_enrichment(item)
            or "gallery_id" not in item
            or item.get("comment_count") in (None, COMMENT_PREVIEW_LIMIT)
        )
    }
    saved = {}
    by_post_id = {}
    checkpoint_tried = False
    for path in _candidate_result_paths(status):
        if not remaining:
            break
        try:
            if not path.exists():
                continue
            if path == output and not official_result(path) and path.stat().st_size > RESULT_LIMIT:
                checkpoint_tried = True
                saved = _checkpoint_page(output, status, remaining)
                remaining.difference_update(saved)
                continue
            raw_items = _load_result_file(path)
        except (OSError, ValueError, RecursionError):
            continue
        for raw_item in raw_items:
            item = _unwrap_result_item(raw_item)
            post_id = item.get("post_id")
            if type(post_id) in (int, str) and post_id in remaining:
                by_post_id[post_id] = item
                remaining.remove(post_id)
                if not remaining:
                    break
        # 현재 경로가 지정되지 않은 구형 실행도 여러 과거 결과를 섞지 않는다.
        if not output and by_post_id:
            break
    if remaining and output and not official_result(output) and not checkpoint_tried:
        saved = _checkpoint_page(output, status, remaining)

    if _binding_key(status) != _binding_key(monitor.get_status()):
        return payload
    enriched_items = []
    for summary in items:
        pid = summary.get("post_id")
        if type(pid) not in (int, str):
            pid = None
        raw_item = by_post_id.get(pid)
        if raw_item is not None and _summary_needs_identity_enrichment(summary):
            summary = _enrich_summary_from_result(summary, raw_item)
        elif pid in saved or (raw_item is not None and output):
            source = saved[pid] if pid in saved else raw_item
            summary = {**summary, **post_metadata(source, summary)}
        elif "gallery_id" not in summary:
            summary = {**summary, **post_metadata(summary)}
        enriched_items.append(summary)
    payload["items"] = enriched_items
    return payload


def _enrich_summary_from_result(summary: Dict[str, Any], item: Dict[str, Any]) -> Dict[str, Any]:
    item = _unwrap_result_item(item)
    identity = (item.get("analysis_result") or {}).get("identity") or {}
    novel = identity.get("novel_identity") or {}
    enriched = dict(summary)
    enriched.update({
        **post_metadata(item, summary),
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
        **post_metadata(item),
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
        **post_metadata(item, summary),
        "content": item.get("content") or [],
        "comments": item.get("comments"),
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
        result.update(post_metadata(result))
        return result
    # 복구 보고서는 저장된 원본 행과 대조한 뒤에만 화면용 필드를 추가한다.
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
    result.update(post_metadata(result))
    return result


def _file_stamp(stat):
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size


_CHECKPOINT_ROW_LIMIT = RESULT_LIMIT


class _HistoryCheckpoint:
    """이력은 현재 실행과 달리 손상된 행을 건너뛰거나 이전 색인에 이어 쓰지 않는다."""

    def __init__(self, path, stamp, run_id, scope):
        self.parser = _CheckpointIndex(path, run_id, scope)
        self.stamp = stamp
        self.offsets = {}
        ordered = {}
        self.missing = set()
        with path.open("rb") as stream:
            if _file_stamp(os.fstat(stream.fileno())) != stamp:
                raise ValueError("checkpoint changed")
            start = 0
            while start < stamp[-1]:
                raw = stream.readline(_CHECKPOINT_ROW_LIMIT + 1)
                if len(raw) > _CHECKPOINT_ROW_LIMIT or not raw.endswith(b"\n"):
                    raise ValueError("invalid checkpoint row size or terminator")
                parsed = self.parser.parse(raw)
                if not parsed:
                    raise ValueError("invalid history checkpoint row")
                item, worker, position = parsed
                pid = item["post_id"]
                if ("result" in item or type(position) is not int
                        or position in ordered or pid in self.offsets):
                    raise ValueError("ambiguous checkpoint row")
                if not _row_bindings(item["run_meta"], "publication_scope_id"):
                    self.missing.add("PUBLICATION_SCOPE_NOT_RECORDED")
                try:
                    ordered[position] = _to_history_summary(item)
                except (TypeError, AttributeError) as exc:
                    raise ValueError("invalid checkpoint summary") from exc
                end = start + len(raw)
                self.offsets[pid] = start, end, worker
                start = end
            if not ordered or _file_stamp(os.fstat(stream.fileno())) != stamp:
                raise ValueError("empty or changed checkpoint")
        self.items = [ordered[i] for i in sorted(ordered)]
        self.stats = _history_stats(self.items)

    def post(self, post_id):
        entry = self.offsets.get(post_id)
        if entry is None:
            return None
        start, end, worker = entry
        with self.parser.path.open("rb") as stream:
            if _file_stamp(os.fstat(stream.fileno())) != self.stamp:
                raise ValueError("checkpoint changed")
            stream.seek(start)
            parsed = self.parser.parse(stream.read(end - start))
            if (not parsed or parsed[0]["post_id"] != post_id or parsed[1] != worker
                    or _file_stamp(os.fstat(stream.fileno())) != self.stamp):
                raise ValueError("checkpoint offset mismatch")
            return parsed[0]


_history_index_lock = threading.Lock()


@lru_cache(maxsize=2)
def _history_index(path, stamp, run_id, scope):
    return _HistoryCheckpoint(path, stamp, run_id, scope)


def _history_checkpoint(record):
    path = history_checkpoint_path(record, _OUT_DIR)
    if path is None:
        return None
    # 동시 목록·상세 요청도 같은 파일을 한 번만 색인한다. 현재 실행의 잠금과 분리한다.
    with _history_index_lock:
        index = _history_index(path, _file_stamp(path.stat()), record.payload["run_id"],
                               record.payload["publication_scope_id"])
    count = record.payload.get("completed_count")
    if ((count is not None and (type(count) is not int or count != len(index.items)))
            or history_checkpoint_path(record, _OUT_DIR) != path or _file_stamp(path.stat()) != index.stamp):
        raise ValueError("checkpoint count or binding changed")
    return index


def _history_stats(items):
    relevant = sum(bool(item["is_relevant"]) for item in items)
    identified = sum(bool(item["official_title"]) for item in items)
    return {"relevant": relevant, "identified": identified, "noise": len(items) - relevant}


def _history_detail(filename, offset, limit, summary, q="", relevance="all", order="asc"):
    record, error = _history_record(filename)
    if error is not None:
        return error
    try:
        index = _history_checkpoint(record) if summary else None
        if index is None:
            data = (_load_result_file(record.path, record=record) if official_result(record.path)
                    else _load_result_file(record.path))
        if not summary:
            if official_result(record.path):
                return JSONResponse([_history_item(item, record) for item in data])
            recovery = read_recovery_view(record.path, _OUT_DIR)
            provider = read_recovery_provider_view(record.path, _OUT_DIR)
            native = read_recovery_native_view(record.path, _OUT_DIR)
            return JSONResponse([_history_item(item, record, recovery, provider, native) for item in data])
        if index is None:
            data = [_unwrap_result_item(item) for item in data]
            binding = bound_manifest_rows(record.path, _OUT_DIR, data, manifest_path=record.manifest)
            items = [_to_history_summary(item) for item in data]
            stats = _history_stats(items)
        else:
            items, stats = index.items, index.stats
            binding = bound_manifest(record.path, _OUT_DIR, payload=record.payload)
            if binding["binding_status"] != "BOUND":
                raise ValueError("checkpoint binding changed")
            if index.missing:
                binding.update(binding_status="PARTIAL", reason_codes=sorted(index.missing))
        needle = q.strip().lower()
        if relevance != "all":
            items = [it for it in items if bool(it["is_relevant"]) == (relevance == "relevant")]
        if needle:
            items = [it for it in items if any(needle in str(it[k] or "").lower()
                                               for k in ("post_id", "title", "official_title"))]
        if order == "desc":
            stop = max(0, len(items) - offset)
            page = items[max(0, stop - limit):stop][::-1]
        else:
            page = items[offset:offset + limit]
        return JSONResponse({
            "items": page, "total": len(items), "offset": offset, "limit": limit,
            "has_more": offset + limit < len(items),
            "stats": stats,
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
    q: Annotated[str, Query(max_length=200)] = "",
    relevance: Annotated[str, Query(pattern="^(all|relevant|noise)$")] = "all",
    order: Annotated[str, Query(pattern="^(asc|desc)$")] = "asc",
):
    """불투명 실행 키와 기존 최상위 filename을 모두 지원한다."""
    return await asyncio.to_thread(_history_detail, filename, offset, limit, summary, q, relevance, order)


@app.get("/api/runs/{filename}/results")
def api_run_results(
    filename: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(200, ge=1, le=1000),
    q: str = Query("", max_length=200),
    relevance: str = Query("all", pattern="^(all|relevant|noise)$"),
    order: str = Query("asc", pattern="^(asc|desc)$"),
):
    return _history_detail(filename, offset, limit, True, q, relevance, order)


def _history_post(record, post_id):
    index = _history_checkpoint(record)
    if index is not None:
        return index.post(post_id)
    return _find_post_in_result_file(record.path, post_id, record)


@app.get("/api/runs/{filename}/posts/{post_id}")
async def api_run_post_detail(filename: str, post_id: int):
    """특정 과거 실행에서 post_id 상세 결과 반환"""
    record, error = await asyncio.to_thread(_history_record, filename)
    if error is not None:
        return error
    try:
        item = await asyncio.to_thread(_history_post, record, post_id)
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
    try:
        index = _history_checkpoint(record)
        run_id = index.parser.run_id if index else _run_id_from_current_output(record.path)
    except (OSError, ValueError, RecursionError):
        run_id = None
    if not run_id:
        return JSONResponse({"lines": [], "source": None, "run_id": None}, status_code=404)
    resolve_log = direct_path if index else inside
    path = resolve_log(_LOG_DIR / f"expert_run_{run_id}.log", _LOG_DIR)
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


_POST_HEADER = re.compile(r"(?:^|[\]\s]|📌\s*)Post ID:\s*([0-9]+)\s*$")
_PIPELINE_HEADER = re.compile(r"\[W\d+\]\[\d+/\d+\]\s+Agentic Pipeline 시작\s*$")
_SEPARATOR = re.compile(r"={10,}")


class _LogIndex(_AppendIndex):
    def __init__(self):
        super().__init__()
        self.previous = deque(maxlen=3)
        self.current = None
        self.hybrid = False

    def reset(self):
        super().reset()
        self.previous.clear()
        self.current = None
        self.hybrid = False

    def header(self, text):
        if "Post ID:" not in text:
            return None
        match = _POST_HEADER.search(text)
        if not match:
            return None
        start = self.offset
        if self.previous and self.previous[-1][1] == "separator":
            start = self.previous[-1][0]
            if (len(self.previous) == 3 and self.previous[0][1] == "separator"
                    and self.previous[1][1] == "pipeline"):
                return match[1], self.previous[0][0], True
        elif match.start() and "📌" not in text and not text.startswith("["):
            return None
        # hybrid-m3 본문에 인용된 단독 Post ID는 다음 글의 경계가 아니다.
        if not self.hybrid:
            return match[1], start, False

    def accept(self, raw):
        text = raw.decode("utf-8-sig", errors="replace").strip()
        header = self.header(text)
        if header:
            pid, start, self.hybrid = header
            if self.current:
                self.entries[self.current] = self.entries[self.current][0], start
            self.current = pid
            self.entries[pid] = start, None
        kind = None
        if _SEPARATOR.fullmatch(text):
            kind = "separator"
        elif _PIPELINE_HEADER.search(text):
            kind = "pipeline"
        self.previous.append((self.offset, kind))

    def read(self, stream, post_id):
        size = self.update(stream)
        pid = str(post_id)
        bounds = self.entries.get(pid)
        # 개행 없는 마지막 헤더는 다음 append에서 숫자가 더 붙을 수 있다.
        if size > self.offset:
            stream.seek(self.offset)
            header = self.header(stream.read(size - self.offset).decode("utf-8-sig", errors="replace").strip())
            if header and header[0] == pid:
                bounds = header[1], None
            elif header and self.current == pid:
                bounds = bounds[0], header[1]
        if not bounds:
            return None
        start, end = bounds
        stream.seek(start)
        lines = stream.read((end or size) - start).decode("utf-8-sig", errors="replace").splitlines()
        while lines and not lines[-1].strip():
            lines.pop()
        return lines


@lru_cache(maxsize=64)
def _log_index(filepath):
    return _LogIndex()


def _extract_post_log_from_file(filepath: Path, post_id: int) -> Optional[List[str]]:
    filepath = direct_path(filepath, _LOG_DIR)
    if filepath is None:
        return None
    try:
        max_mb = float(os.environ.get("DASHBOARD_POST_LOG_MAX_FILE_MB", "200"))
    except ValueError:
        max_mb = 200.0
    index = _log_index(filepath)
    try:
        with index.lock, filepath.open("rb") as stream:
            if max_mb > 0 and os.fstat(stream.fileno()).st_size > max_mb * 1024 * 1024:
                return None
            return index.read(stream, post_id)
    except OSError:
        return None


def _log_complete(lines, post_id):
    result_seen = False
    for line in lines:
        if f"[OK] Post {post_id} 완료" in line or f"✅ Post {post_id} 완료" in line:
            return True
        if f"Result (post_id={post_id}):" in line:
            result_seen = True
        if result_seen and line.lstrip().startswith("reason:"):
            return True
    return False


@app.get("/api/runs/{filename}/post_log/{post_id}")
def api_run_post_log(filename: str, post_id: int):
    """선택한 실행의 해당 게시글에 기록된 워커 로그만 노출한다."""
    record, error = _history_record(filename)
    if error is not None:
        return error
    try:
        if not official_result(record.path):
            index = _history_checkpoint(record)
            if index is not None:
                run_id = index.parser.run_id
                entry = index.offsets.get(post_id)
                worker = entry[2] if entry else None
            else:
                run_id = _run_id_from_current_output(record.path)
                item = _find_post_in_result_file(record.path, post_id, record) if run_id else None
                meta = (item or {}).get("run_meta")
                worker = _worker_number(meta.get("worker_id")) if isinstance(meta, dict) else None
            if run_id and worker is not None:
                path = _LOG_DIR / f"expert_run_{run_id}_W{worker}.log"
                lines = _extract_post_log_from_file(path, post_id)
                if lines:
                    return JSONResponse({"post_id": post_id, "source": path.name, "lines": lines,
                                         "run_id": run_id, "partial": not _log_complete(lines, post_id)})
    except (OSError, ValueError, RecursionError):
        return JSONResponse({"error": "result unavailable or invalid"}, status_code=422)
    return JSONResponse({"post_id": post_id, "source": None, "lines": []}, status_code=404)


def _post_log_files(status, post_id, active, summary):
    output, _ = _current_output_binding(status)
    if not output:
        return
    binding = bound_manifest(output, _OUT_DIR)
    run_id = _log_run_id(output, status, binding)
    if not run_id:
        return
    worker = _worker_number((active or summary or {}).get("worker_id"))
    if worker is None:
        checkpoint = _bound_checkpoint(output, status, binding, run_id)
        if checkpoint:
            worker = checkpoint.cached_worker(post_id)
    prefix = f"expert_run_{run_id}"
    preferred = _LOG_DIR / f"{prefix}_W{worker}.log" if worker is not None else None
    if preferred:
        yield preferred
    # 로그 디렉터리에 과거 실행이 많아도 현재 워커를 먼저 직접 조회한다.
    parallel = binding["summary"].get("effective_parallel") or status.get("parallel_count")
    tried = {preferred}
    if type(parallel) is int and 1 < parallel <= 128:
        for number in range(parallel):
            path = _LOG_DIR / f"{prefix}_W{number}.log"
            if path not in tried:
                tried.add(path)
                yield path
    for path in sorted(_LOG_DIR.glob(f"{prefix}_W*.log")):
        if path not in tried and re.fullmatch(rf"{prefix}_W[0-9]+\.log", path.name):
            yield path
    if (status.get("parallel_count") or 1) == 1 and (parallel or 1) == 1:
        yield _LOG_DIR / f"{prefix}.log"


@app.get("/api/post_log/{post_id}")
def api_post_log(post_id: int, source: str = Query("auto", pattern="^(auto|file)$")):
    """같은 실행의 워커 원문을 우선하고, auto에서만 메모리 일부를 보완한다."""
    status = monitor.get_status()
    active = (status.get("active_posts") or {}).get(str(post_id))
    summary = monitor.get_result_summary(post_id)
    memory = monitor.get_post_logs(post_id) if source != "file" else []
    try:
        for path in _post_log_files(status, post_id, active, summary):
            lines = _extract_post_log_from_file(path, post_id)
            if not lines:
                continue
            if active and len(memory) >= len(lines):
                break
            if _binding_key(status) != _binding_key(monitor.get_status()):
                memory = []
                break
            return JSONResponse({"post_id": post_id, "source": path.name, "lines": lines,
                                 "partial": bool(active) or not _log_complete(lines, post_id)})
    except (OSError, ValueError, RecursionError):
        pass
    if memory and _binding_key(status) == _binding_key(monitor.get_status()):
        return JSONResponse({"post_id": post_id, "source": "memory", "lines": memory, "partial": True})
    return JSONResponse({"post_id": post_id, "source": None, "lines": []}, status_code=404)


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
            results = await asyncio.to_thread(_build_live_results_payload, offset=0, limit=50, order="desc")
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
