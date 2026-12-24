from __future__ import annotations

import os
import json
import sys
import time
import random
import threading
import re
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit, urlunsplit

import httpx

from .failure_cause import SEARCH_REQUEST_ID_HEADER


_FETCH_CONTEXT: ContextVar[tuple[str, str]] = ContextVar("mcp_fetch_trace", default=("", ""))


def fetch_trace_id(value: Optional[str]) -> str:
    """Bound identifiers to a single ASCII token for headers and structured logs."""
    return re.sub(r"[^A-Za-z0-9_.:@-]", "_", str(value or "").strip()[:128])


@contextmanager
def mcp_fetch_trace_context(*, run_id: Optional[str] = None, post_id: Optional[str] = None):
    run, post = _FETCH_CONTEXT.get()
    token = _FETCH_CONTEXT.set((run if run_id is None else fetch_trace_id(run_id),
                                post if post_id is None else fetch_trace_id(post_id)))
    try:
        yield
    finally:
        _FETCH_CONTEXT.reset(token)


def get_mcp_fetch_trace_context() -> Dict[str, str]:
    return {k: v for k, v in zip(("run_id", "post_id"), _FETCH_CONTEXT.get()) if v}


_ENDPOINT_SELECT_LOCK = threading.Lock()
_ENDPOINT_SELECT_NEXT = 0
_CLIENT_ENDPOINT_BACKOFF_LOCK = threading.Lock()
_CLIENT_ENDPOINT_BACKOFF_UNTIL: Dict[str, float] = {}
_SEARCH_ENDPOINT_STATES_LOCK = threading.Lock()
_SEARCH_ENDPOINT_STATES: Dict[str, "_SearchEndpointState"] = {}


def _search_has_optional_engine_gap(response: Dict[str, Any]) -> bool:
    return bool(response.get("optional_unresponsive_engines")) or any(
        any(
            isinstance(entry, dict) and entry.get("reason") not in {"priority_reserve", "min_interval"}
            for entry in dispatch.get("optional_skipped") or []
        )
        for dispatch in response.get("search_dispatches") or []
        if isinstance(dispatch, dict)
    )


def _finish_character_age_shard_retry(
    primary: Dict[str, Any], primary_endpoint: str, alternate_endpoint: str,
    alternate: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    recovered = bool(
        alternate and isinstance(alternate.get("results"), list) and alternate["results"]
        and not _search_has_optional_engine_gap(alternate)
        and not any(alternate.get(key) for key in (
            "degraded", "possible_throttle", "error", "blocked", "malformed_response",
            "unresponsive_engines", "engine_errors",
        ))
    )
    selected = dict(alternate if recovered else primary)
    retry = {
        "primary_endpoint": primary_endpoint,
        "primary_request_id": primary.get("search_request_id"),
        "alternate_endpoint": alternate_endpoint,
        "alternate_request_id": (alternate or {}).get("search_request_id"),
        "recovered": recovered,
    }
    selected["character_age_shard_retry"] = retry
    selected["retry_count"] = int(selected.get("retry_count") or 0) + 1
    if recovered:
        selected["fallback_recovered"] = True
    print(f"[mcp_character_age_shard_retry] {json.dumps(retry, ensure_ascii=False)}", file=sys.stderr)
    return selected


class _SearchEndpointState:
    def __init__(self) -> None:
        self.condition = threading.Condition()
        self.active = 0


def _client_search_concurrency_limit() -> int:
    try:
        return max(1, min(int(os.getenv("MCP_CLIENT_SEARCH_CONCURRENCY", "2")), 64))
    except (TypeError, ValueError):
        return 2


@contextmanager
def _shared_search_request_slot(endpoint: str, query: str, purpose: str, attempt: int):
    """같은 프로세스의 client들이 endpoint별 HTTP 전송 상한을 공유한다."""
    key = _normalize_endpoint(endpoint)
    with _SEARCH_ENDPOINT_STATES_LOCK:
        state = _SEARCH_ENDPOINT_STATES.get(key)
        if state is None:
            state = _SearchEndpointState()
            _SEARCH_ENDPOINT_STATES[key] = state
    queued_at = time.monotonic()
    with state.condition:
        while True:
            limit = _client_search_concurrency_limit()
            if state.active < limit:
                break
            state.condition.wait()
        state.active += 1
        admission = {
            "schema_version": "mcp_search_admission_v1",
            "endpoint": key,
            "query": query,
            "purpose": purpose,
            "attempt": attempt + 1,
            "limit": limit,
            "active_at_start": state.active,
            "queue_wait_ms": round((time.monotonic() - queued_at) * 1000, 3),
            "http_status": None,
            "error_type": None,
        }
    started_at = time.monotonic()
    try:
        yield admission
    except BaseException as exc:
        admission["error_type"] = type(exc).__name__
        admission["error"] = " ".join(str(exc).split())[:200]
        raise
    finally:
        admission["http_elapsed_ms"] = round((time.monotonic() - started_at) * 1000, 3)
        with state.condition:
            state.active -= 1
            state.condition.notify_all()
        try:
            sys.stderr.write("[mcp_search_admission] " + json.dumps(admission, ensure_ascii=False) + "\n")
            sys.stderr.flush()
        except Exception:
            pass


def _note_search_response(admission: Dict[str, Any], response: Any) -> None:
    """bridge가 붙인 검색 ID와 오류 응답 본문 앞부분을 요청 기록에 남긴다."""
    try:
        request_id = str(response.headers.get(SEARCH_REQUEST_ID_HEADER) or "").strip()
        if request_id:
            admission["search_request_id"] = request_id[:64]
        status = admission.get("http_status")
        if isinstance(status, int) and status >= 400:
            admission["response_head"] = " ".join(str(response.text or "").split())[:200]
    except Exception:
        pass


def _parse_endpoints(raw: str) -> List[str]:
    endpoints: List[str] = []
    for part in (raw or "").split(","):
        endpoint = _normalize_endpoint(part)
        if endpoint and endpoint not in endpoints:
            endpoints.append(endpoint)
    return endpoints


def _normalize_endpoint(endpoint: str) -> str:
    raw = str(endpoint or "").strip().rstrip("/")
    if not raw:
        return ""
    normalize_localhost = os.getenv("MCP_NORMALIZE_LOCALHOST", "1").strip().lower() not in {"0", "false", "no", "off"}
    if not normalize_localhost:
        return raw
    try:
        parts = urlsplit(raw)
        if parts.hostname and parts.hostname.lower() == "localhost":
            netloc = "127.0.0.1"
            if parts.port:
                netloc = f"{netloc}:{parts.port}"
            return urlunsplit((parts.scheme or "http", netloc, parts.path, parts.query, parts.fragment)).rstrip("/")
    except Exception:
        pass
    return raw


def _select_endpoint(endpoints: List[str], strategy: str) -> str:
    global _ENDPOINT_SELECT_NEXT

    if not endpoints:
        return "http://127.0.0.1:3333"
    if len(endpoints) == 1:
        return endpoints[0]

    mode = (strategy or "round_robin").strip().lower()
    if mode == "random":
        return random.choice(endpoints)
    if mode == "first":
        return endpoints[0]

    with _ENDPOINT_SELECT_LOCK:
        idx = _ENDPOINT_SELECT_NEXT % len(endpoints)
        _ENDPOINT_SELECT_NEXT += 1
    return endpoints[idx]


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name, "1" if default else "0").strip().lower()
    return value in {"1", "true", "yes", "on"}


def _readyz_payload_ok(payload: Dict[str, Any]) -> bool:
    if not isinstance(payload, dict):
        return False
    if str(payload.get("status") or "").lower() != "ok":
        return False
    return bool(
        payload.get("searxng")
        or payload.get("headless_search")
        or payload.get("direct_search_fallback")
    )


def _client_endpoint_backoff_sec() -> float:
    try:
        return max(5.0, min(float(os.getenv("MCP_CLIENT_ENDPOINT_BACKOFF_SEC", "90")), 3600.0))
    except Exception:
        return 90.0


def _mark_client_endpoint_backoff(endpoint: str) -> None:
    if not endpoint:
        return
    with _CLIENT_ENDPOINT_BACKOFF_LOCK:
        _CLIENT_ENDPOINT_BACKOFF_UNTIL[endpoint] = time.time() + _client_endpoint_backoff_sec()


def _is_client_endpoint_backed_off(endpoint: str) -> bool:
    if not endpoint:
        return False
    with _CLIENT_ENDPOINT_BACKOFF_LOCK:
        return _CLIENT_ENDPOINT_BACKOFF_UNTIL.get(endpoint, 0.0) > time.time()


class MCPClient:
    def __init__(self, endpoint: Optional[str] = None, default_num_results: Optional[int] = None) -> None:
        # 다중 MCP shard가 있을 때는 클라이언트 생성 시 1개를 골라 고정한다.
        # 이렇게 하면 한 워커의 search/fetch가 같은 shard를 타고, 뒤의 WARP 번들도 유지된다.
        raw_endpoints = (
            endpoint
            if endpoint is not None
            else (os.getenv("MCP_ENDPOINTS", "").strip() or os.getenv("MCP_ENDPOINT", "http://127.0.0.1:3333"))
        )
        parsed_endpoints = _parse_endpoints(raw_endpoints)
        self.endpoint_failover = _env_bool("MCP_CLIENT_ENDPOINT_FAILOVER", True)
        if endpoint is not None and self.endpoint_failover:
            # expert_main은 워커별 기본 shard를 단일 endpoint로 넘긴다. 런 중 shard가 죽으면
            # 같은 워커가 전체 MCP_ENDPOINTS pool 안에서 살아있는 shard로 우회할 수 있게 둔다.
            fallback_pool = _parse_endpoints(os.getenv("MCP_ENDPOINTS", ""))
            merged: List[str] = []
            for item in parsed_endpoints + fallback_pool:
                if item and item not in merged:
                    merged.append(item)
            self.endpoints = merged or parsed_endpoints
        else:
            self.endpoints = parsed_endpoints
        self.endpoint_strategy = os.getenv("MCP_ENDPOINT_STRATEGY", "round_robin")
        if endpoint is not None and parsed_endpoints:
            self.endpoint = parsed_endpoints[0]
        else:
            self.endpoint = _select_endpoint(self.endpoints, self.endpoint_strategy)
        self.default_num_results = default_num_results or int(os.getenv("MCP_DEFAULT_NUM_RESULTS", "10"))
        try:
            self.search_timeout_sec = max(3.0, min(float(os.getenv("MCP_CLIENT_SEARCH_TIMEOUT_SEC", "20")), 120.0))
        except Exception:
            self.search_timeout_sec = 20.0
        try:
            self.search_max_retries = max(0, min(int(os.getenv("MCP_CLIENT_SEARCH_MAX_RETRIES", "0")), 5))
        except Exception:
            self.search_max_retries = 0
        try:
            self.max_endpoints_per_search = max(
                1, min(int(os.getenv("MCP_CLIENT_MAX_ENDPOINTS_PER_SEARCH", "4")), 64)
            )
        except Exception:
            self.max_endpoints_per_search = 4
        try:
            self.search_retry_backoff_ms = max(
                50, min(int(os.getenv("MCP_CLIENT_SEARCH_RETRY_BACKOFF_MS", "250")), 5000)
            )
        except Exception:
            self.search_retry_backoff_ms = 250
        self.search_retry_on_degraded_empty = (
            os.getenv("MCP_CLIENT_SEARCH_RETRY_ON_DEGRADED_EMPTY", "1").strip().lower()
            in {"1", "true", "yes", "on"}
        )

    def _candidate_endpoints(self) -> List[str]:
        endpoints: List[str] = []
        for item in [self.endpoint] + list(self.endpoints or []):
            item = _normalize_endpoint(item)
            if item and item not in endpoints:
                endpoints.append(item)
        if not endpoints:
            endpoints = ["http://127.0.0.1:3333"]
        if not self.endpoint_failover or len(endpoints) <= 1:
            return [endpoints[0]]

        active = [item for item in endpoints if not _is_client_endpoint_backed_off(item)]
        if active:
            return active
        return endpoints

    def search(
        self, query: str, num_results: Optional[int] = None, purpose: str = "",
        *, source_binding: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        payload = {
            "query": query,
            "num_results": num_results or self.default_num_results,
            "purpose": purpose or "",
        }
        source_receipt_digest = ""
        if source_binding is not None:
            if (not isinstance(source_binding, dict)
                    or set(source_binding) != {"run_id", "post_id", "source_receipt"}
                    or not isinstance(source_binding.get("source_receipt"), dict)
                    or purpose != "official_title_verify"
                    or not str(source_binding.get("run_id") or "").strip()
                    or not str(source_binding.get("post_id") or "").strip()):
                raise ValueError("invalid source-bound direct-search request")
            from hashlib import sha256

            source_receipt_digest = sha256(json.dumps(
                source_binding["source_receipt"], ensure_ascii=False,
                sort_keys=True, separators=(",", ":"),
            ).encode("utf-8")).hexdigest()
            payload.update({
                "run_id": source_binding["run_id"],
                "post_id": source_binding["post_id"],
                "source_receipt": dict(source_binding["source_receipt"]),
            })
        last_error: Optional[Exception] = None
        last_data: Optional[Dict[str, Any]] = None

        endpoint_limit = 1 if source_binding is not None else self.max_endpoints_per_search
        max_retries = 0 if source_binding is not None else self.search_max_retries
        endpoints = self._candidate_endpoints()[:endpoint_limit]
        partial_response: Optional[Dict[str, Any]] = None
        partial_endpoint = ""
        for index, endpoint in enumerate(endpoints):
            url = f"{endpoint.rstrip('/')}/mcp/search"
            endpoint_degraded_empty = False
            endpoint_error = False
            # HTTP와 핵심 엔진이 정상이어도 선택 엔진이 중단되면 검색 결과가 누락될 수 있다.
            # 다음 샤드를 한 번만 점검하고 이후 요청에는 원래 샤드를 쓴다.
            retry_limit = 0 if partial_response is not None else max_retries
            for attempt in range(retry_limit + 1):
                try:
                    with _shared_search_request_slot(endpoint, query, purpose or "", attempt) as admission:
                        response = httpx.post(url, json=payload, timeout=self.search_timeout_sec)
                        status_code = getattr(response, "status_code", None)
                        admission["http_status"] = status_code if type(status_code) is int else None
                        # HTTP 오류와 JSON 오류도 이 요청 기록 한 줄에 남도록 기록 범위 안에서 확인한다.
                        _note_search_response(admission, response)
                        response.raise_for_status()
                        data = response.json()
                        if isinstance(data, dict) and data.get("search_request_id"):
                            admission["search_request_id"] = str(data["search_request_id"])[:64]
                    if not isinstance(data, dict):
                        if source_receipt_digest:
                            raise ValueError("source-bound direct-search non-object response")
                        if partial_response is not None:
                            break
                        return {
                            "query": query,
                            "results": [],
                            "total": 0,
                            "raw_total": 0,
                            "malformed_response": True,
                            "error": "non_object_search_response",
                        }

                    if source_receipt_digest and (
                        data.get("direct_search_binding_verified") is not True
                        or data.get("direct_search_source_receipt_sha256") != source_receipt_digest
                    ):
                        raise ValueError("source-bound direct-search receipt roundtrip mismatch")

                    results = data.get("results", [])
                    degraded = bool(data.get("degraded") or data.get("possible_throttle"))
                    if partial_response is not None:
                        return _finish_character_age_shard_retry(partial_response, partial_endpoint, endpoint, data)
                    if (
                        purpose == "character_age_probe" and index + 1 < len(endpoints)
                        and not degraded and _search_has_optional_engine_gap(data)
                        and data.get("same_shard_character_age_recovered") is not True
                    ):
                        self.endpoint = endpoint
                        partial_response, partial_endpoint = data, endpoint
                        break
                    if (
                        self.search_retry_on_degraded_empty
                        and isinstance(results, list)
                        and len(results) == 0
                        and degraded
                    ):
                        last_data = data
                        endpoint_degraded_empty = True
                        if attempt < retry_limit:
                            sleep_sec = (self.search_retry_backoff_ms / 1000.0) * (attempt + 1)
                            time.sleep(sleep_sec)
                            continue
                        break

                    self.endpoint = endpoint
                    return data
                except httpx.HTTPError as exc:
                    last_error = exc
                    endpoint_error = True
                    if attempt >= retry_limit:
                        break
                    sleep_sec = (self.search_retry_backoff_ms / 1000.0) * (attempt + 1)
                    time.sleep(sleep_sec)
                except Exception as exc:  # JSON parse 등 비HTTP 에러도 1회 재시도 허용
                    last_error = exc
                    endpoint_error = True
                    if attempt >= retry_limit:
                        break
                    sleep_sec = (self.search_retry_backoff_ms / 1000.0) * (attempt + 1)
                    time.sleep(sleep_sec)

            if partial_response is not None and endpoint != partial_endpoint:
                return _finish_character_age_shard_retry(partial_response, partial_endpoint, endpoint)
            if self.endpoint_failover and (endpoint_error or endpoint_degraded_empty):
                _mark_client_endpoint_backoff(endpoint)
                continue

        if last_data is not None:
            return last_data

        if last_error:
            raise last_error
        return {"query": query, "results": [], "total": 0}

    def health_check(self, timeout: float = 5.0, include_search: bool = True) -> Dict[str, Any]:
        """SearXNG/MCP Bridge 연결 상태를 확인한다.

        Returns:
            {"ok": True/False, "latency_ms": float, "error": str|None}
        """
        import time as _time

        try:
            max_search_latency_ms = max(1.0, float(os.getenv("MCP_HEALTH_SEARCH_MAX_LATENCY_MS", "8000")))
        except Exception:
            max_search_latency_ms = 8000.0
        try:
            min_search_results = max(0, int(os.getenv("MCP_HEALTH_SEARCH_MIN_RESULTS", "1")))
        except Exception:
            min_search_results = 1
        health_search_query = os.getenv("MCP_HEALTH_SEARCH_QUERY", "test").strip() or "test"

        def _search_result_count(data: Dict[str, Any]) -> int:
            results = data.get("results")
            if isinstance(results, list):
                return len(results)
            try:
                return max(0, int(data.get("total") or 0))
            except Exception:
                return 0

        def _search_health_failure(
            *,
            bridge_latency: float,
            search_latency: float,
            data: Dict[str, Any],
        ) -> Optional[Dict[str, Any]]:
            result_count = _search_result_count(data)
            degraded = bool(data.get("degraded") or data.get("possible_throttle"))
            base = {
                "ok": False,
                "latency_ms": round(bridge_latency, 1),
                "search_latency_ms": round(search_latency, 1),
                "search_result_count": result_count,
                "search_min_results": min_search_results,
                "search_max_latency_ms": max_search_latency_ms,
                "search_degraded": degraded,
                "search_query": health_search_query,
            }
            if search_latency > max_search_latency_ms:
                return {
                    **base,
                    "error": (
                        f"Bridge OK but search too slow: {search_latency:.0f}ms "
                        f"> {max_search_latency_ms:.0f}ms"
                    ),
                }
            if result_count < min_search_results:
                suffix = " (degraded/throttled)" if degraded else ""
                return {
                    **base,
                    "error": (
                        f"Bridge OK but search returned too few results: "
                        f"{result_count} < {min_search_results}{suffix}"
                    ),
                }
            return None

        t0 = _time.perf_counter()
        try:
            # 1) /healthz 시도
            url_check = f"{self.endpoint.rstrip('/')}/healthz"
            resp = httpx.get(url_check, timeout=timeout)
            latency = (_time.perf_counter() - t0) * 1000
            if resp.status_code == 200:
                if not include_search:
                    if _env_bool("MCP_HEALTH_USE_READYZ", True):
                        try:
                            ready_url = f"{self.endpoint.rstrip('/')}/readyz"
                            ready_resp = httpx.get(ready_url, timeout=timeout)
                            if ready_resp.status_code != 404:
                                ready_payload = ready_resp.json() if ready_resp.content else {}
                                ready_ok = ready_resp.status_code == 200 and _readyz_payload_ok(ready_payload)
                                if not ready_ok:
                                    return {
                                        "ok": False,
                                        "latency_ms": round(latency, 1),
                                        "search_latency_ms": 0.0,
                                        "error": f"Bridge OK but readyz degraded: {ready_payload}",
                                        "readyz_status": ready_resp.status_code,
                                    }
                        except httpx.HTTPStatusError:
                            pass
                        except Exception as e:
                            return {
                                "ok": False,
                                "latency_ms": round(latency, 1),
                                "search_latency_ms": 0.0,
                                "error": f"Bridge OK but readyz failed: {e}",
                            }
                    return {
                        "ok": True,
                        "latency_ms": round(latency, 1),
                        "search_latency_ms": 0.0,
                        "error": None,
                        "search_skipped": True,
                    }
                # 실제 검색도 한 번 테스트
                t1 = _time.perf_counter()
                try:
                    search_data = self.search(health_search_query, num_results=1, purpose="health_check")
                    search_latency = (_time.perf_counter() - t1) * 1000
                    failure = _search_health_failure(
                        bridge_latency=latency,
                        search_latency=search_latency,
                        data=search_data if isinstance(search_data, dict) else {},
                    )
                    if failure:
                        return failure
                    return {
                        "ok": True,
                        "latency_ms": round(latency, 1),
                        "search_latency_ms": round(search_latency, 1),
                        "search_result_count": _search_result_count(search_data),
                        "search_min_results": min_search_results,
                        "search_max_latency_ms": max_search_latency_ms,
                        "search_degraded": bool(search_data.get("degraded") or search_data.get("possible_throttle")),
                        "search_query": health_search_query,
                        "error": None,
                    }
                except Exception as e:
                    return {"ok": False, "latency_ms": round(latency, 1), "error": f"Bridge OK but search failed: {e}"}
            # 2) /healthz가 404면 직접 검색으로 폴백
            t1 = _time.perf_counter()
            try:
                search_data = self.search(health_search_query, num_results=1, purpose="health_check")
                search_latency = (_time.perf_counter() - t1) * 1000
                failure = _search_health_failure(
                    bridge_latency=search_latency,
                    search_latency=search_latency,
                    data=search_data if isinstance(search_data, dict) else {},
                )
                if failure:
                    return failure
                return {
                    "ok": True,
                    "latency_ms": round(search_latency, 1),
                    "search_latency_ms": round(search_latency, 1),
                    "search_result_count": _search_result_count(search_data),
                    "search_min_results": min_search_results,
                    "search_max_latency_ms": max_search_latency_ms,
                    "search_degraded": bool(search_data.get("degraded") or search_data.get("possible_throttle")),
                    "search_query": health_search_query,
                    "error": None,
                }
            except Exception as e:
                return {"ok": False, "latency_ms": round(latency, 1), "error": f"Bridge responded but search failed: {e}"}
        except httpx.ConnectError:
            latency = (_time.perf_counter() - t0) * 1000
            return {"ok": False, "latency_ms": round(latency, 1), "error": "연결 거부 — Docker 컨테이너(SearXNG/MCP Bridge)가 실행 중인지 확인하세요"}
        except httpx.TimeoutException:
            latency = (_time.perf_counter() - t0) * 1000
            return {"ok": False, "latency_ms": round(latency, 1), "error": f"타임아웃 ({timeout}s)"}
        except Exception as e:
            latency = (_time.perf_counter() - t0) * 1000
            return {"ok": False, "latency_ms": round(latency, 1), "error": str(e)}

    def fetch(self, url: str, max_length: int = 0, *, run_id: Optional[str] = None,
              post_id: Optional[str] = None, request_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """URL의 웹 페이지를 가져와서 텍스트와 구조적 정보를 반환한다.

        max_length=0 이면 길이 제한 없이 전문 반환.
        Crawl4AI 연동 후 Playwright 기반 렌더링이 포함되어
        기존 대비 더 풍부한 본문 콘텐츠(마크다운)를 반환한다.

        Returns:
            {url, domain, text, structured_info} 또는 실패 시 None
        """
        trace = get_mcp_fetch_trace_context()
        for key, value in (("run_id", run_id), ("post_id", post_id)):
            if value is not None:
                trace[key] = fetch_trace_id(value)
        trace["request_id"] = fetch_trace_id(request_id) or f"fetch-{uuid.uuid4().hex[:12]}"
        trace = {k: v for k, v in trace.items() if v}
        headers = {"X-Trace-" + k.replace("_", "-").title(): v for k, v in trace.items()}
        payload = {"url": url, "max_length": max_length, **trace}
        for endpoint in self._candidate_endpoints():
            fetch_url = f"{endpoint.rstrip('/')}/mcp/fetch"
            try:
                try:
                    response = httpx.post(fetch_url, json=payload, headers=headers, timeout=50.0)
                except TypeError as exc:
                    # 이전 전송 어댑터는 json과 timeout만 받는다.
                    if "unexpected keyword argument 'headers'" not in str(exc):
                        raise
                    response = httpx.post(fetch_url, json=payload, timeout=50.0)
                response.raise_for_status()
                self.endpoint = endpoint
                return response.json()
            except Exception:
                if self.endpoint_failover:
                    _mark_client_endpoint_backoff(endpoint)
                continue
        return None
