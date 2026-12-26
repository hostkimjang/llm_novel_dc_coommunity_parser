"""저장 결과를 읽기만 하는 제한된 실행 인덱스와 manifest 연결 계약."""
from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

FINAL_RESULT = re.compile(r"^expert_result_(\d{8}_\d{6}_\d+)\.json$")
RUN_ID = re.compile(r"^\d{8}_\d{6}_\d+$")
RUN_KEY = re.compile(r"^run_[0-9a-f]{32}$")
OFFICIAL_PATH = re.compile(r"m3_wave[0-9]+_[0-9]{8}(/s[0-9]+_official_shadow[0-9]+(/run_root)?)?")
PRUNED = {"image_cache", "frames", "web_cache", "docker_logs", "launcher_logs", "__pycache__", ".pytest_cache"}
MANIFEST_LIMIT = 2 * 1024 * 1024
RESULT_LIMIT = 128 * 1024 * 1024
COMMENT_PREVIEW_LIMIT = 30
RECENT_CURRENT_LIMIT = 24
MANIFEST_KEYS = (
    "run_id", "publication_scope_id", "terminal_artifacts_finalized", "completed_count",
    "completed_subset_count", "completed_subset_written", "completed_subset_only", "input_post_count",
    "failed_count", "pending_count", "flushed_count",
    "requested_parallel", "effective_parallel", "vlm_enabled", "ocr_enabled",
    "publication_execution_mode", "execution_mode", "execution_config",
    "source_context_diagnostics_policy", "decision_call_measurement",
    "candidate_retrieval_policy",
    "candidate_reranker_policy",
    "candidate_calibration_policy",
    "candidate_inference_policy",
    "candidate_reranker_semantics_policy",
    "community_knowledge_policy",
    "decision_call_ledger_summary", "decision_ledger_v2_shadow_status",
    "paired_execution_observation", "paired_execution_runtime_fields",
    "recovery_activation_schema", "recovery_activation_requested_mode",
    "recovery_activation_mode", "recovery_activation_public_apply",
    "recovery_activation_status", "recovery_activation_journal",
    "recovery_activation_event_count", "recovery_activation_proposals_observed",
    "recovery_activation_events_created", "recovery_activation_events_replayed",
    "recovery_activation_append_errors", "recovery_activation_tail_repair_count",
    "recovery_activation_error_samples",
    "native_recovery_policy", "native_recovery_policy_file_sha256", "native_recovery_view_path",
    "native_recovery_application_mode", "native_recovery_mutable_learning",
)
ROW_META_KEYS = (
    "run_id", "publication_scope_id", "requested_parallel", "effective_parallel",
    "model", "llm_mode", "measurement_execution_source", "decision_call_ledger",
    "decision_call_ledger_summary", "decision_call_attempt_receipt",
    "decision_call_measurement", "decision_cost_trace", "execution_config",
    "source_context_diagnostics",
    "candidate_retrieval_shadow",
    "candidate_reranker_shadow",
    "candidate_calibration_shadow", "candidate_reranker_capture",
    "candidate_reranker_inference", "candidate_inference_capture",
    "candidate_reranker_semantics", "candidate_reranker_semantics_capture",
    "paired_execution_observation", "paired_execution_runtime_fields",
    "community_knowledge_readback",
    "semantic_review_router_receipt", "semantic_recovery_plan_receipt",
)


def inside(path: Path, root: Path) -> Path | None:
    try:
        resolved = path.resolve()
        resolved.relative_to(root.resolve())
        return resolved
    except (OSError, ValueError, RuntimeError):
        return None


def _linked(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def direct_path(path: Path, root: Path) -> Path | None:
    """resolve()가 링크를 따라가기 전에 입력 경로 자체를 먼저 검사한다."""
    try:
        if ".." in path.parts:
            return None
        absolute = path.absolute()
        base = root.absolute()
        absolute.relative_to(base)
        for part in (absolute, *absolute.parents):
            if _linked(part):
                return None
            if part == base:
                break
        return inside(absolute, base)
    except (OSError, ValueError, RuntimeError):
        return None


def official_result(path: Path) -> bool:
    return path.name == "results.json" and path.parent.name == "run_root"


def _sidecar(output: Path) -> Path:
    return output.with_name("manifest.json" if official_result(output) else f"{output.stem}_manifest.json")


def _official_manifest(path: Path) -> bool:
    return path.name == "manifest.json" and path.parent.name == "run_root"


def _complete(payload: dict[str, Any]) -> bool:
    for key in ("run_id", "run_spec_sha256", "plan_pin", "wal_sha256", "results_sha256"):
        value = payload.get(key)
        pattern = r"[0-9a-f]{32}" if key == "run_id" else r"[0-9a-f]{64}"
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            return False
    for key in ("input_post_count", "completed_count", "flushed_count", "failed_count", "pending_count"):
        if type(payload.get(key)) is not int or payload[key] < 0:
            return False
    return (payload.get("large_run_complete") is True
            and payload["input_post_count"] == payload["completed_count"] == payload["flushed_count"]
            and payload["failed_count"] == payload["pending_count"] == 0)


def _official_output(payload: dict[str, Any], root: Path, manifest: Path, path: Path) -> Path | None:
    if not _complete(payload) or direct_path(manifest, root) is None or not manifest.is_file():
        return None
    output = manifest.with_name("results.json")
    duplicate = manifest.with_name("results_manifest.json")
    if path.name != output.name or duplicate.exists() or _linked(duplicate):
        return None
    target = direct_path(output, root)
    if target is None or not target.is_file():
        return None
    candidates = [path] if path.is_absolute() else [root / path]
    if not path.is_absolute() and path.parts[0] == "out" and root.name == "out":
        candidates.append(root.parent / path)
    matches = []
    for candidate in candidates:
        safe = direct_path(candidate, root)
        if safe is None:
            return None
        if safe.exists():
            matches.append(safe)
    return target if matches == [target] else None


def _unique_keys(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate JSON field")
    return data


def read_object(path: Path, root: Path) -> dict[str, Any] | None:
    safe = direct_path(path, root)
    if safe is None:
        return None
    try:
        stat = safe.stat()
        if stat.st_size > MANIFEST_LIMIT:
            return None
        if not safe.is_file():
            return None
        with safe.open("rb") as stream:
            raw = stream.read(min(stat.st_size + 1, MANIFEST_LIMIT))
        if len(raw) != stat.st_size:
            return None
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys if _official_manifest(path) else None)
        after = safe.stat()
        if (after.st_mtime_ns, after.st_size) != (stat.st_mtime_ns, stat.st_size):
            raise ValueError("result changed while reading; retry after the writer finishes")
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, UnicodeError, RecursionError):
        return None


def manifest_output(payload: dict[str, Any], root: Path, manifest: Path | None = None) -> Path | None:
    name = payload.get("output_file")
    if not isinstance(name, str) or not name.strip():
        return None
    path = Path(name)
    if ".." in path.parts or (path.anchor and not path.is_absolute()):
        return None
    if manifest is not None and _official_manifest(manifest):
        return _official_output(payload, root, manifest, path)
    safe = direct_path(path if path.is_absolute() else root / path, root)
    # 과거 CLI는 저장소 기준의 out/... 경로를 기록했다. 해당 메타데이터 파일과
    # 정확히 일치할 때만 허용하며 out 기준으로 같은 이름의 파일이 있으면 선택하지 않는다.
    if (not path.is_absolute() and path.parts and path.parts[0] == "out"
            and root.resolve().name == "out" and manifest is not None):
        compatibility = direct_path(root.resolve().parent / path, root)
        safe_manifest = inside(manifest, root)
        if (compatibility is not None and safe is not None and safe != compatibility
                and safe.exists() and compatibility.exists()):
            return None
        if (compatibility is not None and safe_manifest == compatibility.with_name(
                f"{compatibility.stem}_manifest.json")):
            if safe is None or (safe != compatibility and safe.exists()):
                return None
            safe = compatibility
    if safe is None or safe.suffix.lower() != ".json" or official_result(safe):
        return None
    if safe.stem.endswith(("_manifest", "_pending_snapshot", "_checkpoint")):
        return None
    return safe


def manifest_target(payload: dict[str, Any], root: Path, manifest: Path) -> Path | None:
    output = manifest_output(payload, root, manifest)
    if output is None:
        return None
    safe_manifest = direct_path(manifest, root)
    if safe_manifest == _sidecar(output):
        return output
    # expert_main의 실제 subset sidecar는 output_file을 주 결과로 유지한다.
    subset_name = payload.get("completed_subset_json")
    if isinstance(subset_name, str) and subset_name:
        subset = Path(subset_name)
        subset = direct_path(subset if subset.is_absolute() else root / subset, root)
        if (subset is not None and subset.suffix.lower() == ".json"
                and subset.parent == output.parent and subset.stem == f"{output.stem}_completed_subset"
                and safe_manifest == subset.with_name(f"{subset.stem}_manifest.json")):
            return subset
    return None


def summary(payload: dict[str, Any]) -> dict[str, Any]:
    return {key: payload[key] for key in MANIFEST_KEYS if key in payload}


def row_meta(item: dict[str, Any]) -> dict[str, Any]:
    meta = item.get("run_meta")
    return {key: meta[key] for key in ROW_META_KEYS if key in meta} if isinstance(meta, dict) else {}


def _text(value: Any) -> str | None:
    if isinstance(value, str):
        value = value.strip()
        if value and value.isprintable():
            return value
    return None


def _source_link(item: dict[str, Any]) -> tuple[str | None, str | None]:
    gallery = _text(item.get("gallery_id"))
    url = _text(item.get("url"))
    if not url or re.search(r'[\s\\<>"\x00-\x1f]', url):
        return None, gallery
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
            return None, gallery
        # 포트가 숫자가 아니거나 허용 범위를 벗어나면 ValueError가 발생한다.
        _ = parts.port
    except ValueError:
        return None, gallery
    if not gallery:
        gallery = _text(parse_qs(parts.query).get("id", [None])[0])
    return url, gallery


def _valid_source_id(value: Any) -> bool:
    # 문자열은 앞자리 0을 보존하되, 전부 0이거나 ASCII 숫자가 아니면 거절한다.
    if type(value) is int:
        return value > 0
    return isinstance(value, str) and re.fullmatch(r"0*[1-9][0-9]*", value) is not None


def _saved_count(row: dict[str, Any], key: str) -> int | None:
    count = row.get(key)
    return count if type(count) is int and count >= 0 else None


def _comment_count(item: dict[str, Any], fallback: dict[str, Any]) -> int | None:
    comments = item.get("comments")
    count = _saved_count(item, "comment_count")
    if isinstance(comments, list):
        count = max(len(comments), count or 0)
    if count is None:
        return _saved_count(fallback, "comment_count")
    # 구형 이벤트·스냅샷은 미리보기 길이만 보낸다. 이미 아는 전체 건수를 줄이지 않는다.
    if count == COMMENT_PREVIEW_LIMIT:
        return max(count, _saved_count(fallback, "comment_count") or 0)
    return count


def _image_count(item: dict[str, Any], fallback: dict[str, Any]) -> int:
    images = item.get("image_urls")
    blocks = item.get("content_blocks")
    if not isinstance(images, list) and not isinstance(blocks, list):
        count = _saved_count(item, "image_count")
        return count if count is not None else _saved_count(fallback, "image_count") or 0

    urls = set()
    anonymous = 0
    if isinstance(blocks, list):
        for block in blocks:
            if not isinstance(block, dict) or block.get("type") != "image":
                continue
            url = _text(block.get("url") or block.get("image_url") or block.get("src"))
            if url:
                urls.add(url)
            else:
                anonymous += 1
    # URL 없는 블록은 별도 URL 목록과 같은 이미지일 수 있으므로 최소 확인 수만 보장한다.
    block_count = len(urls) + anonymous
    if isinstance(images, list):
        urls.update(url for image in images if (url := _text(image)))
    return max(block_count, len(urls))


def post_metadata(item: dict[str, Any], fallback: dict[str, Any] | None = None) -> dict[str, Any]:
    """원글과 이벤트·스냅샷 요약에서 목록과 상세에 공통으로 쓰는 값만 추린다."""
    fallback = fallback or {}
    pid = item.get("post_id")
    valid_pid = _valid_source_id(pid)
    saved_pid = fallback.get("post_id", pid)
    if type(saved_pid) is not type(pid) or saved_pid != pid:
        fallback = {}
    url, gallery = _source_link(item)
    if valid_pid and fallback:
        saved_url, saved_gallery = _source_link(fallback)
        if gallery and saved_gallery and gallery != saved_gallery:
            fallback = {}
        elif not gallery or gallery == saved_gallery:
            url = url or saved_url
            gallery = gallery or saved_gallery
    if not url and gallery and valid_pid:
        query = urlencode({"id": gallery, "no": pid})
        url = f"https://gall.dcinside.com/mgallery/board/view/?{query}"

    result = item.get("analysis_result")
    analysis = result.get("analysis") if isinstance(result, dict) else item.get("analysis")
    analysis = analysis if isinstance(analysis, dict) else {}
    if "community_augmentation" in analysis or "community_augmentation" in item:
        aug = analysis.get("community_augmentation", item.get("community_augmentation"))
        has_aug = isinstance(aug, dict) and bool(aug)
        source = _text(aug.get("augmentation_source")) if has_aug else None
    else:
        # 이벤트가 이미 요약된 경우 증강 본문 없이 출처와 유무만 전달된다.
        saved = item if "has_augmentation" in item or "augmentation_source" in item else fallback
        source = _text(saved.get("augmentation_source"))
        has_aug = saved.get("has_augmentation", bool(source)) is True
    return {
        "url": url,
        "gallery_id": gallery,
        "comment_count": _comment_count(item, fallback),
        "image_count": _image_count(item, fallback),
        "has_augmentation": has_aug,
        "augmentation_source": source if has_aug else None,
    }


def _row_bindings(meta: dict[str, Any], key: str) -> set[str]:
    values = {str(meta[key])} if meta.get(key) else set()
    for name in ("decision_call_ledger", "decision_call_attempt_receipt", "decision_cost_trace"):
        value = meta.get(name)
        if isinstance(value, dict):
            if value.get(key):
                values.add(str(value[key]))
            row = value.get("row")
            row_key = "attempt_run_id" if key == "run_id" else key
            if isinstance(row, dict) and row.get(row_key):
                values.add(str(row[row_key]))
    # 저장된 새 SHADOW 기록의 좌표도 따로 비교한다. 참조 artifact 파일은 읽지 않는다.
    for name in ("candidate_calibration_shadow", "candidate_reranker_capture",
                 "candidate_reranker_inference", "candidate_inference_capture",
                 "candidate_reranker_semantics", "candidate_reranker_semantics_capture"):
        value = meta.get(name)
        if isinstance(value, dict):
            if value.get(key):
                values.add(str(value[key]))
            binding = value.get("binding")
            if isinstance(binding, dict) and binding.get(key):
                values.add(str(binding[key]))
    return values


def bound_manifest(output: Path, root: Path, *, item: dict[str, Any] | None = None,
                   manifest_path: Path | None = None, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """행 기록과 종료 기록을 섞지 않고 출처·연결 상태를 따로 반환한다."""
    path = manifest_path or _sidecar(output)
    payload = payload if payload is not None else read_object(path, root)
    if payload is None:
        return {"binding_status": "MISSING", "reason_codes": ["MANIFEST_MISSING_OR_INVALID"], "summary": {}}
    safe_output = direct_path(output, root)
    if safe_output is None or manifest_target(payload, root, path) != safe_output:
        return {"binding_status": "MISMATCH", "reason_codes": ["MANIFEST_OUTPUT_MISMATCH"], "summary": {}}
    kind = "COMPLETED_SUBSET" if safe_output != manifest_output(payload, root, path) else "RESULT"
    return _row_binding(payload, item, kind)


def _row_binding(payload, item, artifact_kind):
    reasons: list[str] = []
    missing: list[str] = []
    if item is not None:
        meta = row_meta(item)
        for name, row_values, run_value in (
            ("RUN_ID", _row_bindings(meta, "run_id"), payload.get("run_id")),
            ("PUBLICATION_SCOPE", _row_bindings(meta, "publication_scope_id"), payload.get("publication_scope_id")),
        ):
            if len(row_values) > 1:
                reasons.append(f"{name}_ROW_CONFLICT")
            elif row_values and run_value:
                if row_values != {str(run_value)}:
                    reasons.append(f"{name}_MISMATCH")
            else:
                missing.append(f"{name}_NOT_RECORDED")
    if reasons:
        return {"binding_status": "MISMATCH", "reason_codes": reasons, "summary": {}}
    # 읽는 대상이 원본 result인지 명시된 completed subset인지 구별한다.
    # terminal 확정은 저장 마감이며 전체 행의 성공/실패 판정이 아니다.
    return {"binding_status": "PARTIAL" if missing else "BOUND", "reason_codes": missing,
            "artifact_kind": artifact_kind, "summary": summary(payload)}


def bound_manifest_rows(output: Path, root: Path, items: list[dict[str, Any]],
                        manifest_path: Path | None = None) -> dict[str, Any]:
    """결과 파일과 sidecar manifest의 연결을 행 단위로 확인한다.

    manifest가 없거나 결과와 맞지 않으면 그 상태(MISSING/MISMATCH)를 그대로 돌려주고, 어떤 행이라도
    MISMATCH면 즉시 MISMATCH다. 행마다 빠진 필드는 모아 PARTIAL로 표시하며, 과거 결과에 기록되지
    않은 값을 추정해 채우지 않는다. BOUND는 저장 자료가 서로 연결됐다는 뜻이지 품질 승인이 아니다.
    """
    path = manifest_path or _sidecar(output)
    payload = read_object(path, root)
    binding = bound_manifest(output, root, manifest_path=path, payload=payload)
    if binding["binding_status"] in ("MISSING", "MISMATCH"):
        return binding
    missing = set()
    for item in items:
        nested = item.get("result")
        item = nested if isinstance(nested, dict) else item
        checked = _row_binding(payload, item, binding["artifact_kind"])
        if checked["binding_status"] == "MISMATCH":
            return checked
        missing.update(checked["reason_codes"])
    if missing:
        binding["binding_status"] = "PARTIAL"
        binding["reason_codes"] = sorted(missing)
    return binding


@dataclass
class RunRecord:
    path: Path
    manifest: Path | None
    payload: dict[str, Any]
    public: dict[str, Any]
    oversized: bool = False

    def row_binding(self, item):
        # 선택한 기록은 이미 전체 결과와 다시 대조했다.
        return _row_binding(self.payload, item, self.public["artifact_kind"])


def history_checkpoint_path(record: RunRecord, root: Path) -> Path | None:
    """일반 대형 결과에만 같은 이름의 체크포인트를 허용한다."""
    if official_result(record.path) or record.path.stat().st_size <= RESULT_LIMIT:
        return None
    if record.manifest != _sidecar(record.path) or record.public["artifact_kind"] != "RESULT":
        raise ValueError("missing result sidecar")
    payload = read_object(record.manifest, root)
    if payload is None or payload != record.payload:
        raise ValueError("result manifest changed")
    binding = bound_manifest(record.path, root, manifest_path=record.manifest, payload=payload)
    scope = payload.get("publication_scope_id")
    if (binding["binding_status"] != "BOUND" or binding["artifact_kind"] != "RESULT"
            or not record.public["run_id"] or record.public["run_id"] != payload.get("run_id")
            or not isinstance(scope, str) or not scope.strip()):
        raise ValueError("invalid checkpoint binding")
    path = record.path.with_name(f"{record.path.stem}_checkpoint.jsonl")
    if direct_path(path, root) != path or not path.is_file():
        raise ValueError("missing checkpoint")
    if "checkpoint_jsonl" in payload:
        name = payload["checkpoint_jsonl"]
        if not isinstance(name, str) or not name:
            raise ValueError("invalid checkpoint path")
        candidate = Path(name)
        if candidate.anchor and not candidate.is_absolute():
            raise ValueError("invalid checkpoint path")
        if not candidate.is_absolute():
            base = root.parent if root.name == "out" and candidate.parts[:1] == ("out",) else root
            candidate = base / candidate
        if direct_path(candidate, root) != path:
            raise ValueError("checkpoint path mismatch")
    return path


def _started(value):
    if type(value) in (int, float) and value > 0:
        try:
            return datetime.fromtimestamp(value)
        except (OSError, ValueError, OverflowError):
            pass
    return None


def _order(record: RunRecord):
    run_id = record.public["run_id"] or ""
    if official_result(record.path):
        started = _started(record.payload.get("started_at"))
        return (started.timestamp() if started else record.public["modified_at"], run_id)
    try:
        return (datetime.strptime(run_id[:15], "%Y%m%d_%H%M%S").timestamp(), run_id)
    except (ValueError, OSError, OverflowError):
        return (0, run_id)


class RunIndex:
    """저장된 실행 결과를 읽기 전용으로 찾는 제한된 인덱스.

    탐색 항목 수·깊이·manifest 수와 JSON 크기에 상한을 두고 URL에서 파일 경로를 받지 않는다.
    일반 탐색 결과(``_records``)는 TTL 동안 캐시한다. 이와 별도로 실제 current로 확인한 출력
    좌표를 최대 ``RECENT_CURRENT_LIMIT``(24)개 서버 메모리에 보존해, 탐색 상한 밖의 직전 실행도
    고를 수 있게 한다. 보존 좌표는 조회 때마다 경계·symlink·sidecar·run_id를 다시 확인하며
    서버를 재시작하면 비워진다.
    """

    def __init__(self, root: Path | None = None, *, ttl: float = 30.0, max_entries: int = 50000,
                 max_manifests: int = 2000, max_depth: int = 12):
        self.default_root = root
        self.ttl = ttl
        self.max_entries = max_entries
        self.max_manifests = max_manifests
        self.max_depth = max_depth
        self._lock = threading.RLock()
        self._root: Path | None = None
        self._expires = 0.0
        self._records: dict[str, RunRecord] = {}
        # 현재 실행으로 실제 확인한 경로/실행 ID만 제한적으로 기억한다.
        # payload를 기준값으로 캐시하지 않고 records()마다 sidecar를 다시 읽는다.
        self._recent_current: OrderedDict[str, tuple[Path, str]] = OrderedDict()
        self._result_cache: OrderedDict[tuple[str, int, int, str | None], list[dict[str, Any]]] = OrderedDict()
        self.truncated = False

    def load_result(self, path: Path, root: Path, *, record: RunRecord | None = None) -> list[dict[str, Any]]:
        safe = direct_path(path, root)
        if safe is None:
            raise ValueError("result is outside the configured output directory")
        expected = None
        if official_result(safe):
            manifest = _sidecar(safe)
            payload = read_object(manifest, root)
            if (payload is None or manifest_target(payload, root, manifest) != safe
                    or (record is not None and (record.path != safe or payload != record.payload))):
                raise ValueError("official result binding changed")
            expected = payload["results_sha256"]
        stat = safe.stat()
        if stat.st_size > RESULT_LIMIT:
            raise ValueError("result exceeds dashboard read limit")
        key = (str(safe), stat.st_mtime_ns, stat.st_size, expected)
        with self._lock:
            cached = self._result_cache.get(key)
            if cached is not None:
                self._result_cache.move_to_end(key)
                if expected is None:
                    return cached
        # 수정 시각은 복원할 수 있으므로 공식 캐시가 일치해도 파일 내용을 다시 확인한다.
        with safe.open("rb") as stream:
            raw = stream.read(min(stat.st_size + 1, RESULT_LIMIT))
        if len(raw) != stat.st_size or (expected and hashlib.sha256(raw).hexdigest() != expected):
            raise ValueError("result digest or size mismatch")
        data = cached if cached is not None else json.loads(
            raw.decode("utf-8"), object_pairs_hook=_unique_keys if expected else None)
        after = safe.stat()
        if (after.st_mtime_ns, after.st_size) != (stat.st_mtime_ns, stat.st_size):
            raise ValueError("result changed while reading; retry after the writer finishes")
        if expected and (direct_path(path, root) != safe or read_object(manifest, root) != payload
                         or manifest_target(payload, root, manifest) != safe
                         or not isinstance(data, list) or len(data) != payload["completed_count"]):
            raise ValueError("result count or binding mismatch")
        if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
            raise ValueError("top-level JSON must be an array of objects")
        # 큰 결과는 요청할 때만 읽으며 상주 캐시 총 원본 크기도 제한한다.
        if stat.st_size <= 16 * 1024 * 1024:
            with self._lock:
                for old in list(self._result_cache):
                    if old[0] == key[0]:
                        del self._result_cache[old]
                self._result_cache[key] = data
                while len(self._result_cache) > 4 or sum(k[2] for k in self._result_cache) > 32 * 1024 * 1024:
                    self._result_cache.popitem(last=False)
        return data

    def _paths(self, root: Path):
        # 깊은 ledger/frame 디렉터리 때문에 얕은 실행 sidecar 탐색이 밀리지 않게 한다.
        pending = deque([(root, 0)])
        seen = 0
        manifests = 0
        self.truncated = False
        while pending:
            parent, depth = pending.popleft()
            children = []
            try:
                with os.scandir(parent) as entries:
                    for entry in entries:
                        seen += 1
                        if seen > self.max_entries:
                            self.truncated = True
                            return
                        if entry.is_symlink() or (hasattr(entry, "is_junction") and entry.is_junction()):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if inside(Path(entry.path), root) is None:
                                continue
                            # 기본 URL fetch 캐시는 실행 저장소가 아니다. 루트 직계 namespace만 제외한다.
                            # 디렉터리 항목 자체는 기존 예산에 세되 그 하위 캐시 파일은 열거하지 않는다.
                            if depth == 0 and entry.name == "url_fetch_cache":
                                continue
                            if entry.name in PRUNED:
                                if entry.name == "frames":
                                    self.truncated = True
                                continue
                            if depth < self.max_depth:
                                child = Path(entry.path)
                                if depth > 2:
                                    pending.append((child, depth + 1))
                                    continue
                                try:
                                    modified = entry.stat(follow_symlinks=False).st_mtime_ns
                                except OSError:
                                    modified = float("-inf")
                                children.append((modified, entry.name, child))
                            else:
                                self.truncated = True
                        elif entry.is_file(follow_symlinks=False):
                            if depth == 0 and FINAL_RESULT.fullmatch(entry.name):
                                yield Path(entry.path), False
                            elif (entry.name.endswith("_manifest.json")
                                  or (entry.name == "manifest.json" and parent.name == "run_root")):
                                manifests += 1
                                if manifests > self.max_manifests:
                                    self.truncated = True
                                    return
                                yield Path(entry.path), True
            except OSError:
                continue
            priority = []
            for _, _, child in sorted(children, reverse=True):
                queue = priority if OFFICIAL_PATH.fullmatch(child.relative_to(root).as_posix()) else pending
                queue.append((child, depth + 1))
            pending.extendleft(reversed(priority))

    def _record(self, path: Path, manifest: Path | None, payload: dict[str, Any], root: Path) -> RunRecord | None:
        safe = direct_path(path, root)
        if safe is None:
            return None
        try:
            stat = safe.stat()
            if not safe.is_file() or (official_result(safe) and stat.st_size > RESULT_LIMIT):
                return None
            # 배열 여부는 고정 크기만 읽는다. 전체 파싱은 선택한 실행에 한정한다.
            with safe.open("r", encoding="utf-8") as stream:
                if not stream.read(256).lstrip().startswith("["):
                    return None
        except (OSError, UnicodeError):
            return None
        rel = safe.relative_to(root).as_posix()
        match = FINAL_RESULT.fullmatch(safe.name)
        run_id = payload.get("run_id") or (match.group(1) if match else None)
        if not official_result(safe):
            run_id = run_id if isinstance(run_id, str) and RUN_ID.fullmatch(run_id) else None
        key = "run_" + hashlib.sha256(f"{rel}\0{run_id or ''}".encode()).hexdigest()[:32]
        is_subset = safe.stem.endswith("_completed_subset") and payload.get("completed_subset_json")
        count = payload.get("completed_subset_count" if is_subset else "completed_count")
        count_source = "manifest" if isinstance(count, int) and not isinstance(count, bool) and count >= 0 else "unknown"
        if count_source == "unknown":
            count = None
            # 기존 최상위 소형 파일 건수는 호환 제공하되 파일 캐시를 재사용한다.
            if manifest is None and stat.st_size <= 16 * 1024 * 1024:
                try:
                    count = len(self.load_result(safe, root))
                    count_source = "result"
                except (OSError, ValueError, UnicodeError):
                    return None
        finalized = payload.get("terminal_artifacts_finalized")
        state = "FINAL" if finalized is True else "PARTIAL" if finalized is False else "UNKNOWN"
        if is_subset or payload.get("completed_subset_only") is True:
            state = "PARTIAL"
        mode = payload.get("publication_execution_mode") or payload.get("execution_mode")
        mode = mode if isinstance(mode, str) and mode.strip() else "UNKNOWN"
        public = {
            "run_key": key, "filename": safe.name, "relative_path": rel, "run_id": run_id,
            "timestamp": None, "size_kb": round(stat.st_size / 1024, 1), "post_count": count,
            "post_count_source": count_source, "completion_status": state,
            "artifact_kind": "COMPLETED_SUBSET" if is_subset else "RESULT",
            "execution_mode": mode,
            "log_file": None, "manifest_summary": summary(payload),
            "modified_at": stat.st_mtime,
        }
        if official_result(safe):
            started = _started(payload.get("started_at"))
            public["timestamp"] = started.strftime("%Y-%m-%d %H:%M:%S") if started else None
            public["result_format"] = "single_exposure"
        return RunRecord(safe, manifest, payload, public, oversized=stat.st_size > RESULT_LIMIT)

    def _current_record(self, output: Path | None, root: Path) -> RunRecord | None:
        """탐색 상한과 별개로 현재 실행 한 건의 유효한 sidecar만 읽는다."""
        safe = direct_path(output, root) if output is not None else None
        if safe is None or safe.suffix.lower() != ".json":
            return None
        manifest = _sidecar(safe)
        payload = read_object(manifest, root)
        if payload is None or manifest_target(payload, root, manifest) != safe:
            return None
        return self._record(safe, manifest, payload, root)

    def _retained_current_record(self, output: Path, run_id: str, root: Path) -> RunRecord | None:
        """이전에 확인한 현재 실행 경로도 매번 경계, 링크, 메타데이터 파일과 실행 ID를 다시 확인한다."""
        record = self._current_record(output, root)
        if record is None or record.public["run_id"] != run_id:
            return None
        return record

    def records(self, root: Path | None = None, *, current_output: Path | None = None) -> dict[str, RunRecord]:
        root = root or self.default_root
        if root is None:
            raise ValueError("output directory required")
        root = root.resolve()
        with self._lock:
            if root != self._root:
                self._recent_current.clear()
                self._result_cache.clear()
            if root == self._root and time.monotonic() < self._expires:
                records = dict(self._records)
                for key, record in self._records.items():
                    if official_result(record.path):
                        fresh = self._current_record(record.path, root)
                        if fresh is None or fresh.public["run_key"] != key:
                            records.pop(key)
                        else:
                            records[key] = fresh
            else:
                by_path: dict[Path, RunRecord] = {}
                for path, is_manifest in self._paths(root):
                    payload = read_object(path, root) if is_manifest else {}
                    if payload is None:
                        continue
                    output = manifest_target(payload, root, path) if is_manifest else path
                    if output is None:
                        continue
                    record = self._record(output, path if is_manifest else None, payload, root)
                    if record and (record.path not in by_path or record.manifest is not None):
                        by_path[record.path] = record
                self._records = {r.public["run_key"]: r for r in sorted(by_path.values(), key=_order, reverse=True)}
                self._root, self._expires = root, time.monotonic() + self.ttl
                records = dict(self._records)
            # 일반 탐색 캐시와 별개로 최근 current 좌표만 보존한다.
            # 현재 실행이 바뀌어도 탐색 상한 밖의 직전 실행을 선택할 수 있다.
            current = self._current_record(current_output, root)
            if current is not None and current.public["run_id"] is not None:
                # 심볼릭 링크로 접근한 별도 경로에는 보존 권한을 추가하지 않는다.
                if current_output is not None and current_output.absolute() == current.path:
                    fresh = self._retained_current_record(current.path, current.public["run_id"], root)
                    if fresh is not None:
                        for key, (output, _) in list(self._recent_current.items()):
                            if output == fresh.path:
                                del self._recent_current[key]
                        self._recent_current[fresh.public["run_key"]] = (fresh.path, fresh.public["run_id"])
                        while len(self._recent_current) > RECENT_CURRENT_LIMIT:
                            self._recent_current.popitem(last=False)
            for key, (output, run_id) in list(self._recent_current.items()):
                retained = self._retained_current_record(output, run_id, root)
                if retained is None or retained.public["run_key"] != key:
                    del self._recent_current[key]
                    records.pop(key, None)
                    continue
                records = {k: record for k, record in records.items() if record.path != retained.path}
                records[key] = retained
            if current is not None:
                records = {key: record for key, record in records.items() if record.path != current.path}
                records[current.public["run_key"]] = current
            return dict(sorted(records.items(), key=lambda pair: _order(pair[1]), reverse=True))

    def resolve(self, name: str, root: Path, *, current_output: Path | None = None) -> RunRecord | None:
        if RUN_KEY.fullmatch(name):
            # 최근 current의 정확한 키는 만료된 전체 탐색보다 먼저 확인한다.
            # 이 경로도 파일/manifest/run_id를 다시 읽으며 무효 좌표는
            # 일반 탐색으로 재허용하지 않고 즉시 실패시킨다.
            resolved_root = root.resolve()
            with self._lock:
                retained = self._recent_current.get(name) if resolved_root == self._root else None
                if retained is not None:
                    record = self._retained_current_record(retained[0], retained[1], resolved_root)
                    if record is None or record.public["run_key"] != name:
                        self._recent_current.pop(name, None)
                        self._records.pop(name, None)
                        return None
                else:
                    cached = self._records.get(name) if resolved_root == self._root else None
                    # 대형 이력의 페이지·상세마다 무관한 공식 실행 전체를 재탐색하지 않는다.
                    # 아래 공통 경로에서 선택한 파일과 sidecar는 반드시 다시 확인한다.
                    if (cached and cached.oversized and cached.manifest and not official_result(cached.path)
                            and time.monotonic() < self._expires):
                        record = cached
                    else:
                        record = self.records(resolved_root, current_output=current_output).get(name)
            if record is None:
                return None
        elif FINAL_RESULT.fullmatch(name):
            path = direct_path(root / name, root)
            if path is None:
                return None
            manifest = _sidecar(path)
            payload = read_object(manifest, root)
            if payload is not None and manifest_target(payload, root, manifest) != path:
                return None
            record = self._record(path, manifest if payload is not None else None, payload or {}, root.resolve())
        else:
            return None
        if record is None or direct_path(record.path, root) != record.path:
            return None
        if record.manifest is not None:
            payload = read_object(record.manifest, root)
            if payload is None or manifest_target(payload, root, record.manifest) != record.path:
                return None
            if payload.get("run_id") != record.payload.get("run_id"):
                return None
            record = self._record(record.path, record.manifest, payload, root.resolve())
        return record
