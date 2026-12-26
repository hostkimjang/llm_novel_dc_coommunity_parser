from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import queue
import select
import socket
import sys
import threading
import time
import socket
import uuid
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
from typing import Any, Callable, Dict, Iterator, List, Literal, Optional, TypeVar

import httpx

from .prompt import (
    ANALYZE_PROMPT,
    HYPOTHESIS_PROMPT,
    REASON_REVIEW_PROMPT,
    SEARCH_PLANNER_PROMPT,
    SYSTEM_PROMPT,
)

T = TypeVar("T")


@dataclass(frozen=True)
class RetryAttemptObservation:
    """Observer-only metadata for one physical provider-call attempt.

    The payload deliberately omits request prompts and provider results so a
    caller can use it for cost/retry accounting without receiving model data.
    """

    event: Literal["ATTEMPT_STARTED", "ATTEMPT_SUCCEEDED", "ATTEMPT_FAILED"]
    attempt_number: int
    max_attempts: int
    will_retry: Optional[bool]
    error_type: Optional[str] = None
    error_message: Optional[str] = None
    retry_operation_id: str = ""
    # 성공한 응답의 해시만 관측자에게 전달한다. 원본 응답은 전달하지 않으며,
    # 호출자는 이 필드가 필요할 때만 읽는다.
    result_sha256: Optional[str] = None


RetryAttemptObserver = Callable[[RetryAttemptObservation], None]
_llm_retry_attempt_observer: ContextVar[Optional[RetryAttemptObserver]] = ContextVar(
    "llm_retry_attempt_observer",
    default=None,
)


def _emit_retry_attempt_observation(observation: RetryAttemptObservation) -> None:
    """Notify the scoped observer without changing provider-call behavior."""
    observer = _llm_retry_attempt_observer.get()
    if observer is None:
        return
    try:
        observer(observation)
    except Exception:
        # 비용과 호출 이력을 기록하다 실패해도 재시도, 대체 경로, 최종 결과는 그대로 유지한다.
        # 오류 처리 중에도 호출되므로 원래 오류와 혼동할 수 있는 추가 로그는 남기지 않는다.
        return


def _retry_result_sha256(value: Any) -> Optional[str]:
    """Return a deterministic digest without retaining the provider result."""
    try:
        if isinstance(value, bytes):
            payload = value
        else:
            payload = json.dumps(
                value,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()
    except Exception:
        return None
@contextmanager
def observe_llm_retry_attempts(
    observer: Optional[RetryAttemptObserver] = None,
) -> Iterator[None]:
    """Temporarily observe physical LLM provider-call attempts in this context.

    ContextVar scoping keeps worker threads and nested instrumentation isolated;
    passing ``None`` is an explicit no-op/disabled inner scope.
    """
    token = _llm_retry_attempt_observer.set(observer)
    try:
        yield
    finally:
        _llm_retry_attempt_observer.reset(token)


def _env_flag(name: str, default: str = "0") -> bool:
    raw = str(os.getenv(name, default) or default).strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except Exception:
        return int(default)


def _stdin_is_interactive() -> bool:
    stdin = getattr(sys, "stdin", None)
    return bool(stdin and hasattr(stdin, "isatty") and stdin.isatty())


def _emit_monitor_event(event_type: str, data: Optional[Dict[str, Any]] = None) -> None:
    try:
        from llm_batch.monitor.event_bus import monitor

        monitor.emit(event_type, data or {})
    except Exception:
        return


_LLM_MONITOR_PROGRESS_INTERVAL_S = 1.0
# 생성 중 출력 토큰을 어림하는 비율. provider usage가 있는 스트림 호출의 출력 토큰 수와 받은 글자 수를 모은다.
# speculative decoding을 쓰는 서버는 스트림 조각 하나에 토큰 여러 개를 실어 보내므로 조각 수로 세면 적게 잡힌다.
_LLM_TOKEN_RATIO_LOCK = threading.Lock()
_LLM_TOKEN_RATIO_TOTALS = {"tokens": 0, "chars": 0}
_LLM_TOKEN_RATIO_MIN_CHARS = 200


def _llm_tokens_per_char() -> Optional[float]:
    """지금까지 끝난 호출로 구한 출력 토큰/글자 비율. 표본이 적으면 None을 돌려준다."""
    with _LLM_TOKEN_RATIO_LOCK:
        tokens = _LLM_TOKEN_RATIO_TOTALS["tokens"]
        chars = _LLM_TOKEN_RATIO_TOTALS["chars"]
    if tokens <= 0 or chars < _LLM_TOKEN_RATIO_MIN_CHARS:
        return None
    return tokens / chars


def _learn_llm_tokens_per_char(completion_tokens: int, content_chars: int) -> None:
    if completion_tokens <= 0 or content_chars <= 0:
        return
    with _LLM_TOKEN_RATIO_LOCK:
        _LLM_TOKEN_RATIO_TOTALS["tokens"] += int(completion_tokens)
        _LLM_TOKEN_RATIO_TOTALS["chars"] += int(content_chars)


def _estimate_stream_tokens(content_chars: int, reasoning_chunks: int, chunks: int, ratio: Optional[float]) -> int:
    """생성 중 출력 토큰 어림값. 비율을 아직 모르면 스트림 조각 수를 쓴다."""
    if ratio:
        return int(round(content_chars * ratio)) + int(reasoning_chunks)
    return int(chunks)


def _emit_llm_stream_event(phase: str, tag: str, **fields: Any) -> None:
    """대시보드 처리 속도(TPS) 표시용 LLM 호출 단계 이벤트를 보낸다.

    queued(LLM 슬롯 대기) → start(생성 시작) → progress(1초 간격) → end 또는 error 순서다.
    전송 실패는 무시하므로 LLM 호출 결과와 재시도에는 영향을 주지 않는다.
    """
    import time as _time_mod

    payload: Dict[str, Any] = {"phase": phase, "tag": str(tag or ""), "at": _time_mod.time()}
    payload.update(fields)
    _emit_monitor_event("llm_stream", payload)


class _LLMServerSuspendController:
    """공유 LLM transport 이상 감시 및 사용자 승인 재개 게이트."""

    def __init__(self) -> None:
        self._cv = threading.Condition()
        self._consecutive_failures = 0
        self._prompt_active = False
        self._last_error = ""
        self._noninteractive_notice_emitted = False
        self._resume_requested = False
        self._resume_source = ""
        self._console_line_buffer = ""

    def reset_for_tests(self) -> None:
        with self._cv:
            self._consecutive_failures = 0
            self._prompt_active = False
            self._last_error = ""
            self._noninteractive_notice_emitted = False
            self._resume_requested = False
            self._resume_source = ""
            self._console_line_buffer = ""
            self._cv.notify_all()

    def wait_if_paused(self) -> None:
        with self._cv:
            while self._prompt_active:
                self._cv.wait(timeout=0.2)

    def request_resume(self, source: str = "external") -> bool:
        with self._cv:
            if not self._prompt_active:
                return False
            self._resume_requested = True
            self._resume_source = str(source or "external").strip() or "external"
            self._cv.notify_all()
            return True

    def record_success(self) -> None:
        with self._cv:
            if self._prompt_active:
                return
            self._consecutive_failures = 0
            self._last_error = ""
            self._noninteractive_notice_emitted = False

    def record_final_failure(self, exc: Exception) -> None:
        if not self._is_server_anomaly(exc):
            self.record_success()
            return

        threshold = max(0, _env_int("LLM_SUSPEND_FAILURE_THRESHOLD", 3))
        enabled = _env_flag("LLM_SUSPEND_ON_SERVER_ANOMALY", "1")
        interactive = _stdin_is_interactive()

        should_prompt = False
        should_warn_noninteractive = False
        count = 0
        error_text = f"{type(exc).__name__}: {exc}"

        with self._cv:
            self._consecutive_failures += 1
            self._last_error = error_text
            count = self._consecutive_failures
            self._resume_requested = False
            self._resume_source = ""
            self._console_line_buffer = ""

            if not enabled or threshold <= 0 or count < threshold:
                return

            if not interactive:
                if not self._noninteractive_notice_emitted:
                    self._noninteractive_notice_emitted = True
                    should_warn_noninteractive = True
                return

            if self._prompt_active:
                return

            self._prompt_active = True
            should_prompt = True

        if should_warn_noninteractive:
            ts = time.strftime("%H:%M:%S")
            self._write_notice(
                f"[{ts}][llm-watchdog] LLM 서버 이상 응답이 {count}회 누적됐지만 "
                "현재 표준입력이 비대화형이라 일시중지를 건너뜁니다."
            )
            return

        if not should_prompt:
            return

        started_at = datetime.now().isoformat()
        _emit_monitor_event(
            "llm_suspend",
            {
                "failure_count": count,
                "threshold": threshold,
                "last_error": error_text,
                "started_at": started_at,
                "message": "HTTP 스트리밍 오류가 발생했습니다. LLM 서버 상태를 확인해 주세요.",
            },
        )
        resume_source = "unknown"
        try:
            resume_source = self._prompt_until_resume(
                count=count,
                threshold=threshold,
                error_text=error_text,
            )
        finally:
            _emit_monitor_event(
                "llm_resume",
                {
                    "failure_count": count,
                    "threshold": threshold,
                    "last_error": error_text,
                    "started_at": started_at,
                    "resumed_at": datetime.now().isoformat(),
                    "resumed_by": resume_source,
                    "message": self._resume_message_for_source(resume_source),
                },
            )
            with self._cv:
                self._consecutive_failures = 0
                self._last_error = ""
                self._noninteractive_notice_emitted = False
                self._prompt_active = False
                self._resume_requested = False
                self._resume_source = ""
                self._console_line_buffer = ""
                self._cv.notify_all()

    @staticmethod
    def _is_server_anomaly(exc: Exception) -> bool:
        if isinstance(exc, (httpx.TimeoutException, httpx.ConnectError, ConnectionError, OSError)):
            return True
        if isinstance(exc, httpx.HTTPStatusError):
            try:
                status_code = int(exc.response.status_code)
            except Exception:
                status_code = 0
            if status_code == 429 or status_code >= 500:
                return True
            if status_code in {404, 405}:
                # vLLM/llama 서버가 내려갔거나 프록시가 잘못 라우팅될 때
                # OpenAI 호환 chat/completions 경로가 404/405로 보이는 경우가 있다.
                try:
                    request_path = str(exc.request.url.path or "")
                except Exception:
                    request_path = ""
                if request_path.endswith("/chat/completions"):
                    return True
            return False
        if isinstance(exc, httpx.RequestError):
            return True
        return False

    @staticmethod
    def _iter_notice_streams():
        seen: set[int] = set()
        for stream in (getattr(sys, "__stderr__", None), getattr(sys, "stderr", None)):
            if stream is None:
                continue
            sid = id(stream)
            if sid in seen:
                continue
            seen.add(sid)
            yield stream

    def _write_notice(self, message: str, *, end: str = "\n") -> None:
        for stream in self._iter_notice_streams():
            try:
                print(message, end=end, file=stream, flush=True)
            except Exception:
                continue

    @staticmethod
    def _resume_message_for_source(source: str) -> str:
        source_norm = str(source or "").strip().lower()
        if source_norm in {"web_dashboard", "web_keyboard"}:
            return "웹 대시보드 사용자 확인 후 처리 재개"
        if source_norm == "terminal":
            return "터미널 사용자 확인 후 처리 재개"
        return "사용자 확인 후 처리 재개"

    def _take_resume_request(self) -> str:
        with self._cv:
            if not self._resume_requested:
                return ""
            source = self._resume_source or "external"
            self._resume_requested = False
            self._resume_source = ""
            return source

    def _poll_resume_input(self, timeout_s: float = 0.2) -> Optional[str]:
        stdin = getattr(sys, "stdin", None)
        if stdin is None:
            time.sleep(timeout_s)
            return None
        if os.name == "nt":
            return self._poll_resume_input_windows(timeout_s)
        return self._poll_resume_input_posix(stdin, timeout_s)

    def _poll_resume_input_posix(self, stdin: Any, timeout_s: float) -> Optional[str]:
        try:
            ready, _, _ = select.select([stdin], [], [], max(0.0, timeout_s))
        except Exception:
            time.sleep(timeout_s)
            return None
        if not ready:
            return None
        try:
            line = stdin.readline()
        except Exception:
            return ""
        if line is None:
            return ""
        return str(line).strip()

    def _poll_resume_input_windows(self, timeout_s: float) -> Optional[str]:
        try:
            import msvcrt  # type: ignore
        except Exception:
            time.sleep(timeout_s)
            return None

        deadline = time.monotonic() + max(0.0, timeout_s)
        while time.monotonic() < deadline:
            while msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in {"\r", "\n"}:
                    line = self._console_line_buffer
                    self._console_line_buffer = ""
                    return line.strip()
                if ch == "\003":
                    raise KeyboardInterrupt
                if ch in {"\b", "\x7f"}:
                    self._console_line_buffer = self._console_line_buffer[:-1]
                    continue
                self._console_line_buffer += ch
            time.sleep(0.05)
        return None

    def _prompt_until_resume(self, *, count: int, threshold: int, error_text: str) -> str:
        ts = time.strftime("%H:%M:%S")
        self._write_notice(
            f"\n[{ts}][llm-watchdog] [WARN] HTTP 스트리밍 오류가 발생했습니다. "
            "LLM 서버 상태를 확인해 주세요. "
            f"(연속 실패 {count}회, 임계값 {threshold}회)"
        )
        if error_text:
            self._write_notice(f"[{ts}][llm-watchdog] 최근 오류: {error_text}")
        self._write_notice(
            f"[{ts}][llm-watchdog] 터미널에 y를 입력하거나 웹 대시보드에서 재개하세요.",
        )

        while True:
            resume_source = self._take_resume_request()
            if resume_source:
                ts_resume = time.strftime("%H:%M:%S")
                self._write_notice(
                    f"[{ts_resume}][llm-watchdog] {self._resume_message_for_source(resume_source)}"
                )
                return resume_source

            answer = self._poll_resume_input(timeout_s=0.2)
            if answer is None:
                continue
            if answer.strip().lower() == "y":
                ts_resume = time.strftime("%H:%M:%S")
                self._write_notice(f"[{ts_resume}][llm-watchdog] 터미널 사용자 확인 후 처리 재개")
                return "terminal"
            if answer.strip():
                ts_retry = time.strftime("%H:%M:%S")
                self._write_notice(
                    f"[{ts_retry}][llm-watchdog] 'y'를 입력하거나 웹 대시보드에서 재개하세요."
                )


_LLM_SERVER_SUSPEND_CONTROLLER = _LLMServerSuspendController()


def _reset_llm_server_suspend_controller_for_tests() -> None:
    _LLM_SERVER_SUSPEND_CONTROLLER.reset_for_tests()


def request_llm_server_resume(source: str = "external") -> bool:
    return _LLM_SERVER_SUSPEND_CONTROLLER.request_resume(source=source)


def _llm_http_concurrency_limit() -> int:
    """한 프로세스에서 같은 모델 endpoint로 열 수 있는 HTTP 전송 수."""
    return max(1, min(64, _env_int("LLM_HTTP_CONCURRENCY", 4), _env_int("LLM_HTTP_MAX_CONCURRENCY", 64)))


def _llm_endpoint_key(url: str) -> str:
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if host in {"localhost", "::1"}:
        host = "127.0.0.1"
    port = parsed.port or (443 if scheme == "https" else 80)
    # 자격 정보와 query는 공유 키나 로그에 남기지 않는다. 서로 다른 base path는 유지한다.
    path = parsed.path.rstrip("/")
    return f"{scheme}://{host}:{port}{path}"


def _retry_after_seconds(response: Any) -> Optional[float]:
    """429의 Retry-After 정수 초 또는 HTTP-date를 대기 시간으로 읽는다."""
    if getattr(response, "status_code", None) != 429:
        return None
    headers = getattr(response, "headers", {})
    raw = headers.get("Retry-After")
    if not isinstance(raw, str) or not raw.strip():
        return None
    raw = raw.strip()
    try:
        if raw.isascii() and raw.isdigit():
            value = float(raw)
        else:
            when = parsedate_to_datetime(raw)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            value = max(0.0, when.timestamp() - time.time())
        return value if math.isfinite(value) else None
    except (ValueError, TypeError, OverflowError):
        return None


class _LLMEndpointAdmissionState:
    def __init__(self) -> None:
        self.cv = threading.Condition()
        self.active = 0
        self.waiters: deque[object] = deque()
        self.cooldown_until = 0.0


_llm_endpoint_states: Dict[str, _LLMEndpointAdmissionState] = {}
_llm_endpoint_states_lock = threading.Lock()


def _log_llm_admission(event: str, **data: Any) -> None:
    try:
        print("[llm_http_admission] " + json.dumps(
            {"event": event, **data}, ensure_ascii=False, sort_keys=True,
        ), file=sys.stderr, flush=True)
    except Exception:
        # 이 진단 로그 출력이 실패해도 전송이나 슬롯 반환에 영향을 주지 않게 한다.
        pass


@contextmanager
def _llm_http_admission(url: str) -> Iterator[_LLMEndpointAdmissionState]:
    key = _llm_endpoint_key(url)
    with _llm_endpoint_states_lock:
        state = _llm_endpoint_states.setdefault(key, _LLMEndpointAdmissionState())
    ticket = object()
    transport_id = uuid.uuid4().hex
    queued_at = time.monotonic()
    admitted = False
    with state.cv:
        state.waiters.append(ticket)
    try:
        while True:
            # 대기 중에도 기존 사용자 중단/승인 게이트를 존중한다.
            _LLM_SERVER_SUSPEND_CONTROLLER.wait_if_paused()
            with state.cv:
                remaining = state.cooldown_until - time.monotonic()
                limit = _llm_http_concurrency_limit()
                if state.waiters[0] is ticket and state.active < limit and remaining <= 0:
                    state.waiters.popleft()
                    state.active += 1
                    active = state.active
                    admitted = True
                    admitted_at = time.monotonic()
                    admitted_at_ns = time.time_ns()
                    state.cv.notify_all()
                    break
                state.cv.wait(timeout=min(0.2, remaining) if remaining > 0 else 0.2)
        _log_llm_admission(
            "ACQUIRED", transport_id=transport_id, endpoint=key, limit=limit,
            active=active, queue_ms=round((admitted_at - queued_at) * 1000, 3),
            at_ns=admitted_at_ns,
        )
        yield state
    finally:
        with state.cv:
            if admitted:
                released_at = time.monotonic()
                released_at_ns = time.time_ns()
                state.active -= 1
            else:
                state.waiters.remove(ticket)
            state.cv.notify_all()
        if admitted:
            _log_llm_admission(
                "RELEASED", transport_id=transport_id, endpoint=key,
                http_ms=round((released_at - admitted_at) * 1000, 3),
                at_ns=released_at_ns,
            )


def _record_llm_backpressure(state: _LLMEndpointAdmissionState, response: Any) -> None:
    if getattr(response, "status_code", None) != 429:
        return
    delay = _retry_after_seconds(response)
    if delay is None:
        try:
            delay = float(os.getenv("LLM_RETRY_DELAY", "2"))
        except (ValueError, TypeError):
            delay = 2.0
        if not math.isfinite(delay) or delay < 0:
            delay = 2.0
    with state.cv:
        state.cooldown_until = max(state.cooldown_until, time.monotonic() + delay)
        state.cv.notify_all()
    _log_llm_admission("BACKPRESSURE", status_code=429, retry_after_seconds=delay)


def _model_http_post(url: str, **kwargs: Any) -> httpx.Response:
    with _llm_http_admission(url) as state:
        # httpx.post는 응답 본문을 읽고 내부 client를 닫은 뒤 반환한다.
        response = httpx.post(url, **kwargs)
        _record_llm_backpressure(state, response)
        return response


@contextmanager
def _model_http_stream(
    method: str, url: str, *, on_admitted: Callable[[], None], **kwargs: Any,
) -> Iterator[httpx.Response]:
    # 이 context 자체가 usage drain reader로 넘어간다. 함수의 조기 반환 시점에
    # 슬롯을 풀지 않고 실제 HTTP context 종료까지 같은 소유자가 유지한다.
    with _llm_http_admission(url) as state:
        on_admitted()
        with httpx.stream(method, url, **kwargs) as response:
            _record_llm_backpressure(state, response)
            yield response


def retry_with_backoff(
    func: Callable[[], T],
    max_retries: int = 3,
    base_delay: float = 2.0,
    exceptions: tuple = (Exception,),
    on_retry: Optional[Callable[[int, Exception], None]] = None,
    on_failure: Optional[Callable[[Exception], T]] = None,
) -> T:
    """
    재시도 로직 (exponential backoff)
    
    Args:
        func: 실행할 함수
        max_retries: 최대 재시도 횟수 (기본 3)
        base_delay: 기본 대기 시간 (초, 기본 2)
        exceptions: 재시도할 예외 타입들
        on_retry: 재시도 시 호출할 콜백 (attempt, exception)
        on_failure: 모든 재시도 실패 시 호출할 콜백 (exception) -> fallback value
    
    Returns:
        함수 실행 결과 또는 fallback 값
        
    Note:
        Remote LLM 서버는 모든 HTTP 에러를 재시도 (일시적 장애 가능성)
    """
    last_exception = None
    retry_operation_id = uuid.uuid4().hex
    for attempt in range(max_retries):
        _LLM_SERVER_SUSPEND_CONTROLLER.wait_if_paused()
        attempt_number = attempt + 1
        _emit_retry_attempt_observation(
            RetryAttemptObservation(
                event="ATTEMPT_STARTED",
                attempt_number=attempt_number,
                max_attempts=max_retries,
                will_retry=None,
                retry_operation_id=retry_operation_id,
            )
        )
        try:
            result = func()
            _LLM_SERVER_SUSPEND_CONTROLLER.record_success()
            _emit_retry_attempt_observation(
                RetryAttemptObservation(
                    event="ATTEMPT_SUCCEEDED",
                    attempt_number=attempt_number,
                    max_attempts=max_retries,
                    will_retry=None,
                    retry_operation_id=retry_operation_id,
                    result_sha256=_retry_result_sha256(result),
                )
            )
            return result
        except exceptions as e:
            last_exception = e
            retryable = True
            if isinstance(e, httpx.HTTPStatusError):
                try:
                    status_code = int(e.response.status_code)
                except Exception:
                    status_code = 0
                if status_code in {400, 401, 403, 413, 422}:
                    retryable = False

            will_retry = retryable and attempt < max_retries - 1
            _emit_retry_attempt_observation(
                RetryAttemptObservation(
                    event="ATTEMPT_FAILED",
                    attempt_number=attempt_number,
                    max_attempts=max_retries,
                    will_retry=will_retry,
                    error_type=type(e).__name__,
                    error_message=str(e),
                    retry_operation_id=retry_operation_id,
                )
            )
            
            if not will_retry:
                _LLM_SERVER_SUSPEND_CONTROLLER.record_final_failure(e)
                # 재시도하지 않거나 마지막 시도 실패
                ts = time.strftime("%H:%M:%S")
                print(
                    f"[{ts}][llm-error] 최종 실패 ({attempt + 1}회 시도): {type(e).__name__}: {e}",
                    file=sys.stderr,
                    flush=True,
                )
                if on_failure:
                    return on_failure(e)
                raise
            
            # 재시도 가능한 에러 (5xx, 네트워크 에러 등)
            delay = base_delay * (2 ** attempt)  # 2초, 4초, 8초
            if isinstance(e, httpx.HTTPStatusError):
                retry_after = _retry_after_seconds(e.response)
                if retry_after is not None:
                    delay = max(delay, retry_after)
            if on_retry:
                on_retry(attempt + 1, e)
            else:
                ts = time.strftime("%H:%M:%S")
                print(
                    f"[{ts}][llm-retry] 시도 {attempt + 1}/{max_retries} 실패: {type(e).__name__}: {e}",
                    file=sys.stderr,
                    flush=True,
                )
                print(f"[{ts}][llm-retry] {delay:.1f}초 후 재시도...", file=sys.stderr, flush=True)
            time.sleep(delay)
    
    # 실제로 도달하지 않는 경로지만 타입 검사에 필요한 반환값이다.
    raise last_exception  # type: ignore


def _product_envelope(raw, *, stream=False):
    """An ambiguous envelope cannot attest either the choice or its termination."""
    from llm_batch.hybrid_m3.uev_verifier import _reject_constant, _unique_object

    try:
        data = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    # SSE 청크 간 ID를 대조하되 이어지는 청크의 ID는 비어 있어도 된다.
    if not stream and "id" in data and (not isinstance(data["id"], str) or not data["id"].strip()):
        return None
    return data


def _single_product_choice(choices):
    """An unindexed singleton is implicitly zero. Never coerce a supplied index."""
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        return None
    index = choices[0].get("index", 0)
    return choices[0] if type(index) is int and index == 0 else None


class LLMClient:
    def __init__(
        self,
        backend: Optional[str] = None,
        endpoint: Optional[str] = None,
        model: Optional[str] = None,
        model_path: Optional[str] = None,
        chat_format: Optional[str] = None,
        stream: Optional[bool] = None,
        profile: Optional[str] = None,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        min_p: Optional[float] = None,
        repeat_penalty: Optional[float] = None,
        max_tokens: Optional[int] = None,
        server_type: Optional[str] = None,
    ) -> None:
        self.backend = (backend or os.getenv("LLM_BACKEND", "http")).lower()
        # 서빙 엔진 선택: "llama" (llama-server / llama.cpp) 또는 "vllm" (vLLM)
        self.server_type = (server_type or os.getenv("LLM_SERVER_TYPE", "llama")).lower()
        if self.server_type not in ("llama", "vllm"):
            self.server_type = "llama"
        self.endpoint = endpoint or os.getenv("LLM_ENDPOINT", "http://127.0.0.1:8080")
        self.model = model or os.getenv("LLM_MODEL", "unsloth/GLM-4.7-Flash-GGUF:IQ3_XXS")
        self.model_path = model_path or os.getenv("LLM_MODEL_PATH")
        # chat_format은 모델마다 다르므로 기본값 강제하지 않고, GGUF 메타데이터 기반 자동 추정을 우선한다.
        self.chat_format = chat_format or os.getenv("LLM_CHAT_FORMAT")
        self.timeout_s = float(os.getenv("LLM_TIMEOUT", "300"))
        self.max_retries = int(os.getenv("LLM_MAX_RETRIES", "3"))
        self.retry_base_delay = float(os.getenv("LLM_RETRY_DELAY", "2.0"))
        self.stream = (
            stream
            if stream is not None
            else os.getenv("LLM_STREAM", "0") == "1"
        )

        # 샘플링 기본값(Z.ai 권장)
        self.profile = (profile or os.getenv("LLM_PROFILE", "tool")).lower()
        if self.profile not in ("tool", "general"):
            self.profile = "tool"

        default_temp = 0.7 if self.profile == "tool" else 1.0
        default_top_p = 1.0 if self.profile == "tool" else 0.95
        default_min_p = 0.01  # llama.cpp 기본값 0.05는 너무 높을 때가 많다.
        default_repeat_penalty = 1.0  # 사용 안 함

        self.temperature = float(os.getenv("LLM_TEMP", str(default_temp))) if temperature is None else float(temperature)
        self.top_p = float(os.getenv("LLM_TOP_P", str(default_top_p))) if top_p is None else float(top_p)
        self.min_p = float(os.getenv("LLM_MIN_P", str(default_min_p))) if min_p is None else float(min_p)
        self.repeat_penalty = float(os.getenv("LLM_REPEAT_PENALTY", str(default_repeat_penalty))) if repeat_penalty is None else float(repeat_penalty)
        self.max_tokens = int(os.getenv("LLM_MAX_TOKENS", "32768")) if max_tokens is None else int(max_tokens)
        self.json_grammar = os.getenv("LLM_JSON_GRAMMAR", "1") == "1"
        # A안: <think>... </think> 스트리밍 + 마지막에 JSON만 출력(identify에서 grammar를 끔)
        self.think_stream = os.getenv("LLM_THINK_STREAM", "0") == "1"
        # GLM-4.7-Flash 등 reasoning 모델의 내부 thinking 활성화 여부
        # 0=비활성(빠름, JSON만 출력), 1=활성(느림, <think>블록 출력)
        self.enable_thinking = os.getenv("LLM_ENABLE_THINKING", "0") == "1"
        self.print_timings = os.getenv("LLM_PRINT_TIMINGS", "0") == "1"
        self.debug_dump_messages = os.getenv("LLM_DEBUG_DUMP_MESSAGES", "0") == "1"
        # 0 또는 음수면 truncate 없이 전체 출력
        self.debug_dump_max_chars = int(os.getenv("LLM_DEBUG_DUMP_MAX_CHARS", "0"))

        # Jury와 Debate가 같은 클라이언트를 사용하므로 최근 호출 정보는 스레드별로 유지한다.
        self._call_meta = threading.local()
        self.last_usage = None
        self.last_usage_provenance = None
        self.last_model = None
        self.last_finish_reason = None

        self._local_llm = None
        self._local_lock = threading.Lock()
        self._json_grammar_obj = None
        self._json_object_grammar_obj = None

    @property
    def last_usage(self) -> Optional[Dict[str, Any]]:
        return getattr(self._call_meta, "usage", None)

    @last_usage.setter
    def last_usage(self, usage: Optional[Dict[str, Any]]) -> None:
        self._call_meta.usage = usage

    @property
    def last_usage_provenance(self) -> Optional[str]:
        return getattr(self._call_meta, "usage_provenance", None)

    @last_usage_provenance.setter
    def last_usage_provenance(self, provenance: Optional[str]) -> None:
        self._call_meta.usage_provenance = provenance

    @property
    def last_model(self) -> Optional[str]:
        return getattr(self._call_meta, "model", None)

    @last_model.setter
    def last_model(self, model: Optional[str]) -> None:
        self._call_meta.model = model

    @property
    def last_finish_reason(self) -> Optional[str]:
        return getattr(self._call_meta, "finish_reason", None)

    @last_finish_reason.setter
    def last_finish_reason(self, reason: Optional[str]) -> None:
        self._call_meta.finish_reason = reason

    def _resolve_reason_review_max_tokens(self) -> int:
        try:
            default_cap = max(256, int(self.max_tokens))
        except Exception:
            default_cap = 65536
        try:
            configured = int(os.getenv("LLM_REASON_REVIEW_MAX_TOKENS", str(default_cap)))
        except Exception:
            configured = default_cap
        return max(256, min(configured, default_cap))

    @property
    def is_vllm(self) -> bool:
        """현재 서빙 엔진이 vLLM인지 여부"""
        return self.server_type == "vllm"

    def _adapt_body_for_server(self, body: Dict[str, Any]) -> Dict[str, Any]:
        """
        서빙 엔진(llama-server vs vLLM)에 따라 HTTP request body를 변환한다.

        llama-server (기본):
          - repeat_penalty, min_p, chat_template_kwargs, enable_thinking 그대로 사용
        vLLM:
          - repeat_penalty → repetition_penalty (OpenAI 호환 이름)
          - chat_template_kwargs 유지 (chat template이 enable_thinking 같은 런타임 플래그를 읽을 수 있음)
          - top_k, presence_penalty 등 vLLM 전용 샘플링 파라미터 추가
          - min_p: vLLM extra_body로 지원
          - enable_thinking: vLLM에서도 지원 (chat_template에 따라 다름)
        """
        if self.server_type != "vllm":
            return body

        # repeat_penalty를 repetition_penalty로 변환
        if "repeat_penalty" in body:
            val = body.pop("repeat_penalty")
            body["repetition_penalty"] = val

        # vLLM 전용 샘플링 파라미터 (환경변수로 오버라이드 가능)
        # top_k: vLLM은 top_k를 직접 지원 (llama-server는 top_k 미지원)
        vllm_top_k = int(os.getenv("LLM_VLLM_TOP_K", "20"))
        if vllm_top_k > 0 and "top_k" not in body:
            body["top_k"] = vllm_top_k

        # presence_penalty: vLLM OpenAI 호환 API 기본 지원
        vllm_presence_penalty = float(os.getenv("LLM_VLLM_PRESENCE_PENALTY", "1.5"))
        if "presence_penalty" not in body:
            body["presence_penalty"] = vllm_presence_penalty

        return body

    @staticmethod
    def _looks_korean(s: str) -> bool:
        if not isinstance(s, str) or not s.strip():
            return False
        # "한글이 조금이라도 있으면 OK"는 너무 약함(영어 문장에 한글 토큰 몇 개 섞이는 케이스가 많음)
        # - 라틴 문자가 한글보다 많으면 "한국어로 작성" 규칙 위반으로 본다.
        re_mod = __import__("re")
        hangul = len(re_mod.findall(r"[가-힣]", s))
        latin = len(re_mod.findall(r"[A-Za-z]", s))
        if hangul == 0:
            return False
        if latin > hangul:
            return False
        return True

    @staticmethod
    def _timestamp() -> str:
        from datetime import datetime
        return datetime.now().strftime("%H:%M:%S.%f")[:-3]

    def _resolve_json_stream_guard(self) -> tuple[bool, int, int]:
        enabled = os.getenv("LLM_ABORT_AFTER_JSON", "1") == "1"
        try:
            piece_cap = int(os.getenv("LLM_POST_JSON_PIECE_CAP", "1"))
        except Exception:
            piece_cap = 1
        try:
            char_cap = int(os.getenv("LLM_POST_JSON_CHAR_CAP", "24"))
        except Exception:
            char_cap = 24
        return enabled, max(1, min(piece_cap, 8)), max(1, min(char_cap, 4096))

    def _should_abort_after_json_continuation(
        self,
        *,
        json_mode: bool,
        post_json_piece_count: int,
        post_json_char_count: int,
        fragment: str,
    ) -> Optional[str]:
        enabled, piece_cap, char_cap = self._resolve_json_stream_guard()
        if not enabled or not json_mode:
            return None
        if not isinstance(fragment, str) or not fragment.strip():
            return None
        if post_json_piece_count >= piece_cap:
            return f"post_json_piece_cap({post_json_piece_count}>={piece_cap})"
        if post_json_char_count >= char_cap:
            return f"post_json_char_cap({post_json_char_count}>={char_cap})"
        return None

    @staticmethod
    def _trim_to_completed_json(raw_text: str, json_complete_pos: int) -> str:
        if not isinstance(raw_text, str):
            return ""
        if json_complete_pos < 0:
            return raw_text
        return raw_text[:json_complete_pos].rstrip()

    def _print_usage_details(self, tag: str, data: Dict[str, Any], elapsed_s: float = 0.0) -> None:
        """호출 완료 이벤트를 대시보드에 보내고, print_timings가 켜져 있으면 상세 토큰 사용량을 출력한다."""
        monitor_usage = data.get("usage") if isinstance(data, dict) else None
        if isinstance(monitor_usage, dict) and monitor_usage:
            _emit_llm_stream_event(
                "end",
                tag,
                elapsed_s=round(float(elapsed_s or 0.0), 3),
                prompt_tokens=int(monitor_usage.get("prompt_tokens", 0) or 0),
                completion_tokens=int(monitor_usage.get("completion_tokens", 0) or 0),
                usage_source="provider",
            )
        if not self.print_timings:
            return
        try:
            ts = self._timestamp()
            usage = data.get("usage", {}) if isinstance(data, dict) else {}
            prompt_tokens = usage.get("prompt_tokens", 0)
            completion_tokens = usage.get("completion_tokens", 0)
            total_tokens = usage.get("total_tokens", prompt_tokens + completion_tokens)

            # 속도 계산
            if elapsed_s > 0:
                response_tok_s = completion_tokens / elapsed_s if completion_tokens else 0
                prompt_tok_s = prompt_tokens / elapsed_s if prompt_tokens else 0
            else:
                response_tok_s = 0
                prompt_tok_s = 0

            # 상세 출력
            print(f"[{ts}][llm-usage] ── {tag} ──", file=sys.stderr, flush=True)
            print(f"  prompt_tokens: {prompt_tokens}", file=sys.stderr, flush=True)
            print(f"  completion_tokens: {completion_tokens}", file=sys.stderr, flush=True)
            print(f"  total_tokens: {total_tokens}", file=sys.stderr, flush=True)
            if elapsed_s > 0:
                print(f"  elapsed: {elapsed_s:.2f}s", file=sys.stderr, flush=True)
                print(f"  response_tok/s: {response_tok_s:.2f}", file=sys.stderr, flush=True)
                print(f"  prompt_tok/s: {prompt_tok_s:.2f}", file=sys.stderr, flush=True)

            # completion_tokens_details가 있으면 출력
            details = usage.get("completion_tokens_details", {})
            if details:
                print(f"  completion_tokens_details:", file=sys.stderr, flush=True)
                for k, v in details.items():
                    print(f"    {k}: {v}", file=sys.stderr, flush=True)
        except Exception:
            pass

    @staticmethod
    def _replace_lone_surrogates(value: Any) -> Any:
        """Replace invalid UTF-16 surrogate codepoints before JSON transport."""
        if isinstance(value, str):
            if not any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
                return value
            return "".join("\ufffd" if 0xD800 <= ord(ch) <= 0xDFFF else ch for ch in value)
        if isinstance(value, list):
            return [LLMClient._replace_lone_surrogates(item) for item in value]
        if isinstance(value, tuple):
            return tuple(LLMClient._replace_lone_surrogates(item) for item in value)
        if isinstance(value, dict):
            return {
                LLMClient._replace_lone_surrogates(key): LLMClient._replace_lone_surrogates(item)
                for key, item in value.items()
            }
        return value

    def _dump_messages(self, tag: str, messages: List[Dict[str, Any]]) -> None:
        if not self.debug_dump_messages:
            return
        try:
            ts = self._timestamp()
            # 보기 좋게: role별로 한 줄 요약 + content (전체 또는 제한)
            safe = []
            for m in messages:
                role = m.get("role")
                content = m.get("content", "")
                if not isinstance(content, str):
                    content = str(content)
                total_len = len(content)
                # debug_dump_max_chars가 0 이하면 truncate 없이 전체 출력
                if self.debug_dump_max_chars > 0 and total_len > self.debug_dump_max_chars:
                    content = content[: self.debug_dump_max_chars] + f"\n...(truncated,len={total_len})"
                safe.append({"role": role, "len": total_len, "content": content})

            print(f"[{ts}][llm-debug] FINAL PROMPT {tag}", file=sys.stderr, flush=True)
            for item in safe:
                r = item.get("role")
                ln = item.get("len")
                print(f"[{ts}][llm-debug]   - role={r} chars={ln}", file=sys.stderr, flush=True)
                print(f"[{ts}][llm-debug]     {item.get('content')}", file=sys.stderr, flush=True)
        except Exception:
            return

    def _dump_request_body(self, tag: str, url: str, body: Dict[str, Any]) -> None:
        if not self.debug_dump_messages:
            return
        try:
            ts = self._timestamp()
            payload = body if isinstance(body, dict) else {"body": body}
            dump = json.dumps(payload, ensure_ascii=False, indent=2)
            if self.debug_dump_max_chars > 0 and len(dump) > self.debug_dump_max_chars:
                dump = dump[: self.debug_dump_max_chars] + f"\n...(truncated,len={len(dump)})"
            print(f"[{ts}][llm-debug] REQUEST BODY {tag}", file=sys.stderr, flush=True)
            print(f"[{ts}][llm-debug]   url={url}", file=sys.stderr, flush=True)
            print(f"[{ts}][llm-debug]   {dump}", file=sys.stderr, flush=True)
        except Exception:
            return

    @staticmethod
    def _is_socket_transport_error(exc: Exception) -> bool:
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)):
            return True
        if isinstance(exc, (socket.timeout, OSError)):
            msg = str(exc).lower()
            return (
                "socket.send() raised exception" in msg
                or "connection reset" in msg
                or "connection aborted" in msg
                or "connection closed" in msg
                or "bad file descriptor" in msg
            )
        return False

    def _http_stream_completion(
        self, 
        url: str, 
        body: Dict[str, Any], 
        tag: str,
        messages: Optional[List[Dict[str, Any]]] = None,
        quiet: bool = False,
        json_mode: Optional[bool] = None,
    ) -> str:
        """
        HTTP 백엔드로 스트리밍 요청을 보내고, 실시간으로 토큰을 출력하며 전체 텍스트를 반환한다.
        llama-server의 SSE(Server-Sent Events) 스트리밍을 처리한다.
        
        Args:
            url: API endpoint
            body: Request body
            tag: Log tag
            messages: Chat messages (for token estimation if server doesn't provide usage)
        """
        import time as _time
        import json as _json
        
        if json_mode is None:
            json_mode = bool(((body or {}).get("response_format") or {}).get("type") == "json_object")

        # body를 복사하여 stream 옵션 추가 (원본 수정 방지)
        stream_body = dict(body)
        stream_body["stream"] = True
        stream_body = self._replace_lone_surrogates(stream_body)
        _start = _time.time()
        ts = self._timestamp()
        print(f"[{ts}][llm-stream] {tag} 토큰 생성 시작...", file=sys.stderr, flush=True)
        _emit_llm_stream_event("queued", tag)
        
        acc: List[str] = []
        token_count = 0
        last_usage = None
        last_model = None
        last_finish_reason = None
        product_stream = tag == "verifier_product_alignment"
        response_id = None
        indexed = None
        invalid_choice = False
        all_chunks: List[Dict[str, Any]] = []  # 모든 청크 저장 (디버깅용)
        first_token_at: Optional[float] = None
        last_chunk_at: Optional[float] = None
        last_progress_log_at = _start
        _llm_monitor_progress_at = 0.0
        _llm_monitor_ratio = _llm_tokens_per_char()
        sse_event_count = 0
        content_chunk_count = 0
        reasoning_chunk_count = 0
        whitespace_content_chunk_count = 0
        signal_chunk_count = 0
        last_signal_at: Optional[float] = None
        
        # ── 반복 루프 다계층 방어 ──
        loop_detected = False
        # vLLM의 provider-reported usage는 보통 마지막 SSE 이벤트에만 실린다.
        # 의미 출력을 고정한 뒤 곧바로 소켓을 닫으면 그 마지막 이벤트를 놓쳐
        # ESTIMATED로 강등된다. 반환 텍스트는 고정한 그대로 두고 usage만 읽는
        # drain-only 상태를 별도로 둔다.
        _usage_drain_active = False
        _usage_drain_complete = False
        _usage_drain_reason: Optional[str] = None
        _usage_drain_started_at: Optional[float] = None
        _usage_drain_last_progress_at: Optional[float] = None
        _stream_options = stream_body.get("stream_options")
        _include_usage_requested = bool(
            isinstance(_stream_options, dict) and _stream_options.get("include_usage")
        )
        _hard_cap_usage_drain_env = os.getenv("LLM_DRAIN_USAGE_AFTER_HARD_CAP")
        if _hard_cap_usage_drain_env is None:
            _hard_cap_usage_drain_enabled = _include_usage_requested
        else:
            _hard_cap_usage_drain_enabled = (
                _include_usage_requested
                and _hard_cap_usage_drain_env.strip().lower() in {"1", "true", "yes", "on"}
            )
        # 반복 감지 early-stop은 기본 enabled이지만, include_usage를 요청하지 않은
        # 제공자에는 drain을 시작하지 않는다. 명시적인 0은 kill switch다.
        _early_stop_usage_drain_env = os.getenv("LLM_DRAIN_USAGE_AFTER_EARLY_STOP")
        if _early_stop_usage_drain_env is None:
            _early_stop_usage_drain_enabled = _include_usage_requested
        else:
            _early_stop_usage_drain_enabled = (
                _include_usage_requested
                and _early_stop_usage_drain_env.strip().lower() in {"1", "true", "yes", "on"}
            )
        _usage_drain_capture_finish_reason = False

        def _begin_usage_drain(
            reason: str,
            *,
            enabled: bool,
            capture_finish_reason: bool = False,
        ) -> None:
            nonlocal loop_detected, _usage_drain_active, _usage_drain_reason
            nonlocal _usage_drain_started_at
            nonlocal _usage_drain_last_progress_at
            nonlocal _usage_drain_capture_finish_reason
            loop_detected = True
            if not enabled:
                return
            _usage_drain_active = True
            _usage_drain_reason = reason
            _usage_drain_capture_finish_reason = capture_finish_reason
            _usage_drain_started_at = _time.monotonic()
            _usage_drain_last_progress_at = _usage_drain_started_at
            ts_drain = self._timestamp()
            print(
                f"\n[{ts_drain}][llm-stream] {tag} 의미 출력 고정 후 provider usage drain 시작 "
                f"(reason={_usage_drain_reason}, "
                f"signal_idle_limit={_USAGE_DRAIN_SIGNAL_IDLE_TIMEOUT_S:.2f}s, "
                f"absolute_limit={_USAGE_DRAIN_MAX_SECONDS:.2f}s)",
                file=sys.stderr,
                flush=True,
            )
        try:
            _ACC_HARD_CAP = int(os.getenv("LLM_ACC_HARD_CAP", "131000"))
        except (ValueError, TypeError):
            _ACC_HARD_CAP = 131000    # 누적 문자 하드캡 (vLLM --max-model-len 131072 대응)
        _TEXT_CHECK_INTERVAL = 40     # 40토큰마다 텍스트 레벨 반복 검사
        # 패턴 길이별 임계값: 짧은 패턴은 JSON 구조상 정상 반복될 수 있어 관대하게
        _TEXT_REPEAT_THRESHOLDS = {8: 15, 15: 10, 30: 7, 60: 6, 120: 5}
        # URL/퍼센트인코딩 조각은 정상적으로 길게 반복될 수 있어 훨씬 느슨하게 본다.
        _URL_REPEAT_THRESHOLD = 200
        # JSON value 리터럴 패턴: 이것들로 끝나는 짧은 패턴은 정상 JSON 구조
        _JSON_VALUE_SUFFIXES = ('null', 'false', 'true', '0', '0.0')
        _last_text_check_count = 0    # 마지막 텍스트 검사 시 토큰 카운트
        # JSON 객체 반복 감지: 첫 완전 JSON 형성 후 또 {가 오면 반복
        _json_depth = 0               # 현재 JSON 중괄호 깊이
        _json_started = False         # 첫 { 발견 여부
        _json_in_string = False       # JSON 문자열 내부인지
        _json_escape = False          # 이스케이프 문자 처리
        _json_complete_pos = -1       # 첫 완전 JSON 객체 완료 위치
        _json_complete_at: Optional[float] = None
        _json_complete_event_count = 0
        _json_complete_piece_count = 0
        _post_json_piece_count = 0
        _post_json_char_count = 0
        _post_json_first_logged = False
        _post_json_tail = ""
        try:
            _STREAM_GAP_WARN_S = float(os.getenv("LLM_STREAM_GAP_WARN_SECONDS", "30"))
        except (ValueError, TypeError):
            _STREAM_GAP_WARN_S = 30.0
        try:
            _STREAM_PROGRESS_INTERVAL_S = float(os.getenv("LLM_STREAM_PROGRESS_INTERVAL_SECONDS", "15"))
        except (ValueError, TypeError):
            _STREAM_PROGRESS_INTERVAL_S = 15.0
        try:
            _STREAM_PROGRESS_MIN_CHUNKS = int(os.getenv("LLM_STREAM_PROGRESS_MIN_CHUNKS", "200"))
        except (ValueError, TypeError):
            _STREAM_PROGRESS_MIN_CHUNKS = 200

        def _stream_timeout_env(name: str) -> Optional[float]:
            raw = os.getenv(name)
            if raw is None:
                return None
            try:
                value = float(raw)
            except (ValueError, TypeError):
                return None
            return value if value > 0 else None

        _STREAM_FIRST_TOKEN_TIMEOUT_S = _stream_timeout_env("LLM_STREAM_FIRST_TOKEN_TIMEOUT_SECONDS")
        _STREAM_IDLE_TIMEOUT_S = _stream_timeout_env("LLM_STREAM_IDLE_TIMEOUT_SECONDS")
        _STREAM_SIGNAL_IDLE_TIMEOUT_S = _stream_timeout_env("LLM_STREAM_SIGNAL_IDLE_TIMEOUT_SECONDS")
        _USAGE_DRAIN_SIGNAL_IDLE_TIMEOUT_S = (
            _stream_timeout_env("LLM_USAGE_DRAIN_SIGNAL_IDLE_TIMEOUT_SECONDS")
            or 30.0
        )
        _USAGE_DRAIN_MAX_SECONDS = (
            _stream_timeout_env("LLM_USAGE_DRAIN_MAX_SECONDS")
            or 60.0
        )
        if _STREAM_SIGNAL_IDLE_TIMEOUT_S is None:
            _STREAM_SIGNAL_IDLE_TIMEOUT_S = _STREAM_IDLE_TIMEOUT_S
        _stream_read_timeout_candidates = [
            value
            for value in (
                _STREAM_FIRST_TOKEN_TIMEOUT_S,
                _STREAM_IDLE_TIMEOUT_S,
                _STREAM_SIGNAL_IDLE_TIMEOUT_S,
            )
            if value is not None
        ]
        _stream_timeout: float | httpx.Timeout = self.timeout_s
        if _stream_read_timeout_candidates:
            _stream_read_timeout_s = min([self.timeout_s, *_stream_read_timeout_candidates])
            _stream_timeout = httpx.Timeout(self.timeout_s, read=_stream_read_timeout_s)

        def _record_stream_signal(kind: str, now: float) -> None:
            nonlocal first_token_at, last_signal_at, signal_chunk_count
            signal_chunk_count += 1
            last_signal_at = now
            if first_token_at is None:
                first_token_at = now
                ts_ttft = self._timestamp()
                print(
                    f"[{ts_ttft}][llm-stream] {tag} TTFT={first_token_at - _start:.2f}s "
                    f"({kind} first signal, events={sse_event_count})",
                    file=sys.stderr,
                    flush=True,
                )
        
        _usage_drain_queue: Optional[queue.Queue[tuple[str, Any]]] = None
        _usage_drain_stop_event = threading.Event()
        _usage_drain_thread: Optional[threading.Thread] = None
        _usage_drain_usage_seen = False
        _usage_drain_cleanup_status = "NOT_ATTEMPTED"
        _usage_drain_read_deadline_armed = threading.Event()

        class _UsageDrainStreamContext:
            """하드캡 뒤 response close 소유권을 drain reader에 넘기는 래퍼."""

            def __init__(self, inner: Any) -> None:
                self._inner = inner
                self._lock = threading.Lock()
                self._delegated = False
                self._closed = False

            def __enter__(self) -> Any:
                return self._inner.__enter__()

            def delegate_close(self) -> None:
                with self._lock:
                    if not self._closed:
                        self._delegated = True

            def close_from_drain(self) -> None:
                with self._lock:
                    if self._closed:
                        return
                    self._closed = True
                try:
                    self._inner.__exit__(None, None, None)
                except Exception as exc:
                    ts_close = self_outer._timestamp()
                    print(
                        f"\n[{ts_close}][llm-warn] {tag} provider usage drain "
                        f"response close 실패: {type(exc).__name__}: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )

            def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
                with self._lock:
                    if self._delegated or self._closed:
                        return False
                    self._closed = True
                return bool(self._inner.__exit__(exc_type, exc, tb))

        self_outer = self
        _stream_context: Optional[_UsageDrainStreamContext] = None

        def _stream_admitted() -> None:
            nonlocal _start, last_progress_log_at
            # 로컬 대기를 서버의 첫 토큰 지연으로 세어 정상 응답을 버리지 않는다.
            _start = _time.time()
            last_progress_log_at = _start
            _emit_llm_stream_event("start", tag)

        try:
            # SSE 이벤트를 처리할 때 httpx 스트림을 iter_text()로 읽는다.
            _stream_context = _UsageDrainStreamContext(
                _model_http_stream("POST", url, on_admitted=_stream_admitted,
                                   json=stream_body, timeout=_stream_timeout)
            )
            with _stream_context as response:
                response.raise_for_status()

                def _abort_usage_drain_transport() -> None:
                    """response lock을 거치지 않고 blocked recv를 깨우는 bounded cleanup."""
                    nonlocal _usage_drain_cleanup_status
                    if _usage_drain_read_deadline_armed.is_set():
                        # reader가 유한 read 뒤 같은 스레드에서 닫는다. 다른 스레드의
                        # blocked recv에 shutdown/close를 겹치지 않는다.
                        _usage_drain_cleanup_status = "READ_DEADLINE_PENDING"
                        return
                    try:
                        extensions = getattr(response, "extensions", {})
                        network_stream = (
                            extensions.get("network_stream")
                            if isinstance(extensions, dict)
                            else None
                        )
                        raw_socket = None
                        get_extra_info = getattr(network_stream, "get_extra_info", None)
                        if callable(get_extra_info):
                            raw_socket = get_extra_info("socket")
                        if raw_socket is not None and hasattr(raw_socket, "shutdown"):
                            raw_socket.shutdown(socket.SHUT_RDWR)
                            _usage_drain_cleanup_status = "RAW_SOCKET_SHUTDOWN"
                        elif network_stream is not None and callable(
                            getattr(network_stream, "close", None)
                        ):
                            network_stream.close()
                            _usage_drain_cleanup_status = "NETWORK_STREAM_CLOSE"
                        else:
                            _usage_drain_cleanup_status = "TRANSPORT_HANDLE_UNAVAILABLE"
                    except Exception as exc:
                        _usage_drain_cleanup_status = (
                            f"TRANSPORT_ABORT_FAILED:{type(exc).__name__}"
                        )
                    ts_abort = self._timestamp()
                    print(
                        f"\n[{ts_abort}][llm-stream] {tag} provider usage drain "
                        f"bounded transport cleanup={_usage_drain_cleanup_status}",
                        file=sys.stderr,
                        flush=True,
                    )
                
                # SSE 버퍼: 줄 단위로 누적
                buffer = ""
                _stream_text_iterator = iter(response.iter_text())

                def _enqueue_usage_drain(kind: str, payload: Any) -> bool:
                    assert _usage_drain_queue is not None
                    while not _usage_drain_stop_event.is_set():
                        try:
                            _usage_drain_queue.put((kind, payload), timeout=0.05)
                            return True
                        except queue.Full:
                            continue
                    return False

                def _arm_usage_drain_read_deadline() -> Callable[[], None]:
                    """reader가 다음 read를 시작하기 전에만 제한 시간을 설치한다."""
                    extensions = getattr(response, "extensions", {})
                    network_stream = extensions.get("network_stream") if isinstance(extensions, dict) else None
                    if network_stream is None or extensions.get("http_version") == b"HTTP/2":
                        return lambda: None
                    assert _usage_drain_started_at is not None
                    deadline = _usage_drain_started_at + _USAGE_DRAIN_MAX_SECONDS

                    def read_timeout(original: Optional[float]) -> float:
                        remaining = deadline - _time.monotonic()
                        if remaining <= 0:
                            raise httpx.ReadTimeout(f"{tag} provider usage drain read deadline")
                        limit = min(_USAGE_DRAIN_SIGNAL_IDLE_TIMEOUT_S, remaining)
                        return min(limit, original) if original is not None else limit

                    original_read = getattr(network_stream, "read", None)
                    if callable(original_read):
                        # httpcore는 read마다 timeout을 다시 설정한다. 이 response의
                        # stream 인스턴스만 감싸고 reader 종료 전에 원래 속성을 복구한다.
                        missing = object()
                        previous = getattr(network_stream, "__dict__", {}).get("read", missing)

                        def bounded_read(max_bytes: int, timeout: Optional[float] = None) -> bytes:
                            return original_read(max_bytes, timeout=read_timeout(timeout))

                        try:
                            network_stream.read = bounded_read
                        except (AttributeError, TypeError):
                            return lambda: None

                        def restore() -> None:
                            if previous is missing:
                                del network_stream.read
                            else:
                                network_stream.read = previous

                        _usage_drain_read_deadline_armed.set()
                        return restore

                    # network_stream.read가 없는 socket 기반 adapter도 reader 진입 전에
                    # 유한 timeout을 설정할 수 있다. 이 경로는 다른 스레드의 recv를 건드리지 않는다.
                    get_info = getattr(network_stream, "get_extra_info", None)
                    raw_socket = get_info("socket") if callable(get_info) else None
                    if isinstance(raw_socket, socket.socket):
                        original_timeout = raw_socket.gettimeout()
                        raw_socket.settimeout(read_timeout(original_timeout))
                        _usage_drain_read_deadline_armed.set()
                        return lambda: raw_socket.settimeout(original_timeout)
                    return lambda: None

                def _pump_usage_drain() -> None:
                    assert _usage_drain_queue is not None
                    restore_read = lambda: None
                    try:
                        restore_read = _arm_usage_drain_read_deadline()
                        for drain_chunk in _stream_text_iterator:
                            if not _enqueue_usage_drain("chunk", drain_chunk):
                                return
                    except BaseException as exc:
                        _enqueue_usage_drain("error", exc)
                    else:
                        _enqueue_usage_drain("eof", None)
                    finally:
                        try:
                            restore_read()
                        except (AttributeError, OSError):
                            # 이미 닫힌 소켓이나 adapter 속성의 복구 실패도 context close를 막지 않는다.
                            pass
                        finally:
                            assert _stream_context is not None
                            _stream_context.close_from_drain()

                while True:
                    if _usage_drain_complete:
                        break
                    if loop_detected and not _usage_drain_active:
                        break
                    if _usage_drain_active:
                        if _usage_drain_started_at is None:
                            raise RuntimeError("usage drain start time is missing")
                        if _usage_drain_queue is None:
                            # provider가 tail을 과도하게 밀어도 메모리를 무제한 사용하지
                            # 않도록 reader와 parser 사이를 작게 backpressure 한다.
                            _usage_drain_queue = queue.Queue(maxsize=256)
                            _usage_drain_thread = threading.Thread(
                                target=_pump_usage_drain,
                                name=f"llm-usage-drain-{tag}",
                                daemon=True,
                            )
                            # 여기부터 response close는 reader가 담당한다. 메인 스레드가
                            # timeout 뒤 with.__exit__에서 같은 스트림 lock을 기다리는
                            # 교착을 막는다.
                            _stream_context.delegate_close()
                            try:
                                ts_reader = self._timestamp()
                                print(
                                    f"\n[{ts_reader}][llm-stream] {tag} provider usage "
                                    "drain reader thread 시작 요청",
                                    file=sys.stderr,
                                    flush=True,
                                )
                                _usage_drain_thread.start()
                                ts_reader = self._timestamp()
                                print(
                                    f"[{ts_reader}][llm-stream] {tag} provider usage "
                                    "drain reader thread 시작 완료",
                                    file=sys.stderr,
                                    flush=True,
                                )
                            except BaseException:
                                _stream_context.close_from_drain()
                                raise
                        _drain_elapsed = _time.monotonic() - _usage_drain_started_at
                        _drain_now = _time.monotonic()
                        if (
                            _usage_drain_last_progress_at is not None
                            and (_drain_now - _usage_drain_last_progress_at) >= 15.0
                        ):
                            ts_progress = self._timestamp()
                            print(
                                f"\n[{ts_progress}][llm-stream] … {tag} provider usage drain 진행중 "
                                f"(elapsed={_drain_elapsed:.2f}s, "
                                f"queue_size={_usage_drain_queue.qsize()}, "
                                f"reader_alive={bool(_usage_drain_thread and _usage_drain_thread.is_alive())})",
                                file=sys.stderr,
                                flush=True,
                            )
                            _usage_drain_last_progress_at = _drain_now
                        _drain_remaining = _USAGE_DRAIN_MAX_SECONDS - _drain_elapsed
                        if _drain_remaining <= 0:
                            _abort_usage_drain_transport()
                            raise httpx.ReadTimeout(
                                f"{tag} provider usage drain absolute timeout after "
                                f"{_drain_elapsed:.2f}s (limit={_USAGE_DRAIN_MAX_SECONDS:.2f}s)"
                            )
                        try:
                            _drain_kind, _drain_payload = _usage_drain_queue.get(
                                timeout=min(
                                    _USAGE_DRAIN_SIGNAL_IDLE_TIMEOUT_S,
                                    _drain_remaining,
                                )
                            )
                        except queue.Empty as exc:
                            _drain_elapsed = _time.monotonic() - _usage_drain_started_at
                            if _drain_elapsed >= _USAGE_DRAIN_MAX_SECONDS:
                                _abort_usage_drain_transport()
                                raise httpx.ReadTimeout(
                                    f"{tag} provider usage drain absolute timeout after "
                                    f"{_drain_elapsed:.2f}s "
                                    f"(limit={_USAGE_DRAIN_MAX_SECONDS:.2f}s)"
                                ) from exc
                            _abort_usage_drain_transport()
                            raise httpx.ReadTimeout(
                                f"{tag} provider usage drain signal idle timeout after "
                                f"{_drain_elapsed:.2f}s "
                                f"(limit={_USAGE_DRAIN_SIGNAL_IDLE_TIMEOUT_S:.2f}s)"
                            ) from exc
                        if _drain_kind == "error":
                            if isinstance(_drain_payload, BaseException):
                                raise _drain_payload
                            raise RuntimeError("usage drain pump returned an invalid error")
                        if _drain_kind == "eof":
                            ts_drain = self._timestamp()
                            print(
                                f"\n[{ts_drain}][llm-warn] {tag} provider usage drain EOF; "
                                "기존 ESTIMATED fail-close 유지",
                                file=sys.stderr,
                                flush=True,
                            )
                            break
                        text_chunk = str(_drain_payload)
                    else:
                        try:
                            text_chunk = next(_stream_text_iterator)
                        except StopIteration:
                            break
                    _chunk_now = _time.time()
                    if not _usage_drain_active and (
                        last_signal_at is not None
                        and _STREAM_SIGNAL_IDLE_TIMEOUT_S is not None
                        and (_chunk_now - last_signal_at) >= _STREAM_SIGNAL_IDLE_TIMEOUT_S
                    ):
                        _signal_gap = _chunk_now - last_signal_at
                        if _json_complete_pos >= 0:
                            ts_signal = self._timestamp()
                            print(
                                f"\n[{ts_signal}][llm-stream] [WARN] {tag} JSON 완성 후 의미 토큰 공백 "
                                f"{_signal_gap:.2f}s 감지, 완성 JSON 보존 후 조기 종료 "
                                f"(limit={_STREAM_SIGNAL_IDLE_TIMEOUT_S:.2f}s, "
                                f"events={sse_event_count}, content_chunks={content_chunk_count}, "
                                f"whitespace_content_chunks={whitespace_content_chunk_count}, "
                                f"signals={signal_chunk_count})",
                                file=sys.stderr,
                                flush=True,
                            )
                            loop_detected = True
                            break
                        raise httpx.ReadTimeout(
                            f"{tag} stream signal idle timeout after {_signal_gap:.2f}s "
                            f"(limit={_STREAM_SIGNAL_IDLE_TIMEOUT_S:.2f}s, "
                            f"events={sse_event_count}, content_chunks={content_chunk_count}, "
                            f"whitespace_content_chunks={whitespace_content_chunk_count}, "
                            f"signals={signal_chunk_count})"
                        )
                    if not _usage_drain_active and last_chunk_at is not None:
                        _gap = _chunk_now - last_chunk_at
                        if _gap >= _STREAM_GAP_WARN_S:
                            ts_gap = self._timestamp()
                            print(
                                f"[{ts_gap}][llm-stream] {tag} 청크 공백 {_gap:.2f}s 후 수신 재개 "
                                f"(events={sse_event_count}, content_chunks={content_chunk_count}, "
                                f"reasoning_chunks={reasoning_chunk_count}, pieces={token_count})",
                                file=sys.stderr,
                                flush=True,
                            )
                        if _STREAM_IDLE_TIMEOUT_S is not None and _gap >= _STREAM_IDLE_TIMEOUT_S:
                            raise httpx.ReadTimeout(
                                f"{tag} stream idle timeout after {_gap:.2f}s "
                                f"(limit={_STREAM_IDLE_TIMEOUT_S:.2f}s)"
                            )
                    last_chunk_at = _chunk_now
                    if (
                        not _usage_drain_active
                        and (_chunk_now - _llm_monitor_progress_at) >= _LLM_MONITOR_PROGRESS_INTERVAL_S
                    ):
                        _llm_monitor_progress_at = _chunk_now
                        _llm_monitor_chars = sum(len(s) for s in acc)
                        _emit_llm_stream_event(
                            "progress",
                            tag,
                            tokens=_estimate_stream_tokens(
                                _llm_monitor_chars, reasoning_chunk_count, token_count, _llm_monitor_ratio
                            ),
                            chars=_llm_monitor_chars,
                            elapsed_s=round(_chunk_now - _start, 3),
                            ttft_s=(round(first_token_at - _start, 3) if first_token_at is not None else None),
                        )
                    if not _usage_drain_active and (
                        first_token_at is None
                        and _STREAM_FIRST_TOKEN_TIMEOUT_S is not None
                        and (_chunk_now - _start) >= _STREAM_FIRST_TOKEN_TIMEOUT_S
                    ):
                        raise httpx.ReadTimeout(
                            f"{tag} stream first-token timeout after {_chunk_now - _start:.2f}s "
                            f"(limit={_STREAM_FIRST_TOKEN_TIMEOUT_S:.2f}s)"
                        )
                    buffer += text_chunk
                    
                    # 줄 단위로 처리 (SSE는 \n 또는 \r\n으로 구분)
                    while "\n" in buffer:
                        line, buffer = buffer.split("\n", 1)
                        line = line.strip()
                        
                        if not line:
                            continue
                        
                        # SSE format: "data: {...}" 또는 "data:{...}"
                        if line.startswith("data:"):
                            sse_event_count += 1
                            data_str = line[5:].strip()  # "data:" 이후
                            if data_str == "[DONE]":
                                break
                            if not data_str:
                                continue
                            try:
                                if product_stream:
                                    chunk = _product_envelope(data_str, stream=True)
                                    if chunk is None:
                                        invalid_choice = True
                                        continue
                                    chunk_id = chunk.get("id", "")
                                    if (not isinstance(chunk_id, str)
                                            or (chunk_id and response_id and chunk_id != response_id)):
                                        invalid_choice = True
                                        continue
                                    response_id = chunk_id or response_id
                                else:
                                    chunk = _json.loads(data_str)
                                if not _usage_drain_active:
                                    all_chunks.append(chunk)  # 의미 처리 청크만 저장
                                if (
                                    not _usage_drain_active
                                    and isinstance(chunk, dict)
                                    and chunk.get("model")
                                ):
                                    last_model = str(chunk.get("model"))
                                
                                # usage 정보 추출 (마지막 청크 또는 중간 청크에 포함될 수 있음)
                                _usage_in_chunk = isinstance(chunk, dict) and "usage" in chunk
                                if _usage_in_chunk:
                                    last_usage = chunk["usage"]
                                    if _usage_drain_active:
                                        _usage_drain_usage_seen = True
                                    if self.print_timings:
                                        ts_debug = self._timestamp()
                                        print(f"\n[{ts_debug}][llm-debug] usage 발견: {last_usage}", file=sys.stderr, flush=True)
                                
                                # finish_reason은 의미 출력과 별개인 provider 종료 메타데이터다.
                                # hardcap은 출력을 고정하는 기존 계약을 유지하고, 반복 감지 early-stop의
                                # drain만 tail의 non-null 값을 보존한다.
                                choices = chunk.get("choices", [])
                                if product_stream and choices != []:
                                    choice = _single_product_choice(choices)
                                    # 사용량은 끝까지 읽되, 응답이 섞였거나 스트림이 닫힌 뒤의 stop은 인정하지 않는다.
                                    if (choice is None or last_finish_reason is not None
                                            or (indexed is not None and indexed != ("index" in choice))):
                                        invalid_choice = True
                                        continue
                                    indexed = "index" in choice
                                if choices and (
                                    not _usage_drain_active
                                    or _usage_drain_capture_finish_reason
                                ):
                                    fr = choices[0].get("finish_reason")
                                    if fr is not None:
                                        last_finish_reason = str(fr)
                                if _usage_drain_active:
                                    if _usage_drain_usage_seen:
                                        _usage_drain_complete = True
                                        ts_drain = self._timestamp()
                                        print(
                                            f"\n[{ts_drain}][llm-stream] [OK] {tag} provider usage drain 완료 "
                                            f"(reason={_usage_drain_reason})",
                                            file=sys.stderr,
                                            flush=True,
                                        )
                                        break
                                    # 고정한 뒤 들어온 reasoning/content는 반환값·파서·token_count에
                                    # 절대 반영하지 않는다. 다음 SSE 이벤트에서 usage만 찾는다.
                                    continue
                                if choices:
                                    delta = choices[0].get("delta", {})
                                    # reasoning_content 먼저 출력 (--reasoning-format deepseek 사용 시)
                                    reasoning = delta.get("reasoning_content", "")
                                    if reasoning:
                                        reasoning_chunk_count += 1
                                        if reasoning.strip():
                                            _record_stream_signal("reasoning", _chunk_now)
                                        # reasoning은 출력만 하고 acc에는 추가하지 않음 (최종 JSON에 포함 안됨)
                                        token_count += 1
                                        if not quiet:
                                            print(reasoning, end="", file=sys.stderr, flush=True)
                                    # content 출력
                                    piece = delta.get("content", "")
                                    if piece:
                                        _json_was_complete = _json_complete_pos >= 0
                                        _acc_len_before_piece = sum(len(s) for s in acc)
                                        content_chunk_count += 1
                                        if piece.strip():
                                            _record_stream_signal("content", _chunk_now)
                                        else:
                                            whitespace_content_chunk_count += 1
                                        acc.append(piece)
                                        token_count += 1
                                        if not quiet:
                                            print(piece, end="", file=sys.stderr, flush=True)

                                        _now = _time.time()
                                        if (
                                            (_now - last_progress_log_at) >= _STREAM_PROGRESS_INTERVAL_S
                                            and (content_chunk_count + reasoning_chunk_count) >= _STREAM_PROGRESS_MIN_CHUNKS
                                        ):
                                            ts_prog = self._timestamp()
                                            print(
                                                f"\n[{ts_prog}][llm-stream] … {tag} 진행중 "
                                                f"(elapsed={_now - _start:.2f}s, events={sse_event_count}, "
                                                f"content_chunks={content_chunk_count}, reasoning_chunks={reasoning_chunk_count}, "
                                                f"pieces={token_count}, acc_chars={sum(len(s) for s in acc):,})",
                                                file=sys.stderr,
                                                flush=True,
                                            )
                                            last_progress_log_at = _now
                                        
                                        # ── 다계층 반복 루프 방어 ──
                                        
                                        # (0) JSON 객체 반복 감지 (대규모 JSON 통째 반복 방어)
                                        for _idx, _ch in enumerate(piece):
                                            if _json_escape:
                                                _json_escape = False
                                                continue
                                            if _ch == '\\' and _json_in_string:
                                                _json_escape = True
                                                continue
                                            if _ch == '"':
                                                _json_in_string = not _json_in_string
                                                continue
                                            if _json_in_string:
                                                continue
                                            if _ch == '{':
                                                if not _json_started:
                                                    _json_started = True
                                                if _json_complete_pos >= 0:
                                                    # 이미 완전한 JSON이 형성된 후 새 {가 시작됨 → 반복
                                                    _acc_len_now = sum(len(s) for s in acc)
                                                    ts = self._timestamp()
                                                    print(
                                                        f"\n[{ts}][llm-stream] [WARN] JSON 객체 반복 감지 "
                                                        f"(첫 객체 {_json_complete_pos}자에서 완료, "
                                                        f"총 {_acc_len_now}자), 조기 종료",
                                                        file=sys.stderr, flush=True,
                                                    )
                                                    _begin_usage_drain(
                                                        "JSON_OBJECT_REPEAT",
                                                        enabled=_early_stop_usage_drain_enabled,
                                                        capture_finish_reason=True,
                                                    )
                                                    break
                                                _json_depth += 1
                                            elif _ch == '}':
                                                _json_depth -= 1
                                                if _json_depth == 0 and _json_started and _json_complete_pos < 0:
                                                    _json_complete_pos = _acc_len_before_piece + _idx + 1
                                                    _json_complete_at = _time.time()
                                                    _json_complete_event_count = sse_event_count
                                                    _json_complete_piece_count = token_count
                                                    ts_json = self._timestamp()
                                                    print(
                                                        f"\n[{ts_json}][llm-stream] [OK] {tag} 첫 JSON 완성 "
                                                        f"(elapsed={_json_complete_at - _start:.2f}s, "
                                                        f"events={_json_complete_event_count}, pieces={_json_complete_piece_count}, "
                                                        f"chars={_json_complete_pos:,})",
                                                        file=sys.stderr,
                                                        flush=True,
                                                    )
                                        if loop_detected:
                                            break

                                        _post_json_fragment = ""
                                        if _json_complete_pos >= 0:
                                            _offset_in_piece = max(0, _json_complete_pos - _acc_len_before_piece)
                                            if _offset_in_piece < len(piece):
                                                _post_json_fragment = piece[_offset_in_piece:]
                                        if _json_was_complete or _post_json_fragment:
                                            _fragment = _post_json_fragment if _post_json_fragment else piece
                                            _sig_fragment = _fragment.strip()
                                            if _sig_fragment:
                                                _post_json_piece_count += 1
                                                _post_json_char_count += len(_sig_fragment)
                                                _post_json_tail = ("".join(([_post_json_tail, _sig_fragment])))[-400:]
                                                _abort_reason = self._should_abort_after_json_continuation(
                                                    json_mode=bool(json_mode),
                                                    post_json_piece_count=_post_json_piece_count,
                                                    post_json_char_count=_post_json_char_count,
                                                    fragment=_sig_fragment,
                                                )
                                                if _abort_reason:
                                                    ts_abort = self._timestamp()
                                                    print(
                                                        f"\n[{ts_abort}][llm-stream] [WARN] {tag} JSON 후속 생성 차단 "
                                                        f"({_abort_reason})",
                                                        file=sys.stderr,
                                                        flush=True,
                                                    )
                                                    _begin_usage_drain(
                                                        f"JSON_CONTINUATION:{_abort_reason}",
                                                        enabled=_early_stop_usage_drain_enabled,
                                                        capture_finish_reason=True,
                                                    )
                                            if not _post_json_first_logged:
                                                ts_post_json = self._timestamp()
                                                _since_complete = (
                                                    (_time.time() - _json_complete_at)
                                                    if _json_complete_at is not None
                                                    else 0.0
                                                )
                                                print(
                                                    f"\n[{ts_post_json}][llm-stream] [WARN] {tag} JSON 완성 후 추가 생성 시작 "
                                                    f"(since_complete={_since_complete:.2f}s, "
                                                    f"post_json_pieces={_post_json_piece_count}, "
                                                    f"post_json_chars={_post_json_char_count})",
                                                    file=sys.stderr,
                                                    flush=True,
                                                )
                                                _post_json_first_logged = True
                                        if loop_detected:
                                            break
                                        
                                        # (1) 누적 문자 하드캡
                                        _acc_len = sum(len(s) for s in acc)
                                        if _acc_len > _ACC_HARD_CAP:
                                            ts = self._timestamp()
                                            print(f"\n[{ts}][llm-stream] [WARN] 누적 출력 하드캡 초과 ({_acc_len:,}자 > {_ACC_HARD_CAP:,}), 조기 종료", file=sys.stderr, flush=True)
                                            _begin_usage_drain(
                                                "ACC_HARD_CAP",
                                                enabled=_hard_cap_usage_drain_enabled,
                                            )
                                            if _usage_drain_active:
                                                continue
                                            break
                                        
                                        # (2) 텍스트 레벨 반복 패턴 탐지 (N토큰마다)
                                        if token_count - _last_text_check_count >= _TEXT_CHECK_INTERVAL:
                                            _last_text_check_count = token_count
                                            _full = "".join(acc)
                                            _tail = _full[-800:] if len(_full) > 800 else _full
                                            if len(_tail) >= 100:
                                                _found_loop = False
                                                # 꼬리에서 다양한 길이의 부분문자열을 뽑아 전체에서 count
                                                for _plen in (8, 15, 30, 60, 120):
                                                    if _plen > len(_tail) // 3:
                                                        continue
                                                    # 꼬리 끝에서 패턴 후보 추출
                                                    _candidate = _tail[-_plen:]
                                                    # JSON 구조 문자(공백/따옴표/괄호/콜론/콤마)로만 구성된 패턴은 무시
                                                    _content_chars = _candidate.translate(str.maketrans('', '', ' \t\n\r"{}[]:,'))
                                                    if len(_content_chars) < max(2, _plen // 3):
                                                        continue
                                                    # JSON value 리터럴(null/false/true)로 끝나는 짧은 패턴은 정상 구조
                                                    _stripped_cand = _candidate.strip()
                                                    if _plen <= 15 and any(_stripped_cand.endswith(sv) for sv in _JSON_VALUE_SUFFIXES):
                                                        continue
                                                    _cnt = _tail.count(_candidate)
                                                    _threshold = _TEXT_REPEAT_THRESHOLDS.get(_plen, 5)
                                                    _cand_l = _candidate.lower()
                                                    _pct_cnt = _candidate.count("%")
                                                    _looks_urlish = (
                                                        ("http" in _cand_l)
                                                        or ("www." in _cand_l)
                                                        or (".com" in _cand_l)
                                                        or (".net" in _cand_l)
                                                        or ("viewimage.php" in _cand_l)
                                                        or ("%2f" in _cand_l)
                                                        or ("%3a" in _cand_l)
                                                        or ("%20" in _cand_l)
                                                        or (_pct_cnt >= max(2, _plen // 8))
                                                    )
                                                    if _looks_urlish:
                                                        _threshold = max(_threshold, _URL_REPEAT_THRESHOLD)
                                                    if _cnt >= _threshold:
                                                        ts = self._timestamp()
                                                        _show = _candidate[:30].replace('\n', '\\n')
                                                        print(f"\n[{ts}][llm-stream] [WARN] 텍스트 반복 감지 ('{_show}' x{_cnt}, 패턴{_plen}자), 조기 종료", file=sys.stderr, flush=True)
                                                        _found_loop = True
                                                        break
                                                if _found_loop:
                                                    _begin_usage_drain(
                                                        "TEXT_REPEAT",
                                                        enabled=_early_stop_usage_drain_enabled,
                                                        capture_finish_reason=True,
                                                    )
                                                    break
                            except _json.JSONDecodeError:
                                if product_stream:
                                    invalid_choice = True
                                continue
        except Exception as e:
            ts = self._timestamp()
            if _usage_drain_active:
                # 의미 결과는 이미 기존 조기 종료 지점에서 확정됐다. usage drain 실패가
                # 종류와 무관하게 동일 요청의 재실행으로 번지지 않게 하고, 아래 기존
                # ESTIMATED fail-close를 그대로 사용한다. KeyboardInterrupt/SystemExit 같은
                # BaseException은 이 경로가 잡지 않으므로 정상적으로 전파된다.
                print(
                    f"\n[{ts}][llm-warn] {tag} provider usage drain 실패; "
                    f"기존 ESTIMATED fail-close 유지 "
                    f"(cleanup={_usage_drain_cleanup_status}): "
                    f"{type(e).__name__}: {e}",
                    file=sys.stderr,
                    flush=True,
                )
            else:
                print(f"\n[{ts}][llm-error] HTTP 스트리밍 오류: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
                _emit_llm_stream_event("error", tag, error=type(e).__name__)
                raise
        finally:
            _usage_drain_stop_event.set()
            if (
                _usage_drain_thread is not None
                and _usage_drain_thread is not threading.current_thread()
                and _usage_drain_thread.is_alive()
            ):
                # response context가 먼저 닫혀 정상 httpx reader는 여기서 풀린다.
                # 임의 generator가 close를 무시하더라도 요청 반환은 이 짧은 best-effort
                # join보다 오래 막히지 않으며 daemon thread가 프로세스 종료를 막지 않는다.
                _usage_drain_thread.join(timeout=0.1)
        
        _elapsed = _time.time() - _start
        ts = self._timestamp()
        print(f"\n[{ts}][llm-stream] {tag} 완료 ({_elapsed:.2f}s)", file=sys.stderr, flush=True)
        if last_finish_reason:
            print(
                f"[{ts}][llm-stream] finish_reason={last_finish_reason}",
                file=sys.stderr,
                flush=True,
            )
            if last_finish_reason.lower() in {"length", "max_tokens"}:
                print(
                    f"[{ts}][llm-warn] 출력이 max_tokens 제한으로 종료됐을 가능성",
                    file=sys.stderr,
                    flush=True,
                )
        
        # compact JSON(줄바꿈 없음)으로 출력된 경우 pretty-print 재출력
        _raw = "".join(acc).strip()
        if json_mode and _json_complete_pos >= 0:
            _raw = self._trim_to_completed_json(_raw, _json_complete_pos)
        if _json_complete_pos >= 0:
            _post_json_tail_final = (_raw[_json_complete_pos:] if _json_complete_pos < len(_raw) else "")
            _post_json_tail_final = _post_json_tail_final[-400:]
            _json_complete_elapsed = (
                (_json_complete_at - _start)
                if _json_complete_at is not None
                else None
            )
            _json_summary = (
                f"[{ts}][llm-stream] {tag} JSON 이후 추가 생성 요약 "
                f"(post_json_pieces={_post_json_piece_count}, post_json_chars={_post_json_char_count}, "
                f"json_complete_chars={_json_complete_pos:,}, total_chars={len(_raw):,}, "
                f"json_complete_elapsed={_json_complete_elapsed:.2f}s)"
                if _json_complete_elapsed is not None
                else
                f"[{ts}][llm-stream] {tag} JSON 이후 추가 생성 요약 "
                f"(post_json_pieces={_post_json_piece_count}, post_json_chars={_post_json_char_count}, "
                f"json_complete_chars={_json_complete_pos:,}, total_chars={len(_raw):,})"
            )
            print(
                _json_summary,
                file=sys.stderr,
                flush=True,
            )
            if _post_json_tail_final:
                print(
                    f"[{ts}][llm-stream] {tag} post-JSON tail: {_post_json_tail_final[:400]}",
                    file=sys.stderr,
                    flush=True,
                )
        if _raw and "\n" not in _raw and _raw.startswith("{"):
            try:
                _parsed = _json.loads(_raw)
                _pretty = _json.dumps(_parsed, ensure_ascii=False, indent=2)
                print(f"[{ts}][llm-stream] (pretty-reprint)\n{_pretty}", file=sys.stderr, flush=True)
            except Exception:
                pass
        
        # usage 정보 처리 및 정규화
        if last_usage:
            # 서버에서 usage를 제공한 경우
            prompt_tokens = last_usage.get('prompt_tokens', 0)
            completion_tokens = last_usage.get('completion_tokens', token_count)
            total_tokens = last_usage.get('total_tokens', prompt_tokens + completion_tokens)
            
            if self.print_timings:
                print(f"[{ts}][llm-debug] 서버 제공 usage 사용: prompt={prompt_tokens}, completion={completion_tokens}", file=sys.stderr, flush=True)
        else:
            # 서버에서 usage를 제공하지 않은 경우 - 메시지 길이로 추정
            if messages:
                # 메시지 길이 기반 prompt_tokens 추정 (대략 3~4자 = 1토큰)
                prompt_chars = sum(len(m.get("content", "")) for m in messages)
                prompt_tokens = max(1, prompt_chars // 3)  # 최소 1 토큰
                if self.print_timings:
                    print(f"[{ts}][llm-debug] 메시지 길이 추정: {prompt_chars} chars ≈ {prompt_tokens} tokens", file=sys.stderr, flush=True)
            else:
                prompt_tokens = 0
                if self.print_timings:
                    print(f"[{ts}][llm-warn] 메시지 정보 없음, prompt_tokens=0", file=sys.stderr, flush=True)
            
            completion_tokens = token_count
            total_tokens = prompt_tokens + token_count
            
            if self.print_timings:
                print(f"[{ts}][llm-debug] 추정된 usage: prompt={prompt_tokens}, completion={completion_tokens}, total={total_tokens}", file=sys.stderr, flush=True)
                print(f"[{ts}][llm-debug] 수신한 청크 수: {len(all_chunks)}", file=sys.stderr, flush=True)
        
        # 정규화된 usage 저장
        self.last_usage = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
        }
        self.last_usage_provenance = (
            "PROVIDER_REPORTED" if last_usage else "ESTIMATED"
        )
        self.last_model = last_model
        self.last_finish_reason = None if invalid_choice else last_finish_reason
        if last_usage and not reasoning_chunk_count:
            _learn_llm_tokens_per_char(int(completion_tokens or 0), sum(len(s) for s in acc))
        _emit_llm_stream_event(
            "end",
            tag,
            tokens=token_count,
            elapsed_s=round(_elapsed, 3),
            ttft_s=(round(first_token_at - _start, 3) if first_token_at is not None else None),
            prompt_tokens=int(prompt_tokens or 0),
            completion_tokens=int(completion_tokens or 0),
            usage_source=("provider" if last_usage else "estimate"),
            finish_reason=last_finish_reason,
        )
        
        # 출력
        if self.print_timings:
            print(f"[{ts}][llm-usage] ── {tag} ──", file=sys.stderr, flush=True)
            print(f"  prompt_tokens: {prompt_tokens}", file=sys.stderr, flush=True)
            print(f"  completion_tokens: {completion_tokens}", file=sys.stderr, flush=True)
            print(f"  total_tokens: {total_tokens}", file=sys.stderr, flush=True)
            print(f"  elapsed: {_elapsed:.2f}s", file=sys.stderr, flush=True)
            if _elapsed > 0:
                print(f"  response_tok/s: {completion_tokens / _elapsed:.2f}", file=sys.stderr, flush=True)
                if prompt_tokens > 0:
                    print(f"  prompt_tok/s: {prompt_tokens / _elapsed:.2f}", file=sys.stderr, flush=True)
        return _raw

    def _resolve_expert_temperature(self, tag: str, temperature: Optional[float] = None) -> float:
        """전문가별 temperature 해석.
        
        우선순위: 직접 전달 > 환경변수 LLM_TEMP_{TAG} > 인스턴스 기본값
        예: tag="arbiter" → LLM_TEMP_ARBITER 환경변수 조회
        """
        if temperature is not None:
            return temperature
        env_key = f"LLM_TEMP_{tag.upper()}"
        env_val = os.getenv(env_key)
        if env_val is not None:
            try:
                return float(env_val)
            except ValueError:
                pass
        return self.temperature

    def _stream_chat_http(
        self,
        messages: List[Dict[str, Any]],
        tag: str = "expert",
        use_grammar: bool = True,
        max_tokens: Optional[int] = None,
        quiet: bool = False,
        temperature: Optional[float] = None,
        response_format: Optional[Dict[str, Any]] = None,
        seed: Optional[int] = None,
        enable_thinking: Optional[bool] = None,
        thinking_token_budget: Optional[int] = None,
    ) -> str:
        """
        Expert 시스템을 위한 범용 스트리밍 채팅 호출 (HTTP 및 Local 백엔드 모두 지원).
        
        Args:
            messages: [{"role": "system"|"user", "content": str}, ...]
            tag: 로그용 태그 (예: "gatekeeper", "decoder", ...)
            use_grammar: JSON object grammar 강제 여부
            max_tokens: 최대 토큰 수 (None이면 self.max_tokens 사용)
            temperature: 전문가별 temperature (None이면 LLM_TEMP_{TAG} → self.temperature 순 적용)
            response_format: 명시적 JSON Schema 등 response_format 오버라이드 (None이면 기본 동작 유지)
            seed: 결정적 생성용 seed 오버라이드 (None이면 생략)
            enable_thinking: 호출 단위 thinking 오버라이드 (None이면 self.enable_thinking 사용)
            
        Returns:
            LLM 응답 텍스트 (JSON 문자열)
        """
        self.last_usage = self.last_usage_provenance = self.last_finish_reason = None
        schema = response_format.get("json_schema") if isinstance(response_format, dict) else None
        name = schema.get("name") if isinstance(schema, dict) else None
        product = name == "m3_product_alignment"
        if product != (tag == "verifier_product_alignment"):
            raise ValueError("PRODUCT_TAG_SCHEMA")
        if product or name in ("m3_hybrid_t1_assessment", "m3_unified_evidence_v2_1"):
            if use_grammar is not True or type(temperature) not in (int, float) or temperature != 0:
                raise ValueError("UNBOUND_GENERATION")
            if product:
                if (enable_thinking is not True or type(thinking_token_budget) is not int
                        or thinking_token_budget != 1280 or type(max_tokens) is not int or max_tokens != 1536):
                    raise ValueError("UNBOUND_GENERATION")
                encoded = json.dumps(response_format, ensure_ascii=False, sort_keys=True,
                                     allow_nan=False, separators=(",", ":")).encode("utf-8")
                if hashlib.sha256(encoded).hexdigest() not in {
                    "3bb82b1d6cbfc0fdfc97558e14bd3070517044708666bd585fe457c685e5ee3c",
                    "c06a3be745a08e4c22eb275f4b2bd86c85b4b556a4744a5831baf2cf3ae870bc",
                }:
                    raise ValueError("PRODUCT_SCHEMA_DRIFT")
            elif enable_thinking is not False or thinking_token_budget is not None:
                raise ValueError("UNBOUND_GENERATION")

        def failed(exc):
            if product and getattr(getattr(exc, "response", None), "status_code", None) in (400, 422):
                raise exc
            return "{}"

        def content_of(data):
            try:
                if product:
                    choice = _single_product_choice(data["choices"])
                    if choice is None:
                        return "{}"
                    self.last_finish_reason = choice.get("finish_reason")
                    if self.last_finish_reason != "stop":
                        return "{}"
                else:
                    choice = data["choices"][0]
                return choice["message"]["content"]
            except (KeyError, IndexError):
                return "{}"

        # 전문가별 temperature 해석
        resolved_temp = self._resolve_expert_temperature(tag, temperature)
        resolved_thinking = self.enable_thinking if enable_thinking is None else bool(enable_thinking)
        messages = self._replace_lone_surrogates(messages)
        
        # Local 백엔드 처리
        if self.backend == "local":
            return self._stream_chat_local(messages, tag, use_grammar, max_tokens, temperature=resolved_temp)
        
        # HTTP 백엔드 처리
        url = f"{self.endpoint.rstrip('/')}/v1/chat/completions"
        resolved_response_format = (
            response_format
            if response_format is not None
            else ({"type": "json_object"} if (use_grammar and not resolved_thinking) else None)
        )
        body = {
            "model": self.model,
            "messages": messages,
            "temperature": resolved_temp,
            "top_p": self.top_p,
            "min_p": self.min_p,
            "repeat_penalty": self.repeat_penalty,
            "max_tokens": max_tokens if max_tokens is not None else self.max_tokens,
            # JSON output 강제 - thinking 활성화 시 response_format 사용 안 함 (충돌)
            # thinking이 활성화되면 <think>블록 + JSON을 출력하므로 후처리 필요
            "response_format": resolved_response_format,
            "seed": seed,
            # thinking 활성화 설정
            "enable_thinking": resolved_thinking,
            "chat_template_kwargs": {"enable_thinking": resolved_thinking},
            "thinking_token_budget": thinking_token_budget,
        }
        if self.server_type == "vllm":
            body["stream_options"] = {"include_usage": True}
        
        # body에서 None 값 제거
        body = {k: v for k, v in body.items() if v is not None}
        # 서빙 엔진별 파라미터 변환
        body = self._adapt_body_for_server(body)
        body = self._replace_lone_surrogates(body)
        
        # 토큰 수 추정 및 로그 출력
        total_chars = sum(len(msg.get("content", "")) for msg in messages)
        # 대략적인 토큰 수 추정: 한글은 ~2.5자/토큰, 영어는 ~4자/토큰
        # 보수적으로 2자/토큰으로 추정 (한글이 많으면 높게 나옴)
        estimated_tokens = total_chars // 2
        ts = self._timestamp()
        _temp_info = f" temp={resolved_temp}" if resolved_temp != self.temperature else ""
        _resolved_max_tokens = max_tokens if max_tokens is not None else self.max_tokens
        print(
            f"[{ts}][llm-context] {tag} 프롬프트: {total_chars:,}자 (~{estimated_tokens:,} 토큰 추정)"
            f"{_temp_info} max_tokens={_resolved_max_tokens}",
            file=sys.stderr,
            flush=True,
        )
        
        # 컨텍스트 경고:
        # LLM_CONTEXT_LIMIT_TOKENS 우선, 없으면 LLM_N_CTX 사용 (기본 131072: vLLM --max-model-len 대응)
        _ctx_limit_raw = os.getenv("LLM_CONTEXT_LIMIT_TOKENS") or os.getenv("LLM_N_CTX") or "131072"
        try:
            context_limit = int(_ctx_limit_raw)
        except Exception:
            context_limit = 131072
        context_limit = max(4096, context_limit)
        if estimated_tokens > context_limit:
            print(
                f"[{ts}][llm-warn] [WARN] 컨텍스트 초과 가능: {estimated_tokens:,} > {context_limit:,} 토큰",
                file=sys.stderr,
                flush=True,
            )
        elif estimated_tokens >= int(context_limit * 0.9):
            print(
                f"[{ts}][llm-warn] [WARN] 컨텍스트 임박: {estimated_tokens:,}/{context_limit:,} 토큰",
                file=sys.stderr,
                flush=True,
            )
        
        self._dump_messages(tag, messages)
        self._dump_request_body(tag, url, body)

        if self.stream:
            def _do_non_stream_fallback() -> str:
                import time as _time
                _start = _time.time()
                ts = self._timestamp()
                print(f"[{ts}][llm] nonstream fallback 시작...", file=sys.stderr, flush=True)
                response = _model_http_post(url, json=self._replace_lone_surrogates(body), timeout=self.timeout_s)
                response.raise_for_status()
                data = _product_envelope(response.content) if product else response.json()
                if product and data is None:
                    return "{}"
                _elapsed = _time.time() - _start
                ts = self._timestamp()
                print(f"[{ts}][llm] nonstream fallback 종료 ({_elapsed:.2f}s)", file=sys.stderr, flush=True)
                usage = data.get("usage") if isinstance(data, dict) else None
                if usage:
                    prompt_tokens = usage.get("prompt_tokens", 0)
                    completion_tokens = usage.get("completion_tokens", 0)
                    total_tokens = usage.get("total_tokens", prompt_tokens + completion_tokens)
                else:
                    prompt_tokens = 0
                    completion_tokens = 0
                    total_tokens = 0
                self.last_usage = {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": total_tokens,
                }
                self.last_usage_provenance = (
                    "PROVIDER_REPORTED" if usage else "UNAVAILABLE"
                )
                self.last_model = data.get("model") if isinstance(data, dict) else None
                self._print_usage_details(tag, {"usage": self.last_usage}, _elapsed)
                return content_of(data)

            def _do_stream():
                content = self._http_stream_completion(url, body, tag, messages, quiet=quiet, json_mode=use_grammar)
                return "{}" if product and self.last_finish_reason != "stop" else content

            try:
                return retry_with_backoff(
                    _do_stream,
                    max_retries=self.max_retries,
                    base_delay=self.retry_base_delay,
                    exceptions=(httpx.HTTPError, httpx.TimeoutException, ConnectionError, OSError),
                    on_failure=failed,  # 최종 실패시 빈 JSON 반환
                )
            except Exception as e:
                if self._is_socket_transport_error(e):
                    ts = self._timestamp()
                    print(
                        f"[{ts}][llm-stream] 스트림 전송/수신 오류 감지, 비스트리밍 재시도: {type(e).__name__}",
                        file=sys.stderr,
                        flush=True,
                    )
                    return retry_with_backoff(
                        _do_non_stream_fallback,
                        max_retries=self.max_retries,
                        base_delay=self.retry_base_delay,
                        exceptions=(httpx.HTTPError, httpx.TimeoutException, ConnectionError, OSError),
                        on_failure=failed,
                    )
                raise
        # socket/stream 장애 시 비스트리밍 폴백용 임시 함수
        
        # 스트리밍 모드면 _http_stream_completion 사용 (재시도 로직 포함)
        if False:
            def _do_stream():
                return self._http_stream_completion(url, body, tag, messages)
            
            return retry_with_backoff(
                _do_stream,
                max_retries=self.max_retries,
                base_delay=self.retry_base_delay,
                exceptions=(httpx.HTTPError, httpx.TimeoutException, ConnectionError, OSError),
                on_failure=failed,  # 최종 실패시 빈 JSON 반환
            )
        
        # 비스트리밍 모드 (재시도 로직 포함)
        def _do_non_stream():
            import time as _time
            _start = _time.time()
            ts = self._timestamp()
            print(f"[{ts}][llm] {tag} 요청 시작...", file=sys.stderr, flush=True)
            
            response = _model_http_post(url, json=self._replace_lone_surrogates(body), timeout=self.timeout_s)
            response.raise_for_status()
            data = _product_envelope(response.content) if product else response.json()
            if product and data is None:
                return "{}"
            
            _elapsed = _time.time() - _start
            ts = self._timestamp()
            print(f"[{ts}][llm] {tag} 완료 ({_elapsed:.2f}s)", file=sys.stderr, flush=True)
            
            # usage 정규화 및 저장
            usage = data.get("usage") if isinstance(data, dict) else None
            if usage:
                prompt_tokens = usage.get('prompt_tokens', 0)
                completion_tokens = usage.get('completion_tokens', 0)
                total_tokens = usage.get('total_tokens', prompt_tokens + completion_tokens)
            else:
                prompt_tokens = 0
                completion_tokens = 0
                total_tokens = 0
            
            self.last_usage = {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
            }
            self.last_usage_provenance = (
                "PROVIDER_REPORTED" if usage else "UNAVAILABLE"
            )
            self.last_model = data.get("model") if isinstance(data, dict) else None
            self._print_usage_details(tag, {"usage": self.last_usage}, _elapsed)
            
            return content_of(data)
        
        return retry_with_backoff(
            _do_non_stream,
            max_retries=self.max_retries,
            base_delay=self.retry_base_delay,
            exceptions=(httpx.HTTPError, httpx.TimeoutException, ConnectionError, OSError),
            on_failure=failed,  # 최종 실패시 빈 JSON 반환
        )
    
    def _stream_chat_local(
        self,
        messages: List[Dict[str, Any]],
        tag: str = "expert",
        use_grammar: bool = True,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
    ) -> str:
        """
        Expert 시스템을 위한 Local 백엔드 스트리밍 채팅 호출.
        
        Args:
            messages: [{"role": "system"|"user", "content": str}, ...]
            tag: 로그용 태그 (예: "gatekeeper", "decoder", ...)
            use_grammar: JSON object grammar 강제 여부
            max_tokens: 최대 토큰 수 (None이면 self.max_tokens 사용)
            temperature: 전문가별 temperature (None이면 self.temperature 사용)
            
        Returns:
            LLM 응답 텍스트 (JSON 문자열)
        """
        import time as _time
        
        resolved_temp = temperature if temperature is not None else self.temperature
        
        llm = self._get_local_llm()
        self._dump_messages(tag, messages)
        
        _start = _time.time()
        ts = self._timestamp()
        
        # 스트리밍 모드
        if self.stream:
            print(f"[{ts}][llm-stream] {tag} 토큰 생성 시작...", file=sys.stderr, flush=True)
            
            chunks = llm.create_chat_completion(
                messages=messages,
                temperature=resolved_temp,
                top_p=self.top_p,
                min_p=self.min_p,
                repeat_penalty=self.repeat_penalty,
                max_tokens=max_tokens if max_tokens is not None else self.max_tokens,
                grammar=None if self.think_stream or not use_grammar else self._get_json_object_grammar(),
                stream=True,
            )
            
            acc: List[str] = []
            token_count = 0
            last_chunk = None
            last_finish_reason = None
            
            # ── 반복 루프 다계층 방어 ──
            _loop_detected = False
            try:
                _ACC_HARD_CAP = int(os.getenv("LLM_ACC_HARD_CAP", "131000"))
            except (ValueError, TypeError):
                _ACC_HARD_CAP = 131000
            _TEXT_CHECK_INTERVAL = 40
            _TEXT_REPEAT_THRESHOLDS = {8: 15, 15: 10, 30: 7, 60: 6, 120: 5}
            # URL/퍼센트인코딩 조각은 정상적으로 길게 반복될 수 있어 훨씬 느슨하게 본다.
            _URL_REPEAT_THRESHOLD = 200
            _JSON_VALUE_SUFFIXES = ('null', 'false', 'true', '0', '0.0')
            _last_text_check_count = 0
            # JSON 객체 반복 감지
            _json_depth = 0
            _json_started = False
            _json_in_string = False
            _json_escape = False
            _json_complete_pos = -1
            _json_complete_at: Optional[float] = None
            _post_json_piece_count = 0
            _post_json_char_count = 0
            _post_json_first_logged = False
            _post_json_tail = ""
            
            for chunk in chunks:
                if _loop_detected:
                    break
                last_chunk = chunk
                try:
                    ch0 = chunk["choices"][0]
                    fr = ch0.get("finish_reason")
                    if fr is not None:
                        last_finish_reason = str(fr)
                    delta = ch0.get("delta", {})
                    piece = delta.get("content", "")
                except Exception:
                    piece = ""
                if piece:
                    _json_was_complete = _json_complete_pos >= 0
                    _acc_len_before_piece = sum(len(s) for s in acc)
                    acc.append(piece)
                    token_count += 1
                    print(piece, end="", file=sys.stderr, flush=True)
                    
                    # ── 다계층 반복 루프 방어 ──
                    
                    # (0) JSON 객체 반복 감지
                    for _idx, _ch in enumerate(piece):
                        if _json_escape:
                            _json_escape = False
                            continue
                        if _ch == '\\' and _json_in_string:
                            _json_escape = True
                            continue
                        if _ch == '"':
                            _json_in_string = not _json_in_string
                            continue
                        if _json_in_string:
                            continue
                        if _ch == '{':
                            if not _json_started:
                                _json_started = True
                            if _json_complete_pos >= 0:
                                _acc_len_now = sum(len(s) for s in acc)
                                ts = self._timestamp()
                                print(
                                    f"\n[{ts}][llm-stream] [WARN] JSON 객체 반복 감지 "
                                    f"(첫 객체 {_json_complete_pos}자에서 완료, "
                                    f"총 {_acc_len_now}자), 조기 종료",
                                    file=sys.stderr, flush=True,
                                )
                                _loop_detected = True
                                break
                            _json_depth += 1
                        elif _ch == '}':
                            _json_depth -= 1
                            if _json_depth == 0 and _json_started and _json_complete_pos < 0:
                                _json_complete_pos = _acc_len_before_piece + _idx + 1
                                _json_complete_at = _time.time()
                    if _loop_detected:
                        break

                    _post_json_fragment = ""
                    if _json_complete_pos >= 0:
                        _offset_in_piece = max(0, _json_complete_pos - _acc_len_before_piece)
                        if _offset_in_piece < len(piece):
                            _post_json_fragment = piece[_offset_in_piece:]
                    if _json_was_complete or _post_json_fragment:
                        _fragment = _post_json_fragment if _post_json_fragment else piece
                        _sig_fragment = _fragment.strip()
                        if _sig_fragment:
                            _post_json_piece_count += 1
                            _post_json_char_count += len(_sig_fragment)
                            _post_json_tail = ("".join(([_post_json_tail, _sig_fragment])))[-400:]
                            _abort_reason = self._should_abort_after_json_continuation(
                                json_mode=bool(use_grammar),
                                post_json_piece_count=_post_json_piece_count,
                                post_json_char_count=_post_json_char_count,
                                fragment=_sig_fragment,
                            )
                            if _abort_reason:
                                ts_abort = self._timestamp()
                                print(
                                    f"\n[{ts_abort}][llm-stream] [WARN] {tag} JSON 후속 생성 차단 "
                                    f"({_abort_reason})",
                                    file=sys.stderr,
                                    flush=True,
                                )
                                _loop_detected = True
                        if not _post_json_first_logged and _sig_fragment:
                            ts_post_json = self._timestamp()
                            _since_complete = (
                                (_time.time() - _json_complete_at)
                                if _json_complete_at is not None
                                else 0.0
                            )
                            print(
                                f"\n[{ts_post_json}][llm-stream] [WARN] {tag} JSON 완성 후 추가 생성 시작 "
                                f"(since_complete={_since_complete:.2f}s, "
                                f"post_json_pieces={_post_json_piece_count}, "
                                f"post_json_chars={_post_json_char_count})",
                                file=sys.stderr,
                                flush=True,
                            )
                            _post_json_first_logged = True
                    if _loop_detected:
                        break
                    
                    # (1) 누적 문자 하드캡
                    _acc_len = sum(len(s) for s in acc)
                    if _acc_len > _ACC_HARD_CAP:
                        ts = self._timestamp()
                        print(f"\n[{ts}][llm-stream] [WARN] 누적 출력 하드캡 초과 ({_acc_len:,}자 > {_ACC_HARD_CAP:,}), 조기 종료", file=sys.stderr, flush=True)
                        _loop_detected = True
                        break
                    
                    # (2) 텍스트 레벨 반복 패턴 탐지 (N토큰마다)
                    if token_count - _last_text_check_count >= _TEXT_CHECK_INTERVAL:
                        _last_text_check_count = token_count
                        _full = "".join(acc)
                        _tail = _full[-800:] if len(_full) > 800 else _full
                        if len(_tail) >= 100:
                            _found_loop = False
                            # 꼬리에서 다양한 길이의 부분문자열을 뽑아 전체에서 count
                            for _plen in (8, 15, 30, 60, 120):
                                if _plen > len(_tail) // 3:
                                    continue
                                _candidate = _tail[-_plen:]
                                # JSON 구조 문자(공백/따옴표/괄호/콜론/콤마)로만 구성된 패턴은 무시
                                _content_chars = _candidate.translate(str.maketrans('', '', ' \t\n\r"{}[]:,'))
                                if len(_content_chars) < max(2, _plen // 3):
                                    continue
                                # JSON value 리터럴(null/false/true)로 끝나는 짧은 패턴은 정상 구조
                                _stripped_cand = _candidate.strip()
                                if _plen <= 15 and any(_stripped_cand.endswith(sv) for sv in _JSON_VALUE_SUFFIXES):
                                    continue
                                _cnt = _tail.count(_candidate)
                                _threshold = _TEXT_REPEAT_THRESHOLDS.get(_plen, 5)
                                _cand_l = _candidate.lower()
                                _pct_cnt = _candidate.count("%")
                                _looks_urlish = (
                                    ("http" in _cand_l)
                                    or ("www." in _cand_l)
                                    or (".com" in _cand_l)
                                    or (".net" in _cand_l)
                                    or ("viewimage.php" in _cand_l)
                                    or ("%2f" in _cand_l)
                                    or ("%3a" in _cand_l)
                                    or ("%20" in _cand_l)
                                    or (_pct_cnt >= max(2, _plen // 8))
                                )
                                if _looks_urlish:
                                    _threshold = max(_threshold, _URL_REPEAT_THRESHOLD)
                                if _cnt >= _threshold:
                                    ts = self._timestamp()
                                    _show = _candidate[:30].replace('\n', '\\n')
                                    print(f"\n[{ts}][llm-stream] [WARN] 텍스트 반복 감지 ('{_show}' x{_cnt}, 패턴{_plen}자), 조기 종료", file=sys.stderr, flush=True)
                                    _found_loop = True
                                    break
                            if _found_loop:
                                _loop_detected = True
                                break
            
            _elapsed = _time.time() - _start
            ts = self._timestamp()
            print(f"\n[{ts}][llm-stream] {tag} 완료 ({_elapsed:.2f}s)", file=sys.stderr, flush=True)
            if last_finish_reason:
                print(
                    f"[{ts}][llm-stream] finish_reason={last_finish_reason}",
                    file=sys.stderr,
                    flush=True,
                )
                if last_finish_reason.lower() in {"length", "max_tokens"}:
                    print(
                        f"[{ts}][llm-warn] 출력이 max_tokens 제한으로 종료됐을 가능성",
                        file=sys.stderr,
                        flush=True,
                    )
            
            # compact JSON(줄바꿈 없음)으로 출력된 경우 pretty-print 재출력
            _raw = "".join(acc).strip()
            if use_grammar and _json_complete_pos >= 0:
                _raw = self._trim_to_completed_json(_raw, _json_complete_pos)
            if _raw and "\n" not in _raw and _raw.startswith("{"):
                try:
                    import json as _json_local
                    _parsed = _json_local.loads(_raw)
                    _pretty = _json_local.dumps(_parsed, ensure_ascii=False, indent=2)
                    print(f"[{ts}][llm-stream] (pretty-reprint)\n{_pretty}", file=sys.stderr, flush=True)
                except Exception:
                    pass
            
            # usage 정보 추출 및 정규화
            usage = last_chunk.get("usage") if last_chunk and isinstance(last_chunk, dict) else None
            
            if usage:
                prompt_tokens = usage.get('prompt_tokens', 0)
                completion_tokens = usage.get('completion_tokens', token_count)
                total_tokens = usage.get('total_tokens', prompt_tokens + completion_tokens)
            else:
                # 추정치 계산
                prompt_chars = sum(len(m.get("content", "")) for m in messages)
                prompt_tokens = prompt_chars // 3
                completion_tokens = token_count
                total_tokens = prompt_tokens + token_count
            
            # 정규화된 usage 저장
            self.last_usage = {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
            }
            self.last_finish_reason = last_finish_reason
            
            # 출력
            if self.print_timings:
                print(f"[{ts}][llm-usage] ── {tag} ──", file=sys.stderr, flush=True)
                print(f"  prompt_tokens: {prompt_tokens}{' (추정)' if not usage else ''}", file=sys.stderr, flush=True)
                print(f"  completion_tokens: {completion_tokens}", file=sys.stderr, flush=True)
                print(f"  total_tokens: {total_tokens}{' (추정)' if not usage else ''}", file=sys.stderr, flush=True)
                print(f"  elapsed: {_elapsed:.2f}s", file=sys.stderr, flush=True)
                if _elapsed > 0:
                    print(f"  response_tok/s: {completion_tokens / _elapsed:.2f}", file=sys.stderr, flush=True)
                    if prompt_tokens > 0:
                        print(f"  prompt_tok/s: {prompt_tokens / _elapsed:.2f}", file=sys.stderr, flush=True)
                try:
                    llm.print_timings()
                    llm.reset_timings()
                except Exception:
                    pass
            
            return "".join(acc)
        
        # 비스트리밍 모드
        print(f"[{ts}][llm] {tag} 요청 시작...", file=sys.stderr, flush=True)
        
        data = llm.create_chat_completion(
            messages=messages,
            temperature=self.temperature,
            top_p=self.top_p,
            min_p=self.min_p,
            repeat_penalty=self.repeat_penalty,
            max_tokens=max_tokens if max_tokens is not None else self.max_tokens,
            grammar=None if self.think_stream or not use_grammar else self._get_json_object_grammar(),
        )
        
        _elapsed = _time.time() - _start
        ts = self._timestamp()
        print(f"[{ts}][llm] {tag} 완료 ({_elapsed:.2f}s)", file=sys.stderr, flush=True)
        
        self.last_usage = data.get("usage") if isinstance(data, dict) else None
        self.last_model = data.get("model") if isinstance(data, dict) else None
        self._print_usage_details(tag, data, _elapsed)
        
        if self.print_timings:
            try:
                llm.print_timings()
                llm.reset_timings()
            except Exception:
                pass
        
        try:
            content = data["choices"][0]["message"]["content"]
            return content
        except (KeyError, IndexError):
            return "{}"

    def enrich(self, payload: List[Dict[str, Any]]) -> Dict[str, Any]:
        if self.backend == "local":
            def _do_local():
                data = self._enrich_local(payload)
                self.last_usage = data.get("usage") if isinstance(data, dict) else None
                self.last_model = data.get("model") if isinstance(data, dict) else None
                return data
            
            return retry_with_backoff(
                _do_local,
                max_retries=self.max_retries,
                base_delay=self.retry_base_delay,
                exceptions=(Exception,),
                on_failure=lambda e: {"choices": [{"message": {"content": "[]"}}], "error": str(e)},
            )
        
        url = f"{self.endpoint.rstrip('/')}/v1/chat/completions"
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": __import__("json").dumps(payload, ensure_ascii=False)},
            ],
            "temperature": self.temperature,
            "top_p": self.top_p,
            "min_p": self.min_p,
            "repeat_penalty": self.repeat_penalty,
            "max_tokens": self.max_tokens,
            # llama-server에서 GLM 모델의 thinking 활성화
            "enable_thinking": self.enable_thinking,
            "chat_template_kwargs": {"enable_thinking": self.enable_thinking},
        }
        body = self._adapt_body_for_server(body)
        
        def _do_http():
            response = _model_http_post(url, json=body, timeout=self.timeout_s)
            response.raise_for_status()
            data = response.json()
            self.last_usage = data.get("usage") if isinstance(data, dict) else None
            self.last_model = data.get("model") if isinstance(data, dict) else None
            return data
        
        return retry_with_backoff(
            _do_http,
            max_retries=self.max_retries,
            base_delay=self.retry_base_delay,
            exceptions=(httpx.HTTPError, httpx.TimeoutException, ConnectionError, OSError),
            on_failure=lambda e: {"choices": [{"message": {"content": "[]"}}], "error": str(e)},
        )

    def _get_local_llm(self):
        if self._local_llm is not None:
            return self._local_llm

        with self._local_lock:
            if self._local_llm is not None:
                return self._local_llm

            if not self.model_path:
                raise RuntimeError(
                    "LLM_BACKEND=local 인 경우 LLM_MODEL_PATH (GGUF 파일 경로)가 필요합니다."
                )

            try:
                from llama_cpp import Llama  # type: ignore
                from llama_cpp import llama_cpp  # type: ignore
                from llama_cpp import llama_chat_format as lcf  # type: ignore
            except Exception as exc:  # pragma: no cover
                raise RuntimeError(
                    "llama-cpp-python이 설치되어 있지 않습니다. `pip install llama-cpp-python`를 먼저 실행하세요."
                ) from exc

            # CUDA/빌드 정보 출력(원하면)
            if os.getenv("LLM_PRINT_SYSTEM_INFO", "0") == "1":
                try:
                    print(llama_cpp.llama_print_system_info(), file=sys.stderr)
                except Exception:
                    pass

            n_ctx = int(os.getenv("LLM_N_CTX", "4096"))
            n_threads_env = int(os.getenv("LLM_N_THREADS", "0"))
            n_threads = n_threads_env if n_threads_env > 0 else None
            n_gpu_layers = int(os.getenv("LLM_N_GPU_LAYERS", "0"))

            # 1) GGUF의 tokenizer.chat_template(Jinja)가 있으면 그걸 최우선으로 사용 (가장 정확)
            # 2) 없으면 기존처럼 chat_format 추정/폴백
            chat_handler = None
            chosen_chat_format = self.chat_format

            use_jinja = os.getenv("LLM_USE_GGUF_JINJA", "1") == "1"
            if use_jinja:
                meta_probe = None
                try:
                    meta_probe = Llama(
                        model_path=self.model_path,
                        vocab_only=True,
                        n_ctx=16,
                        n_gpu_layers=0,
                        verbose=False,
                    )
                    meta = getattr(meta_probe, "metadata", {}) or {}
                    template = meta.get("tokenizer.chat_template")
                    
                    # vocab_only probe는 메타데이터만 읽고 즉시 정리
                    if meta_probe is not None:
                        try:
                            # 명시적으로 컨텍스트 해제
                            if hasattr(meta_probe, '_ctx'):
                                meta_probe._ctx = None
                            if hasattr(meta_probe, 'close'):
                                meta_probe.close()
                        except Exception:
                            pass
                        try:
                            del meta_probe
                        except Exception:
                            pass
                        meta_probe = None
                    
                    if template:
                        # bos/eos 토큰 문자열이 비어도 formatter는 동작하며, 템플릿 자체가 주로 역할 토큰을 정의한다.
                        eos_id = meta.get("tokenizer.ggml.eos_token_id")
                        try:
                            eos_id_int = int(eos_id) if eos_id is not None else None
                        except Exception:
                            eos_id_int = None

                        bos = "<s>"
                        eos = "</s>"
                        
                        # GLM-4.7-Flash 등 reasoning 모델: enable_thinking 설정에 따라 템플릿 수정
                        # enable_thinking=False면 <think> 블록을 생성하지 않음 (빠른 출력)
                        if not self.enable_thinking:
                            # chat_template의 enable_thinking 조건을 강제로 False로 설정
                            # "else '<think>'" -> "</think>'" (reasoning 비활성화)
                            old_pattern = "{{- '</think>' if (enable_thinking is defined and not enable_thinking) else '<think>' -}}"
                            new_pattern = "{{- '</think>' -}}"
                            if old_pattern in template:
                                template = template.replace(old_pattern, new_pattern)
                                if os.getenv("LLM_PRINT_SYSTEM_INFO", "0") == "1":
                                    print("[llm] enable_thinking=False (reasoning disabled)", file=sys.stderr)
                        
                        formatter = lcf.Jinja2ChatFormatter(
                            template=template,
                            eos_token=eos,
                            bos_token=bos,
                            add_generation_prompt=True,
                            stop_token_ids=[eos_id_int] if eos_id_int is not None else None,
                        )
                        self._local_llm = None  # 초기화가 끝날 때까지 로컬 모델을 등록하지 않는다.
                        chat_handler = lcf.chat_formatter_to_chat_completion_handler(formatter)
                        chosen_chat_format = None
                        if os.getenv("LLM_PRINT_SYSTEM_INFO", "0") == "1":
                            print("[llm] chat_template=gguf(tokenizer.chat_template)", file=sys.stderr)
                except Exception:
                    chat_handler = None
                finally:
                    # vocab_only probe를 명시적으로 정리하여 메모리/리소스 해제
                    if meta_probe is not None:
                        try:
                            if hasattr(meta_probe, '_ctx'):
                                meta_probe._ctx = None
                            if hasattr(meta_probe, 'close'):
                                meta_probe.close()
                        except Exception:
                            pass
                        try:
                            del meta_probe
                        except Exception:
                            pass
                        meta_probe = None

            if chat_handler is None:
                if not chosen_chat_format:
                    try:
                        chosen_chat_format = lcf.guess_chat_format_from_gguf_metadata(self.model_path)
                    except Exception:
                        chosen_chat_format = None
                if not chosen_chat_format:
                    chosen_chat_format = "chatml"
                if os.getenv("LLM_PRINT_SYSTEM_INFO", "0") == "1":
                    print(f"[llm] chat_format={chosen_chat_format}", file=sys.stderr)

            # Flash Attention & KV Cache 설정
            flash_attn = os.getenv("LLM_FLASH_ATTN", "1") == "1"
            # KV cache quantization 타입 매핑 (llama_cpp 내부 enum 값)
            # GGML_TYPE: f32=0, f16=1, q4_0=2, q4_1=3, q5_0=6, q5_1=7, q8_0=8
            cache_type_map = {
                "f32": 0, "f16": 1, "q4_0": 2, "q4_1": 3,
                "q5_0": 6, "q5_1": 7, "q8_0": 8,
            }
            cache_type_k_str = os.getenv("LLM_CACHE_TYPE_K", "f16")
            cache_type_v_str = os.getenv("LLM_CACHE_TYPE_V", "f16")
            cache_type_k = cache_type_map.get(cache_type_k_str, 1)  # 기본 f16
            cache_type_v = cache_type_map.get(cache_type_v_str, 1)

            if os.getenv("LLM_PRINT_SYSTEM_INFO", "0") == "1":
                print(f"[llm] flash_attn={flash_attn}, cache_type_k={cache_type_k_str}({cache_type_k}), cache_type_v={cache_type_v_str}({cache_type_v})", file=sys.stderr)

            self._local_llm = Llama(
                model_path=self.model_path,
                n_ctx=n_ctx,
                n_threads=n_threads,
                n_gpu_layers=n_gpu_layers,
                chat_format=chosen_chat_format,
                chat_handler=chat_handler,
                flash_attn=flash_attn,
                type_k=cache_type_k,
                type_v=cache_type_v,
                verbose=False,
            )
            return self._local_llm

    def _get_json_array_grammar(self):
        """
        출력이 JSON 외 텍스트(분석/설명)로 새는 것을 막기 위해 JSON array 문법을 강제한다.
        - 모델이 반드시 '[' 로 시작하는 유효한 JSON만 생성 가능
        """
        if not self.json_grammar:
            return None
        if self._json_grammar_obj is not None:
            return self._json_grammar_obj
        try:
            from llama_cpp import LlamaGrammar  # type: ignore
        except Exception:
            return None

        # llama.cpp GBNF용 JSON 문법(최상위 배열)
        grammar = r"""
root ::= ws array ws
array ::= "[" ws (value (ws "," ws value)*)? ws "]"
value ::= object | array | string | number | "true" | "false" | "null"
object ::= "{" ws (member (ws "," ws member)*)? ws "}"
member ::= string ws ":" ws value
string ::= "\"" chars "\""
chars ::= (char)*
char ::= unescaped | escape
unescaped ::= [^"\\\x00-\x1F]
escape ::= "\\" (["\\/bfnrt] | "u" hex hex hex hex)
hex ::= [0-9a-fA-F]
number ::= integer fraction? exponent?
integer ::= "-"? ("0" | [1-9] [0-9]*)
fraction ::= "." [0-9]+
exponent ::= [eE] [+-]? [0-9]+
ws ::= [ \t\n\r]*
"""
        self._json_grammar_obj = LlamaGrammar.from_string(grammar)
        return self._json_grammar_obj

    def _get_json_object_grammar(self):
        if not self.json_grammar:
            return None
        if self._json_object_grammar_obj is not None:
            return self._json_object_grammar_obj
        try:
            from llama_cpp import LlamaGrammar  # type: ignore
        except Exception:
            return None

        grammar = r"""
root ::= ws object ws
array ::= "[" ws (value (ws "," ws value)*)? ws "]"
value ::= object | array | string | number | "true" | "false" | "null"
object ::= "{" ws (member (ws "," ws member)*)? ws "}"
member ::= string ws ":" ws value
string ::= "\"" chars "\""
chars ::= (char)*
char ::= unescaped | escape
unescaped ::= [^"\\\x00-\x1F]
escape ::= "\\" (["\\/bfnrt] | "u" hex hex hex hex)
hex ::= [0-9a-fA-F]
number ::= integer fraction? exponent?
integer ::= "-"? ("0" | [1-9] [0-9]*)
fraction ::= "." [0-9]+
exponent ::= [eE] [+-]? [0-9]+
ws ::= [ \t\n\r]*
"""
        self._json_object_grammar_obj = LlamaGrammar.from_string(grammar)
        return self._json_object_grammar_obj

    @staticmethod
    def _parse_json_object_best_effort(text: str) -> Optional[Dict[str, Any]]:
        import json
        import re

        if not isinstance(text, str):
            return None

        s = text.strip()
        if not s:
            return None

        s = re.sub(r"<think>[\s\S]*?</think>", "", s, flags=re.IGNORECASE).strip()
        s = re.sub(r"</think>", "", s, flags=re.IGNORECASE).strip()

        fence_matches = list(re.finditer(r"```(?:json)?\s*([\s\S]*?)```", s, flags=re.IGNORECASE))
        if fence_matches:
            s = fence_matches[-1].group(1).strip()

        try:
            obj = json.loads(s)
            return obj if isinstance(obj, dict) else None
        except Exception:
            pass

        brace_depth = 0
        start_idx = -1
        for i, ch in enumerate(s):
            if ch == "{":
                if brace_depth == 0:
                    start_idx = i
                brace_depth += 1
            elif ch == "}":
                brace_depth -= 1
                if brace_depth == 0 and start_idx >= 0:
                    try:
                        obj = json.loads(s[start_idx:i + 1])
                        return obj if isinstance(obj, dict) else None
                    except Exception:
                        start_idx = -1
                        continue
        return None

    def complete_json(
        self,
        system_prompt: str,
        user_payload: Any,
        *,
        tag: str = "complete_json",
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Generic JSON-object completion helper for ad-hoc structured tasks."""
        import json as _json
        import time as _time

        user_content = (
            user_payload
            if isinstance(user_payload, str)
            else _json.dumps(user_payload, ensure_ascii=False)
        )
        messages = [
            {"role": "system", "content": str(system_prompt or "")},
            {"role": "user", "content": user_content},
        ]
        self._dump_messages(tag, messages)
        _start = _time.time()
        resolved_temp = self.temperature if temperature is None else float(temperature)
        resolved_max_tokens = max(128, min(self.max_tokens, int(max_tokens or 640)))

        if self.backend == "local":
            llm = self._get_local_llm()
            ts = self._timestamp()
            print(f"[{ts}][llm-stream] {tag} 생성 시작...", file=sys.stderr, flush=True)

            if self.think_stream and self.stream:
                chunks = llm.create_chat_completion(
                    messages=messages,
                    temperature=resolved_temp,
                    top_p=self.top_p,
                    min_p=self.min_p,
                    repeat_penalty=self.repeat_penalty,
                    max_tokens=resolved_max_tokens,
                    grammar=None,
                    stream=True,
                )
                acc: List[str] = []
                token_count = 0
                last_chunk = None
                for chunk in chunks:
                    last_chunk = chunk
                    try:
                        delta = chunk["choices"][0].get("delta", {})
                        piece = delta.get("content", "")
                    except Exception:
                        piece = ""
                    if piece:
                        acc.append(piece)
                        token_count += 1
                        print(piece, end="", file=sys.stderr, flush=True)

                _elapsed = _time.time() - _start
                ts = self._timestamp()
                print(f"\n[{ts}][llm-stream] {tag} 완료 ({_elapsed:.2f}s)", file=sys.stderr, flush=True)
                if self.print_timings and isinstance(last_chunk, dict):
                    self._print_usage_details(tag, last_chunk, _elapsed)
                parsed = self._parse_json_object_best_effort("".join(acc))
                return parsed if parsed else {}

            data = llm.create_chat_completion(
                messages=messages,
                temperature=resolved_temp,
                top_p=self.top_p,
                min_p=self.min_p,
                repeat_penalty=self.repeat_penalty,
                max_tokens=resolved_max_tokens,
                grammar=None if self.think_stream else self._get_json_object_grammar(),
            )
            _elapsed = _time.time() - _start
            ts = self._timestamp()
            print(f"[{ts}][llm-stream] {tag} 완료 ({_elapsed:.2f}s)", file=sys.stderr, flush=True)
            self._print_usage_details(tag, data, _elapsed)
            try:
                self.last_usage = data.get("usage") if isinstance(data, dict) else None
                self.last_model = data.get("model") if isinstance(data, dict) else None
                content = data["choices"][0]["message"]["content"]
            except Exception:
                return {}
            parsed = self._parse_json_object_best_effort(content)
            return parsed if parsed else {}

        url = f"{self.endpoint.rstrip('/')}/v1/chat/completions"
        body = {
            "model": self.model,
            "messages": messages,
            "temperature": resolved_temp,
            "top_p": self.top_p,
            "min_p": self.min_p,
            "repeat_penalty": self.repeat_penalty,
            "max_tokens": resolved_max_tokens,
            "response_format": {"type": "json_object"},
            "enable_thinking": False,
        }
        body = self._adapt_body_for_server(body)

        if self.stream:
            def _do_http_stream() -> Dict[str, Any]:
                content = self._http_stream_completion(url, body, tag, messages)
                parsed = self._parse_json_object_best_effort(content)
                return parsed if parsed else {}

            return retry_with_backoff(
                _do_http_stream,
                max_retries=self.max_retries,
                base_delay=self.retry_base_delay,
                exceptions=(httpx.HTTPError, httpx.TimeoutException, ConnectionError, OSError),
                on_failure=lambda e: {},
            )

        def _do_http() -> Dict[str, Any]:
            resp = _model_http_post(url, json=body, timeout=self.timeout_s)
            resp.raise_for_status()
            data = resp.json()
            usage = data.get("usage") if isinstance(data, dict) else None
            self.last_usage = usage
            self.last_usage_provenance = (
                "PROVIDER_REPORTED" if usage else "UNAVAILABLE"
            )
            self.last_model = data.get("model") if isinstance(data, dict) else None
            try:
                content = data["choices"][0]["message"]["content"]
            except Exception:
                return {}
            parsed = self._parse_json_object_best_effort(content)
            return parsed if parsed else {}

        return retry_with_backoff(
            _do_http,
            max_retries=self.max_retries,
            base_delay=self.retry_base_delay,
            exceptions=(httpx.HTTPError, httpx.TimeoutException, ConnectionError, OSError),
            on_failure=lambda e: {},
        )

    def _build_multimodal_user_content(
        self,
        user_text: str,
        images: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        content: List[Dict[str, Any]] = [{"type": "text", "text": str(user_text or "")}]
        for image in images:
            if not isinstance(image, dict):
                continue
            data_url = str(image.get("data_url") or "").strip()
            raw_data = image.get("data") or image.get("bytes")
            mime_type = str(image.get("mime_type") or "image/jpeg").strip() or "image/jpeg"
            if not data_url:
                if not isinstance(raw_data, (bytes, bytearray)):
                    continue
                encoded = base64.b64encode(bytes(raw_data)).decode("ascii")
                data_url = f"data:{mime_type};base64,{encoded}"
            image_url: Dict[str, Any] = {"url": data_url}
            detail = str(image.get("detail") or "").strip()
            if detail:
                image_url["detail"] = detail
            content.append({"type": "image_url", "image_url": image_url})
        return content

    def complete_multimodal_json(
        self,
        system_prompt: str,
        user_text: str,
        images: List[Dict[str, Any]],
        *,
        tag: str = "complete_multimodal_json",
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        enable_thinking: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Remote vLLM 전용 멀티모달 JSON-object completion helper.

        vLLM은 최상위 enable_thinking을 무시한다. False를 넘기면 chat_template_kwargs로 보내 실제로 끈다.
        """
        if self.backend == "local" or self.server_type != "vllm":
            return {}

        user_content = self._build_multimodal_user_content(user_text, images)
        messages = [
            {"role": "system", "content": str(system_prompt or "")},
            {"role": "user", "content": user_content},
        ]
        debug_messages = [
            {"role": "system", "content": str(system_prompt or "")},
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "text": str(user_text or ""),
                        "image_count": len(images or []),
                        "image_sources": [
                            {
                                "source_url": str((img or {}).get("source_url") or ""),
                                "mime_type": str((img or {}).get("mime_type") or ""),
                                "size": len((img or {}).get("data") or (img or {}).get("bytes") or b""),
                            }
                            for img in (images or [])
                            if isinstance(img, dict)
                        ],
                    },
                    ensure_ascii=False,
                ),
            },
        ]
        self._dump_messages(tag, debug_messages)

        resolved_temp = self.temperature if temperature is None else float(temperature)
        default_vlm_max = int(os.getenv("LLM_VLM_MAX_TOKENS", "12288"))
        resolved_max_tokens = max(512, min(self.max_tokens, int(max_tokens or default_vlm_max)))
        url = f"{self.endpoint.rstrip('/')}/v1/chat/completions"
        body = {
            "model": self.model,
            "messages": messages,
            "temperature": resolved_temp,
            "top_p": self.top_p,
            "min_p": self.min_p,
            "repeat_penalty": self.repeat_penalty,
            "max_tokens": resolved_max_tokens,
            "response_format": {"type": "json_object"},
            "enable_thinking": False,
        }
        if enable_thinking is False:
            body["chat_template_kwargs"] = {"enable_thinking": False}
        body = self._adapt_body_for_server(body)

        def _do_http() -> Dict[str, Any]:
            resp = _model_http_post(url, json=body, timeout=self.timeout_s)
            resp.raise_for_status()
            data = resp.json()
            usage = data.get("usage") if isinstance(data, dict) else None
            self.last_usage = usage
            self.last_usage_provenance = (
                "PROVIDER_REPORTED" if usage else "UNAVAILABLE"
            )
            self.last_model = data.get("model") if isinstance(data, dict) else None
            try:
                content = data["choices"][0]["message"]["content"]
            except Exception:
                return {}
            parsed = self._parse_json_object_best_effort(content)
            return parsed if parsed else {}

        return retry_with_backoff(
            _do_http,
            max_retries=self.max_retries,
            base_delay=self.retry_base_delay,
            exceptions=(httpx.HTTPError, httpx.TimeoutException, ConnectionError, OSError),
            on_failure=lambda e: {},
        )

    def plan_search(self, payload: List[Dict[str, Any]]) -> Dict[str, Any]:
        """
        LLM이 스스로 검색 필요 여부/검색어를 제안하게 하는 1단계 호출.
        반환은 JSON object여야 한다.
        """
        import time as _time
        messages = [
            {"role": "system", "content": SEARCH_PLANNER_PROMPT},
            {"role": "user", "content": __import__("json").dumps(payload, ensure_ascii=False)},
        ]
        self._dump_messages("plan_search", messages)
        _start = _time.time()

        def _parse_json_object_best_effort(text: str) -> Optional[Dict[str, Any]]:
            """
            LLM 출력에서 JSON object를 추출한다.
            - markdown code fence 제거 (```json ... ```)
            - <think>...</think> 블록 제거
            - 첫 번째 {...} 매칭
            """
            import re
            import json
            
            if not isinstance(text, str):
                return None
            s = text.strip()
            
            # 1) <think>...</think> 블록 제거 (reasoning output)
            s = re.sub(r"<think>[\s\S]*?</think>", "", s, flags=re.IGNORECASE)
            s = s.strip()
            
            # 2) markdown code fence 제거: ```json ... ``` 또는 ``` ... ```
            # 먼저 코드 블록 내용만 추출 시도
            fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", s, flags=re.IGNORECASE)
            if fence_match:
                s = fence_match.group(1).strip()
            
            # 3) 직접 JSON 파싱 시도
            try:
                obj = json.loads(s)
                return obj if isinstance(obj, dict) else None
            except Exception:
                pass
            
            # 4) 첫 번째 {...} 블록 추출 (greedy하게 마지막 }까지)
            m = re.search(r"\{[\s\S]*\}", s)
            if not m:
                return None
            try:
                obj = json.loads(m.group(0))
                return obj if isinstance(obj, dict) else None
            except Exception:
                return None

        if self.backend == "local":
            llm = self._get_local_llm()
            ts = self._timestamp()
            print(f"[{ts}][llm-stream] plan_search 생성 시작...", file=sys.stderr, flush=True)
            
            # think_stream 모드면 스트리밍으로 reasoning 출력
            if self.think_stream and self.stream:
                chunks = llm.create_chat_completion(
                    messages=messages,
                    temperature=self.temperature,
                    top_p=self.top_p,
                    min_p=self.min_p,
                    repeat_penalty=self.repeat_penalty,
                    max_tokens=self.max_tokens,  # LLM_MAX_TOKENS 환경변수로 통일 관리
                    grammar=None,
                    stream=True,
                )
                acc: List[str] = []
                token_count = 0
                last_chunk = None
                for chunk in chunks:
                    last_chunk = chunk
                    try:
                        delta = chunk["choices"][0].get("delta", {})
                        piece = delta.get("content", "")
                    except Exception:
                        piece = ""
                    if piece:
                        acc.append(piece)
                        token_count += 1
                        print(piece, end="", file=sys.stderr, flush=True)
                
                _elapsed = _time.time() - _start
                ts = self._timestamp()
                print(f"\n[{ts}][llm-stream] plan_search 완료 ({_elapsed:.2f}s)", file=sys.stderr, flush=True)
                
                # usage 정보 출력
                usage = last_chunk.get("usage") if last_chunk and isinstance(last_chunk, dict) else None
                if self.print_timings:
                    print(f"[{ts}][llm-usage] ── plan_search ──", file=sys.stderr, flush=True)
                    if usage:
                        print(f"  prompt_tokens: {usage.get('prompt_tokens', 0)}", file=sys.stderr, flush=True)
                        print(f"  completion_tokens: {usage.get('completion_tokens', token_count)}", file=sys.stderr, flush=True)
                        print(f"  total_tokens: {usage.get('total_tokens', 0)}", file=sys.stderr, flush=True)
                    else:
                        prompt_chars = sum(len(m.get("content", "")) for m in messages)
                        est_prompt_tokens = prompt_chars // 3
                        print(f"  prompt_tokens (추정): ~{est_prompt_tokens}", file=sys.stderr, flush=True)
                        print(f"  completion_tokens: {token_count}", file=sys.stderr, flush=True)
                        print(f"  total_tokens (추정): ~{est_prompt_tokens + token_count}", file=sys.stderr, flush=True)
                    print(f"  elapsed: {_elapsed:.2f}s", file=sys.stderr, flush=True)
                    if _elapsed > 0:
                        print(f"  response_tok/s: {token_count / _elapsed:.2f}", file=sys.stderr, flush=True)
                
                content = "".join(acc)
                parsed = _parse_json_object_best_effort(content)
                if parsed is None:
                    return {"need_search": False, "queries": [], "why": "파싱 실패"}
                why = parsed.get("why", "")
                if isinstance(why, str) and why and not self._looks_korean(why):
                    parsed["why"] = "검색 계획 사유(원문이 한국어가 아님)"
                return parsed
            
            # 비스트리밍 모드 (기존)
            data = llm.create_chat_completion(
                messages=messages,
                temperature=self.temperature,
                top_p=self.top_p,
                min_p=self.min_p,
                repeat_penalty=self.repeat_penalty,
                max_tokens=self.max_tokens,  # LLM_MAX_TOKENS 환경변수로 통일 관리
                grammar=None if self.think_stream else self._get_json_object_grammar(),
            )
            _elapsed = _time.time() - _start
            ts = self._timestamp()
            print(f"[{ts}][llm-stream] plan_search 완료 ({_elapsed:.2f}s)", file=sys.stderr, flush=True)
            self._print_usage_details("plan_search", data, _elapsed)
            try:
                self.last_usage = data.get("usage") if isinstance(data, dict) else None
                self.last_model = data.get("model") if isinstance(data, dict) else None
                content = data["choices"][0]["message"]["content"]
                parsed = _parse_json_object_best_effort(content)
                if parsed is None:
                    return {"need_search": False, "queries": [], "why": "파싱 실패"}
                why = parsed.get("why", "")
                if isinstance(why, str) and why and not self._looks_korean(why):
                    parsed["why"] = "검색 계획 사유(원문이 한국어가 아님)"
                return parsed
            except Exception:
                return {"need_search": False, "queries": [], "why": "파싱 실패"}

        # HTTP 서버에 따라 response_format을 지원하지 않을 수 있다.
        url = f"{self.endpoint.rstrip('/')}/v1/chat/completions"
        body = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "top_p": self.top_p,
            "min_p": self.min_p,
            "repeat_penalty": self.repeat_penalty,
            "max_tokens": max(64, min(self.max_tokens, 256)),
            "response_format": {"type": "json_object"},
            # llama-server에서 GLM 모델의 thinking 활성화
            "enable_thinking": self.enable_thinking,
            "chat_template_kwargs": {"enable_thinking": self.enable_thinking},
        }
        body = self._adapt_body_for_server(body)
        
        # 스트리밍 모드면 HTTP 스트리밍 사용
        if self.stream:
            def _do_http_stream():
                content = self._http_stream_completion(url, body, "plan_search", messages)
                parsed = _parse_json_object_best_effort(content)
                if parsed is None:
                    return {"need_search": False, "queries": [], "why": "파싱 실패"}
                why = parsed.get("why", "")
                if isinstance(why, str) and why and not self._looks_korean(why):
                    parsed["why"] = "검색 계획 사유(원문이 한국어가 아님)"
                return parsed
            
            return retry_with_backoff(
                _do_http_stream,
                max_retries=self.max_retries,
                base_delay=self.retry_base_delay,
                exceptions=(httpx.HTTPError, httpx.TimeoutException, ConnectionError, OSError),
                on_failure=lambda e: {"need_search": False, "queries": [], "why": f"LLM 오류: {type(e).__name__}"},
            )
        
        def _do_http():
            resp = _model_http_post(url, json=body, timeout=self.timeout_s)
            resp.raise_for_status()
            data = resp.json()
            usage = data.get("usage") if isinstance(data, dict) else None
            self.last_usage = usage
            self.last_usage_provenance = (
                "PROVIDER_REPORTED" if usage else "UNAVAILABLE"
            )
            self.last_model = data.get("model") if isinstance(data, dict) else None
            try:
                content = data["choices"][0]["message"]["content"]
                parsed = _parse_json_object_best_effort(content)
                if parsed is None:
                    return {"need_search": False, "queries": [], "why": "파싱 실패"}
                why = parsed.get("why", "")
                if isinstance(why, str) and why and not self._looks_korean(why):
                    parsed["why"] = "검색 계획 사유(원문이 한국어가 아님)"
                return parsed
            except Exception:
                return {"need_search": False, "queries": [], "why": "파싱 실패"}
        
        return retry_with_backoff(
            _do_http,
            max_retries=self.max_retries,
            base_delay=self.retry_base_delay,
            exceptions=(httpx.HTTPError, httpx.TimeoutException, ConnectionError, OSError),
            on_failure=lambda e: {"need_search": False, "queries": [], "why": f"LLM 오류: {type(e).__name__}"},
        )

    def generate_hypothesis(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        중간 분석 단계: 검색 결과를 보고 축약어가 무슨 작품인지 가설 생성.
        점진적 분석의 핵심 - enrich 전에 문맥을 파악하고 추가 검색 필요 여부 판단.
        
        Args:
            payload: {
                "post": {...},
                "detected_term": "축약어",
                "search_results": [...],
                "alias_candidates": [...]
            }
        
        Returns:
            {
                "hypothesis": {"likely_title": ..., "confidence": ..., ...},
                "search_quality": {...},
                "morphological_analysis": {...}
            }
        """
        import time as _time
        import json as _json
        
        messages = [
            {"role": "system", "content": HYPOTHESIS_PROMPT},
            {"role": "user", "content": _json.dumps(payload, ensure_ascii=False)},
        ]
        self._dump_messages("hypothesis", messages)
        _start = _time.time()

        def _parse_json_object(text: str) -> Optional[Dict[str, Any]]:
            import re
            import json
            if not isinstance(text, str):
                return None
            s = text.strip()
            s = re.sub(r"<think>[\s\S]*?</think>", "", s, flags=re.IGNORECASE).strip()
            fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", s, flags=re.IGNORECASE)
            if fence_match:
                s = fence_match.group(1).strip()
            try:
                obj = json.loads(s)
                return obj if isinstance(obj, dict) else None
            except Exception:
                pass
            m = re.search(r"\{[\s\S]*\}", s)
            if not m:
                return None
            try:
                obj = json.loads(m.group(0))
                return obj if isinstance(obj, dict) else None
            except Exception:
                return None

        default_response = {
            "hypothesis": {"likely_title": None, "confidence": "None", "reasoning": "분석 실패", "needs_verification": False, "verification_query": None},
            "search_quality": {"has_novel_platform_result": False, "has_wiki_result": False, "best_matching_url": None, "relevance_score": "None"},
            "morphological_analysis": {"term_breakdown": "", "possible_expansions": [], "match_type": "none"}
        }

        if self.backend == "local":
            llm = self._get_local_llm()
            ts = self._timestamp()
            print(f"[{ts}][llm-stream] hypothesis 생성 시작...", file=sys.stderr, flush=True)
            
            if self.think_stream and self.stream:
                chunks = llm.create_chat_completion(
                    messages=messages,
                    temperature=self.temperature,
                    top_p=self.top_p,
                    min_p=self.min_p,
                    repeat_penalty=self.repeat_penalty,
                    max_tokens=self.max_tokens,
                    grammar=None,
                    stream=True,
                )
                acc: List[str] = []
                token_count = 0
                for chunk in chunks:
                    try:
                        delta = chunk["choices"][0].get("delta", {})
                        piece = delta.get("content", "")
                    except Exception:
                        piece = ""
                    if piece:
                        acc.append(piece)
                        token_count += 1
                        print(piece, end="", file=sys.stderr, flush=True)
                
                _elapsed = _time.time() - _start
                ts = self._timestamp()
                print(f"\n[{ts}][llm-stream] hypothesis 완료 ({_elapsed:.2f}s)", file=sys.stderr, flush=True)
                
                content = "".join(acc)
                parsed = _parse_json_object(content)
                return parsed if parsed else default_response
            
            # 비스트리밍
            data = llm.create_chat_completion(
                messages=messages,
                temperature=self.temperature,
                top_p=self.top_p,
                min_p=self.min_p,
                repeat_penalty=self.repeat_penalty,
                max_tokens=self.max_tokens,
                grammar=None if self.think_stream else self._get_json_object_grammar(),
            )
            _elapsed = _time.time() - _start
            ts = self._timestamp()
            print(f"[{ts}][llm-stream] hypothesis 완료 ({_elapsed:.2f}s)", file=sys.stderr, flush=True)
            self._print_usage_details("hypothesis", data, _elapsed)
            try:
                content = data["choices"][0]["message"]["content"]
                parsed = _parse_json_object(content)
                return parsed if parsed else default_response
            except Exception:
                return default_response

        # HTTP 방식
        url = f"{self.endpoint.rstrip('/')}/v1/chat/completions"
        body = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "top_p": self.top_p,
            "min_p": self.min_p,
            "repeat_penalty": self.repeat_penalty,
            "max_tokens": min(self.max_tokens, 512),
            "response_format": {"type": "json_object"},
            "enable_thinking": self.enable_thinking,
            "chat_template_kwargs": {"enable_thinking": self.enable_thinking},
        }
        body = self._adapt_body_for_server(body)
        
        if self.stream:
            def _do_http_stream():
                content = self._http_stream_completion(url, body, "hypothesis", messages)
                parsed = _parse_json_object(content)
                return parsed if parsed else default_response
            
            return retry_with_backoff(
                _do_http_stream,
                max_retries=self.max_retries,
                base_delay=self.retry_base_delay,
                exceptions=(httpx.HTTPError, httpx.TimeoutException, ConnectionError, OSError),
                on_failure=lambda e: default_response,
            )
        
        def _do_http():
            resp = _model_http_post(url, json=body, timeout=self.timeout_s)
            resp.raise_for_status()
            data = resp.json()
            self.last_usage = data.get("usage") if isinstance(data, dict) else None
            try:
                content = data["choices"][0]["message"]["content"]
                parsed = _parse_json_object(content)
                return parsed if parsed else default_response
            except Exception:
                return default_response
        
        return retry_with_backoff(
            _do_http,
            max_retries=self.max_retries,
            base_delay=self.retry_base_delay,
            exceptions=(httpx.HTTPError, httpx.TimeoutException, ConnectionError, OSError),
            on_failure=lambda e: default_response,
        )

    def review_reason_candidates(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        reason 후보(점수/근거)를 LLM이 재검토해 최종 merged reason을 생성한다.

        Args:
            payload: {
                "discussion_type": str,
                "candidates": [{"id": int, "score": float, "sources": [str], "text": str}]
            }
        """
        import time as _time
        import json as _json
        import re as _re

        messages = [
            {"role": "system", "content": REASON_REVIEW_PROMPT},
            {"role": "user", "content": _json.dumps(payload, ensure_ascii=False)},
        ]
        self._dump_messages("reason_review", messages)
        _start = _time.time()

        def _parse_json_object(text: str) -> Optional[Dict[str, Any]]:
            if not isinstance(text, str):
                return None
            s = text.strip()
            s = _re.sub(r"<think>[\s\S]*?</think>", "", s, flags=_re.IGNORECASE).strip()
            fence_match = _re.search(r"```(?:json)?\s*([\s\S]*?)```", s, flags=_re.IGNORECASE)
            if fence_match:
                s = fence_match.group(1).strip()
            try:
                obj = _json.loads(s)
                return obj if isinstance(obj, dict) else None
            except Exception:
                pass
            m = _re.search(r"\{[\s\S]*\}", s)
            if not m:
                return None
            try:
                obj = _json.loads(m.group(0))
                return obj if isinstance(obj, dict) else None
            except Exception:
                return None

        default_response = {
            "selected_ids": [],
            "primary_reason": "",
            "merged_reason": "",
            "llm_review_note": "LLM reason review 실패",
            "review_confidence": "Low",
        }
        _reason_review_max_tokens = self._resolve_reason_review_max_tokens()

        if self.backend == "local":
            llm = self._get_local_llm()
            ts = self._timestamp()
            print(f"[{ts}][llm-stream] reason_review 생성 시작...", file=sys.stderr, flush=True)

            if self.think_stream and self.stream:
                chunks = llm.create_chat_completion(
                    messages=messages,
                    temperature=self.temperature,
                    top_p=self.top_p,
                    min_p=self.min_p,
                    repeat_penalty=self.repeat_penalty,
                    max_tokens=_reason_review_max_tokens,
                    grammar=None,
                    stream=True,
                )
                acc: List[str] = []
                token_count = 0
                last_chunk = None
                for chunk in chunks:
                    last_chunk = chunk
                    try:
                        delta = chunk["choices"][0].get("delta", {})
                        piece = delta.get("content", "")
                    except Exception:
                        piece = ""
                    if piece:
                        acc.append(piece)
                        token_count += 1
                        print(piece, end="", file=sys.stderr, flush=True)

                _elapsed = _time.time() - _start
                ts = self._timestamp()
                print(f"\n[{ts}][llm-stream] reason_review 완료 ({_elapsed:.2f}s)", file=sys.stderr, flush=True)

                usage = last_chunk.get("usage") if last_chunk and isinstance(last_chunk, dict) else None
                if self.print_timings:
                    print(f"[{ts}][llm-usage] ── reason_review ──", file=sys.stderr, flush=True)
                    if usage:
                        print(f"  prompt_tokens: {usage.get('prompt_tokens', 0)}", file=sys.stderr, flush=True)
                        print(
                            f"  completion_tokens: {usage.get('completion_tokens', token_count)}",
                            file=sys.stderr,
                            flush=True,
                        )
                        print(f"  total_tokens: {usage.get('total_tokens', 0)}", file=sys.stderr, flush=True)
                    else:
                        prompt_chars = sum(len(m.get("content", "")) for m in messages)
                        est_prompt_tokens = prompt_chars // 3
                        print(f"  prompt_tokens (추정): ~{est_prompt_tokens}", file=sys.stderr, flush=True)
                        print(f"  completion_tokens: {token_count}", file=sys.stderr, flush=True)
                        print(
                            f"  total_tokens (추정): ~{est_prompt_tokens + token_count}",
                            file=sys.stderr,
                            flush=True,
                        )
                    print(f"  elapsed: {_elapsed:.2f}s", file=sys.stderr, flush=True)
                    if _elapsed > 0:
                        print(f"  response_tok/s: {token_count / _elapsed:.2f}", file=sys.stderr, flush=True)

                parsed = _parse_json_object("".join(acc))
                return parsed if parsed else default_response

            data = llm.create_chat_completion(
                messages=messages,
                temperature=self.temperature,
                top_p=self.top_p,
                min_p=self.min_p,
                repeat_penalty=self.repeat_penalty,
                max_tokens=_reason_review_max_tokens,
                grammar=None if self.think_stream else self._get_json_object_grammar(),
            )
            _elapsed = _time.time() - _start
            ts = self._timestamp()
            print(f"[{ts}][llm-stream] reason_review 완료 ({_elapsed:.2f}s)", file=sys.stderr, flush=True)
            self._print_usage_details("reason_review", data, _elapsed)
            try:
                content = data["choices"][0]["message"]["content"]
                parsed = _parse_json_object(content)
                return parsed if parsed else default_response
            except Exception:
                return default_response

        # HTTP 방식
        url = f"{self.endpoint.rstrip('/')}/v1/chat/completions"
        body = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "top_p": self.top_p,
            "min_p": self.min_p,
            "repeat_penalty": self.repeat_penalty,
            "max_tokens": _reason_review_max_tokens,
            "response_format": {"type": "json_object"},
            "enable_thinking": self.enable_thinking,
            "chat_template_kwargs": {"enable_thinking": self.enable_thinking},
        }
        if self.server_type == "vllm":
            body["stream_options"] = {"include_usage": True}
        body = self._adapt_body_for_server(body)

        if self.stream:
            def _do_http_stream():
                content = self._http_stream_completion(url, body, "reason_review", messages)
                parsed = _parse_json_object(content)
                return parsed if parsed else default_response

            return retry_with_backoff(
                _do_http_stream,
                max_retries=self.max_retries,
                base_delay=self.retry_base_delay,
                exceptions=(httpx.HTTPError, httpx.TimeoutException, ConnectionError, OSError),
                on_failure=lambda e: default_response,
            )

        def _do_http():
            resp = _model_http_post(url, json=body, timeout=self.timeout_s)
            resp.raise_for_status()
            data = resp.json()
            usage = data.get("usage") if isinstance(data, dict) else None
            self.last_usage = usage
            self.last_usage_provenance = (
                "PROVIDER_REPORTED" if usage else "UNAVAILABLE"
            )
            self.last_model = data.get("model") if isinstance(data, dict) else None
            try:
                content = data["choices"][0]["message"]["content"]
                parsed = _parse_json_object(content)
                return parsed if parsed else default_response
            except Exception:
                return default_response

        return retry_with_backoff(
            _do_http,
            max_retries=self.max_retries,
            base_delay=self.retry_base_delay,
            exceptions=(httpx.HTTPError, httpx.TimeoutException, ConnectionError, OSError),
            on_failure=lambda e: default_response,
        )

    def analyze_metadata(self, payload: List[Dict[str, Any]]) -> Dict[str, Any]:
        """
        2단계: 작품(식별 결과 포함) 기반으로 담론 메타데이터(마이크로 태그/감성/드리프트/NSFW/세그먼트)를 추출.
        반환은 JSON object여야 한다.
        """
        import time as _time
        messages = [
            {"role": "system", "content": ANALYZE_PROMPT},
            {"role": "user", "content": __import__("json").dumps(payload, ensure_ascii=False)},
        ]
        self._dump_messages("analyze", messages)
        _start = _time.time()

        if self.backend == "local":
            llm = self._get_local_llm()
            ts = self._timestamp()
            print(f"[{ts}][llm-stream] analyze 생성 시작...", file=sys.stderr, flush=True)
            
            # think_stream 모드면 스트리밍으로 reasoning 출력
            if self.think_stream and self.stream:
                chunks = llm.create_chat_completion(
                    messages=messages,
                    temperature=self.temperature,
                    top_p=self.top_p,
                    min_p=self.min_p,
                    repeat_penalty=self.repeat_penalty,
                    max_tokens=self.max_tokens,  # LLM_MAX_TOKENS 환경변수로 통일 관리
                    grammar=None,
                    stream=True,
                )
                acc: List[str] = []
                token_count = 0
                last_chunk = None
                for chunk in chunks:
                    last_chunk = chunk
                    try:
                        delta = chunk["choices"][0].get("delta", {})
                        piece = delta.get("content", "")
                    except Exception:
                        piece = ""
                    if piece:
                        acc.append(piece)
                        token_count += 1
                        print(piece, end="", file=sys.stderr, flush=True)
                
                _elapsed = _time.time() - _start
                ts = self._timestamp()
                print(f"\n[{ts}][llm-stream] analyze 완료 ({_elapsed:.2f}s)", file=sys.stderr, flush=True)
                
                # usage 정보 출력
                usage = last_chunk.get("usage") if last_chunk and isinstance(last_chunk, dict) else None
                if self.print_timings:
                    print(f"[{ts}][llm-usage] ── analyze ──", file=sys.stderr, flush=True)
                    if usage:
                        print(f"  prompt_tokens: {usage.get('prompt_tokens', 0)}", file=sys.stderr, flush=True)
                        print(f"  completion_tokens: {usage.get('completion_tokens', token_count)}", file=sys.stderr, flush=True)
                        print(f"  total_tokens: {usage.get('total_tokens', 0)}", file=sys.stderr, flush=True)
                    else:
                        prompt_chars = sum(len(m.get("content", "")) for m in messages)
                        est_prompt_tokens = prompt_chars // 3
                        print(f"  prompt_tokens (추정): ~{est_prompt_tokens}", file=sys.stderr, flush=True)
                        print(f"  completion_tokens: {token_count}", file=sys.stderr, flush=True)
                        print(f"  total_tokens (추정): ~{est_prompt_tokens + token_count}", file=sys.stderr, flush=True)
                    print(f"  elapsed: {_elapsed:.2f}s", file=sys.stderr, flush=True)
                    if _elapsed > 0:
                        print(f"  response_tok/s: {token_count / _elapsed:.2f}", file=sys.stderr, flush=True)
                
                content = "".join(acc)
                # JSON 파싱 시도 (마크다운 펜스, think 블록 제거)
                try:
                    import re as _re
                    import json as _json
                    s = content.strip()
                    # 1) <think>...</think> 블록 제거 (있으면)
                    s = _re.sub(r"<think>[\s\S]*?</think>", "", s, flags=_re.IGNORECASE)
                    s = s.strip()
                    # 2) </think> 닫는 태그만 있는 경우도 제거 (간혹 열린 태그 없이 닫힘만 있음)
                    s = _re.sub(r"</think>", "", s, flags=_re.IGNORECASE)
                    s = s.strip()
                    # 3) markdown code fence에서 JSON 추출 (가장 마지막 fence 우선)
                    fence_matches = list(_re.finditer(r"```(?:json)?\s*([\s\S]*?)```", s, flags=_re.IGNORECASE))
                    if fence_matches:
                        # 마지막 코드 블록 사용 (reasoning 후 JSON 출력 패턴 대응)
                        s = fence_matches[-1].group(1).strip()
                    # 4) 직접 JSON 파싱 시도
                    try:
                        return _json.loads(s)
                    except Exception:
                        pass
                    # 5) 첫 번째 {...} 블록 추출 (non-greedy로 가장 바깥 객체 찾기)
                    brace_depth = 0
                    start_idx = -1
                    for i, c in enumerate(s):
                        if c == '{':
                            if brace_depth == 0:
                                start_idx = i
                            brace_depth += 1
                        elif c == '}':
                            brace_depth -= 1
                            if brace_depth == 0 and start_idx >= 0:
                                try:
                                    return _json.loads(s[start_idx:i+1])
                                except Exception:
                                    pass
                                start_idx = -1
                    return {}
                except Exception:
                    return {}
            
            # 비스트리밍 모드 (기존)
            data = llm.create_chat_completion(
                messages=messages,
                temperature=self.temperature,
                top_p=self.top_p,
                min_p=self.min_p,
                repeat_penalty=self.repeat_penalty,
                max_tokens=self.max_tokens,  # LLM_MAX_TOKENS 환경변수로 통일 관리
                grammar=None if self.think_stream else self._get_json_object_grammar(),
            )
            _elapsed = _time.time() - _start
            ts = self._timestamp()
            print(f"[{ts}][llm-stream] analyze 완료 ({_elapsed:.2f}s)", file=sys.stderr, flush=True)
            self._print_usage_details("analyze", data, _elapsed)
            try:
                self.last_usage = data.get("usage") if isinstance(data, dict) else None
                self.last_model = data.get("model") if isinstance(data, dict) else None
                content = data["choices"][0]["message"]["content"]
                return __import__("json").loads(content)
            except Exception:
                return {}

        url = f"{self.endpoint.rstrip('/')}/v1/chat/completions"
        body = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "top_p": self.top_p,
            "min_p": self.min_p,
            "repeat_penalty": self.repeat_penalty,
            "max_tokens": max(128, min(self.max_tokens, 512)),
            "response_format": {"type": "json_object"},
            # llama-server에서 GLM 모델의 thinking 활성화
            "enable_thinking": self.enable_thinking,
            "chat_template_kwargs": {"enable_thinking": self.enable_thinking},
        }
        body = self._adapt_body_for_server(body)
        
        # 스트리밍 모드면 HTTP 스트리밍 사용
        if self.stream:
            def _do_http_stream():
                import json as _json
                import re as _re
                content = self._http_stream_completion(url, body, "analyze", messages)
                # JSON 파싱 (think 블록, markdown fence 제거)
                s = content.strip()
                s = _re.sub(r"<think>[\s\S]*?</think>", "", s, flags=_re.IGNORECASE)
                s = _re.sub(r"</think>", "", s, flags=_re.IGNORECASE)
                s = s.strip()
                fence_matches = list(_re.finditer(r"```(?:json)?\s*([\s\S]*?)```", s, flags=_re.IGNORECASE))
                if fence_matches:
                    s = fence_matches[-1].group(1).strip()
                try:
                    return _json.loads(s)
                except Exception:
                    pass
                # {...} 블록 추출
                brace_depth = 0
                start_idx = -1
                for i, c in enumerate(s):
                    if c == '{':
                        if brace_depth == 0:
                            start_idx = i
                        brace_depth += 1
                    elif c == '}':
                        brace_depth -= 1
                        if brace_depth == 0 and start_idx >= 0:
                            try:
                                return _json.loads(s[start_idx:i+1])
                            except Exception:
                                pass
                            start_idx = -1
                return {}
            
            return retry_with_backoff(
                _do_http_stream,
                max_retries=self.max_retries,
                base_delay=self.retry_base_delay,
                exceptions=(httpx.HTTPError, httpx.TimeoutException, ConnectionError, OSError),
                on_failure=lambda e: {},
            )
        
        def _do_http():
            resp = _model_http_post(url, json=body, timeout=self.timeout_s)
            resp.raise_for_status()
            data = resp.json()
            self.last_usage = data.get("usage") if isinstance(data, dict) else None
            self.last_model = data.get("model") if isinstance(data, dict) else None
            try:
                content = data["choices"][0]["message"]["content"]
                return __import__("json").loads(content)
            except Exception:
                return {}
        
        return retry_with_backoff(
            _do_http,
            max_retries=self.max_retries,
            base_delay=self.retry_base_delay,
            exceptions=(httpx.HTTPError, httpx.TimeoutException, ConnectionError, OSError),
            on_failure=lambda e: {},
        )

    def _enrich_local(self, payload: List[Dict[str, Any]]) -> Dict[str, Any]:
        llm = self._get_local_llm()

        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": __import__("json").dumps(payload, ensure_ascii=False)},
        ]
        self._dump_messages("enrich", messages)

        # llama-cpp-python의 create_chat_completion은 OpenAI 호환 형태를 반환함
        data = llm.create_chat_completion(
            messages=messages,
            temperature=self.temperature,
            top_p=self.top_p,
            min_p=self.min_p,
            repeat_penalty=self.repeat_penalty,
            max_tokens=self.max_tokens,
            grammar=None if self.think_stream else self._get_json_array_grammar(),
        )
        if self.print_timings:
            try:
                llm.print_timings()
                llm.reset_timings()
            except Exception:
                pass
        return data

    def enrich_text(self, payload: List[Dict[str, Any]]) -> str:
        if self.backend == "local" and self.stream:
            self.last_usage = None
            self.last_model = None
            
            def _do_stream():
                return self._enrich_text_local_stream(payload)
            
            return retry_with_backoff(
                _do_stream,
                max_retries=self.max_retries,
                base_delay=self.retry_base_delay,
                exceptions=(Exception,),
                on_failure=lambda e: "[]",  # 빈 JSON 배열 반환
            )
        
        # HTTP 백엔드에서도 스트리밍 지원
        if self.backend == "http" and self.stream:
            self.last_usage = None
            self.last_model = None
            url = f"{self.endpoint.rstrip('/')}/v1/chat/completions"
            body = {
                "model": self.model,
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": __import__("json").dumps(payload, ensure_ascii=False)},
                ],
                "temperature": self.temperature,
                "top_p": self.top_p,
                "min_p": self.min_p,
                "repeat_penalty": self.repeat_penalty,
                "max_tokens": self.max_tokens,
                # llama-server에서 GLM 모델의 thinking 활성화
                "enable_thinking": self.enable_thinking,
                "chat_template_kwargs": {"enable_thinking": self.enable_thinking},
            }
            body = self._adapt_body_for_server(body)
            self._dump_messages("enrich_http_stream", body["messages"])
            
            def _do_http_stream():
                return self._http_stream_completion(url, body, "enrich", messages)
            
            return retry_with_backoff(
                _do_http_stream,
                max_retries=self.max_retries,
                base_delay=self.retry_base_delay,
                exceptions=(httpx.HTTPError, httpx.TimeoutException, ConnectionError, OSError),
                on_failure=lambda e: "[]",
            )

        data = self.enrich(payload)
        try:
            return data["choices"][0]["message"]["content"]
        except Exception:
            return str(data)

    def _enrich_text_local_stream(self, payload: List[Dict[str, Any]]) -> str:
        import time as _time
        llm = self._get_local_llm()
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": __import__("json").dumps(payload, ensure_ascii=False)},
        ]
        self._dump_messages("enrich_stream", messages)
        _start = _time.time()

        chunks = llm.create_chat_completion(
            messages=messages,
            temperature=self.temperature,
            top_p=self.top_p,
            min_p=self.min_p,
            repeat_penalty=self.repeat_penalty,
            max_tokens=self.max_tokens,
            grammar=None if self.think_stream else self._get_json_array_grammar(),
            stream=True,
        )

        acc: List[str] = []
        token_count = 0
        last_chunk = None  # 마지막 청크에서 usage 정보 추출용
        ts = self._timestamp()
        print(f"[{ts}][llm-stream] enrich 토큰 생성 시작...", file=sys.stderr, flush=True)
        for chunk in chunks:
            last_chunk = chunk  # 마지막 청크 저장
            try:
                delta = chunk["choices"][0].get("delta", {})
                piece = delta.get("content", "")
            except Exception:
                piece = ""
            if piece:
                acc.append(piece)
                token_count += 1
                # 진행 상황: 생성되는 텍스트를 stderr로 실시간 출력
                print(piece, end="", file=sys.stderr, flush=True)

        _elapsed = _time.time() - _start
        # stderr 줄 정리 및 토큰 사용량 표시
        ts = self._timestamp()
        if acc:
            print(f"\n[{ts}][llm-stream] enrich 완료 ({_elapsed:.2f}s)", file=sys.stderr, flush=True)

        # 스트리밍 마지막 청크에서 usage 정보 추출 시도
        usage = None
        if last_chunk and isinstance(last_chunk, dict):
            usage = last_chunk.get("usage")
        
        if self.print_timings:
            print(f"[{ts}][llm-usage] ── enrich_stream ──", file=sys.stderr, flush=True)
            if usage:
                # 정확한 usage 정보 사용
                prompt_tokens = usage.get("prompt_tokens", 0)
                completion_tokens = usage.get("completion_tokens", token_count)
                total_tokens = usage.get("total_tokens", prompt_tokens + completion_tokens)
                print(f"  prompt_tokens: {prompt_tokens}", file=sys.stderr, flush=True)
                print(f"  completion_tokens: {completion_tokens}", file=sys.stderr, flush=True)
                print(f"  total_tokens: {total_tokens}", file=sys.stderr, flush=True)
            else:
                # 폴백: 추정값 사용
                prompt_chars = sum(len(m.get("content", "")) for m in messages)
                est_prompt_tokens = prompt_chars // 3
                print(f"  prompt_tokens (추정): ~{est_prompt_tokens}", file=sys.stderr, flush=True)
                print(f"  completion_tokens: {token_count}", file=sys.stderr, flush=True)
                print(f"  total_tokens (추정): ~{est_prompt_tokens + token_count}", file=sys.stderr, flush=True)
            print(f"  elapsed: {_elapsed:.2f}s", file=sys.stderr, flush=True)
            if _elapsed > 0:
                print(f"  response_tok/s: {token_count / _elapsed:.2f}", file=sys.stderr, flush=True)
            try:
                llm.print_timings()
                llm.reset_timings()
            except Exception:
                pass

        return "".join(acc)
