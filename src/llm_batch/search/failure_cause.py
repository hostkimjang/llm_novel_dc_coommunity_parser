"""검색 실패·저하의 원인을 짧은 문자열로 요약한다.

bridge 응답 메타와 검색 호출 예외에서 원인을 꺼내 파이프라인 작업자 로그와 글별
``search_health.failure_causes``에 남긴다. 같은 검색의 bridge 기록
(``[mcp-bridge] search_diagnostic``)은 ``search_request_id``로, browser-search 근거 파일은
``evidence_id``로 찾아간다.
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping

SEARCH_REQUEST_ID_HEADER = "X-Search-Request-Id"
FAILURE_CAUSE_LIMIT_PER_POST = 5

_HEADLESS_DIAGNOSTIC_KEYS = ("provider", "outcome", "stage", "evidence_id", "http_status")
_FAILURE_FLAGS = ("degraded", "possible_throttle", "blocked", "malformed_response")


def _clip(value: Any, limit: int) -> str:
    return " ".join(str("" if value is None else value).split())[:limit]


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _entries(value: Any) -> List[Any]:
    if isinstance(value, (list, tuple)):
        return list(value)
    if value in (None, "") or (isinstance(value, Mapping) and not value):
        return []
    return [value]


def _format_entry(item: Any) -> str:
    if isinstance(item, (list, tuple)):
        return ": ".join(part for part in (_clip(value, 80) for value in item) if part)
    if isinstance(item, Mapping):
        return ", ".join(f"{key}={_clip(value, 60)}" for key, value in item.items() if _clip(value, 60))
    return _clip(item, 120)


def compact_headless_diagnostics(value: Any, limit: int = 6) -> List[Dict[str, Any]]:
    """browser-search 판정 목록에서 원인 추적에 필요한 필드만 남긴다."""
    compact: List[Dict[str, Any]] = []
    for item in _entries(value)[:limit]:
        if not isinstance(item, Mapping):
            continue
        row = {key: item.get(key) for key in _HEADLESS_DIAGNOSTIC_KEYS if item.get(key) not in (None, "")}
        if row:
            compact.append(row)
    return compact


def search_exception_detail(exc: BaseException) -> Dict[str, Any]:
    """검색 호출 예외에서 종류, 메시지, 요청 주소, HTTP 상태, 응답 본문 앞부분, 검색 ID를 꺼낸다."""
    detail: Dict[str, Any] = {"type": type(exc).__name__}
    message = _clip(exc, 300)
    if message:
        detail["message"] = message
    try:
        # httpx 예외는 요청 정보가 없으면 request 속성에서 RuntimeError를 낸다.
        detail["url"] = _clip(exc.request.url, 200)  # type: ignore[attr-defined]
    except Exception:
        pass
    response = getattr(exc, "response", None)
    if response is None:
        return detail
    try:
        detail["http_status"] = int(response.status_code)
    except Exception:
        pass
    try:
        head = _clip(response.text, 200)
        if head:
            detail["response_head"] = head
    except Exception:
        pass
    try:
        request_id = _clip(response.headers.get(SEARCH_REQUEST_ID_HEADER), 64)
        if request_id:
            detail["search_request_id"] = request_id
    except Exception:
        pass
    return detail


def summarize_search_failure(meta: Any, limit: int = 240) -> str:
    """검색 메타의 실패·저하 원인을 ``a | b`` 형식 한 줄로 요약한다. 원인 정보가 없으면 빈 문자열이다."""
    if not isinstance(meta, Mapping):
        return ""
    parts: List[str] = []
    detail = meta.get("error_detail")
    detail = detail if isinstance(detail, Mapping) else {}
    error_type = _clip(meta.get("error_type") or detail.get("type"), 60)
    error = _clip(meta.get("error"), 140)
    if error_type or error:
        text = ": ".join(part for part in (error_type, error) if part)
        if detail.get("http_status"):
            text += f" (http {detail['http_status']})"
        if detail.get("response_head"):
            text += f" body={_clip(detail['response_head'], 100)}"
        parts.append(f"error={text}")
    for key, label in (
        ("engine_errors", "engines"),
        ("unresponsive_engines", "unresponsive"),
        ("direct_search_errors", "direct"),
    ):
        items = [entry for entry in (_format_entry(item) for item in _entries(meta.get(key))[:2]) if entry]
        if items:
            parts.append(f"{label}=" + "; ".join(items))
    headless_error = _clip(meta.get("headless_error"), 120)
    evidence = [
        str(item["evidence_id"])
        for item in compact_headless_diagnostics(meta.get("headless_diagnostics"))
        if item.get("evidence_id")
    ]
    if headless_error or evidence or meta.get("headless_blocked"):
        text = headless_error or ("blocked" if meta.get("headless_blocked") else "")
        if evidence:
            text = (text + " " if text else "") + "evidence=" + ",".join(evidence[:2])
        parts.append(f"headless={text}")
    reasons = meta.get("lang_filter_reasons")
    if isinstance(reasons, Mapping) and reasons:
        ranked = sorted(reasons.items(), key=lambda item: -_as_int(item[1]))[:3]
        parts.append("filtered=" + ",".join(f"{_clip(name, 40)}:{_as_int(count)}" for name, count in ranked))
    if not parts:
        flags = [name for name in _FAILURE_FLAGS if meta.get(name)]
        if flags:
            parts.append("flags=" + ",".join(flags))
    return _clip(" | ".join(parts), limit)


def describe_failed_search(query: Any, purpose: Any, meta: Any, limit: int = 300) -> str:
    """실패·저하로 끝난 검색이면 글별 기록에 남길 한 줄을, 아니면 빈 문자열을 돌려준다.

    캐시 결과와, 직전 실패를 반복하지 않으려 막은 호출(suppressed_degraded_zero)은 새 실패가 아니므로 뺀다.
    """
    if not isinstance(meta, Mapping) or meta.get("from_cache") or meta.get("suppressed_degraded_zero"):
        return ""
    status = str(meta.get("error_status") or "").strip().upper()
    if status != "ERROR" and not any(meta.get(name) for name in (*_FAILURE_FLAGS, "error")):
        return ""
    cause = summarize_search_failure(meta) or "no cause in search response"
    request_id = _clip(meta.get("search_request_id"), 64) or "-"
    return _clip(f"'{_clip(query, 60)}' [{_clip(purpose, 40) or '-'}] id={request_id} {cause}", limit)
