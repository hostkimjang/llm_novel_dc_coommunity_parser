"""SearXNG와 브라우저가 보고한 차단을 엔진과 엔드포인트별로 기록한다.

hostkimjang/search-core@db215e1에서 가져와 브라우저와 같은 src/solverkit을 사용한다.
파서가 따로 예산을 관리하는 보조 엔진은 서버에서 먼저 분리한다. 모든 후보가
대기 중이면 원래 목록을 유지하고, 성공한 경로의 실패 횟수와 대기 시간을 초기화한다.

기본값은 비활성이다. 경로를 지정하면 SQLite에 상태를 저장하고 JSONL에 관측을 기록한다.
게이트 상태는 준비 상태 응답에만 덧붙이고 전체 서비스의 가용성 판정은 유지한다.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlsplit

from solverkit.chain import SolverSettings
from solverkit.classify import ProviderConfig
from solverkit.detect import (
    BLOCK_TEXT_PATTERN,
    CONSENT_HOST,
    CONSENT_TEXT_MARK,
    DEFAULT_CAPTCHA_SELECTOR,
)
from solverkit.host import BudgetFromDeadline
from solverkit.ledger import JsonlLedger, attempt_record
from solverkit.normalize import NORMALIZED_BLOCKS
from solverkit.normalize import block_path as _kit_block_path
from solverkit.normalize import normalize_block as _kit_normalize_block
from solverkit.persist import (
    CircuitLive,
    GateStore,
    LiveRouteState,
    restore_routes,
    serialize_routes,
)
from solverkit.policy import health_gate as _kit_health_gate

LOG = logging.getLogger("mcp_bridge.solver_gate")

VISIBLE_TEXT_LIMIT = 4000


# ── 엔진별 차단 신호 프리셋 ──
# 출처: 브라우저 서비스 GOOGLE_BLOCK_MARKERS + 키트 detect 규칙(구글 /sorry/·consent wall·
# 문구 패턴). 문구 마커는 소문자 비교. unresponsive_reasons가 비어 있으면 응답 실패 사유
# 어디든 차단 신호로 본다(기본) — 키워드를 지정하면 일치할 때만 승격한다(좁히기).


@dataclass(frozen=True)
class EngineBlockSignals:
    """엔진 하나의 차단 신호 표. 기본 프리셋 + 환경 확장(MCP_SOLVER_BLOCK_SIGNALS)으로 구성된다."""

    engine: str
    url_hosts: tuple[str, ...] = ()
    url_path_prefixes: tuple[str, ...] = ()
    text_markers: tuple[str, ...] = ()
    unresponsive_reasons: tuple[str, ...] = ()


DEFAULT_ENGINE_SIGNALS: dict[str, EngineBlockSignals] = {
    "google": EngineBlockSignals(
        engine="google",
        url_hosts=("sorry.google.com",),
        url_path_prefixes=("/sorry",),
        text_markers=("detected unusual traffic", "unusual traffic from your computer network"),
    ),
    "bing": EngineBlockSignals(
        engine="bing",
        text_markers=("captcha", "are you a human", "automated queries"),
    ),
    "naver": EngineBlockSignals(
        engine="naver",
        text_markers=("captcha",),
    ),
}


def load_engine_signals() -> dict[str, EngineBlockSignals]:
    """기본 프리셋에 MCP_SOLVER_BLOCK_SIGNALS(JSON)를 부분 갱신해 반영한다.

    형식: {"엔진": {"text_markers": [...], "url_hosts": [...],
                    "url_path_prefixes": [...], "unresponsive_reasons": [...]}}
    제공된 키만 해당 프리셋을 교체하고(미지정 키는 기본값 유지), 새 엔진 키는 프리셋으로
    추가한다. 잘못된 JSON은 경고 후 기본 프리셋을 쓴다(설정 오류가 검색을 실패시키지 않는다).
    """
    signals = dict(DEFAULT_ENGINE_SIGNALS)
    raw = os.getenv("MCP_SOLVER_BLOCK_SIGNALS", "").strip()
    if not raw:
        return signals
    try:
        loaded = json.loads(raw)
    except ValueError:
        LOG.warning("MCP_SOLVER_BLOCK_SIGNALS is not valid JSON — using defaults")
        return signals
    if not isinstance(loaded, dict):
        LOG.warning("MCP_SOLVER_BLOCK_SIGNALS is not a JSON object — using defaults")
        return signals
    for engine, spec in loaded.items():
        name = str(engine).strip().lower()
        if not name or not isinstance(spec, dict):
            continue
        current = signals.get(name) or EngineBlockSignals(engine=name)
        fields: dict[str, tuple[str, ...]] = {}
        for attr in ("url_hosts", "url_path_prefixes", "text_markers", "unresponsive_reasons"):
            value = spec.get(attr)
            if isinstance(value, list):
                fields[attr] = tuple(str(item).strip().lower() for item in value if str(item).strip())
        signals[name] = replace(current, **fields)
    return signals


def detect_engine_block(
    engine: str,
    *,
    http_status: int | None = None,
    unresponsive_detail: str = "",
    text: str | None = None,
    url: str | None = None,
    captcha_widget: bool = False,
    signals: dict[str, EngineBlockSignals] | None = None,
) -> str | None:
    """엔진 하나의 차단 신호를 판정한다(화면·HTTP·응답 실패 사유 모두 입력 가능). 없으면 None.

    키트 detect.block_reason의 화면 신호 규칙(URL·위젯·문구)을 저장소 엔진 축으로 일반화한
    것이다. 구글 /sorry/ 규칙은 프리셋으로 보존된다. 반환값은 인시던트 block_type 어휘를
    따른다(정규화 매핑이 소비한다):
        consent_wall | captcha_sorry | captcha_widget | captcha_text
        http_403_access_denied | http_429_rate_limit | engine_unresponsive
    """
    table = signals if signals is not None else DEFAULT_ENGINE_SIGNALS
    spec = table.get((engine or "").strip().lower())
    parts = urlsplit(url or "")
    host = (parts.hostname or "").lower()
    path = parts.path or ""
    text_low = (text or "")[:VISIBLE_TEXT_LIMIT].lower()

    # 1) 공통 화면 신호(키트 detect와 같은 우선순위) — consent wall
    if host == CONSENT_HOST or CONSENT_TEXT_MARK in text_low:
        return "consent_wall"
    # 2) 엔진별 URL 신호(구글 /sorry/ 프리셋 포함)
    if spec is not None:
        if host and host in spec.url_hosts:
            return "captcha_sorry" if (engine or "").lower() == "google" else "captcha_text"
        if path and any(path.startswith(prefix) for prefix in spec.url_path_prefixes):
            return "captcha_sorry" if (engine or "").lower() == "google" else "captcha_text"
    # 3) 위젯(페이지 표면 기반 probing에서만 참이 된다)
    if captcha_widget:
        return "captcha_widget"
    # 4) 공통 문구 패턴(키트 BLOCK_TEXT_PATTERN)
    if text and BLOCK_TEXT_PATTERN.search(text[:VISIBLE_TEXT_LIMIT]):
        return "captcha_text"
    # 5) 엔진별 문구 마커
    if spec is not None and text:
        for marker in spec.text_markers:
            if marker and marker in text_low:
                return "captcha_text"
    # 6) HTTP 상태 신호
    if http_status == 429:
        return "http_429_rate_limit"
    if http_status == 403:
        return "http_403_access_denied"
    # 7) 응답 실패 사유 — 기본은 차단 신호로 본다. 엔진별 키워드 설정이 있으면 일치할 때만.
    detail_low = (unresponsive_detail or "").lower()
    if detail_low:
        if spec is not None and spec.unresponsive_reasons and not any(
            word in detail_low for word in spec.unresponsive_reasons
        ):
            return None
        return "engine_unresponsive"
    return None


# ── 정규화 매핑 확장(키트 표의 사본 — 저장소 엔진 축) ──
# 키트 규칙: 구글은 원표 그대로(위임), 그 외 엔진은 같은 block_type 계열을 <엔진>_<계열>로
# 환원한다. 표에 없는 엔진·유형은 "other"(키트 규약 — 인프라 오류 등은 그대로 둔다).


EXTENDED_NORMALIZED_BLOCKS = NORMALIZED_BLOCKS | frozenset(
    {
        "bing_captcha", "bing_rate_limit", "bing_access_denied",
        "naver_captcha", "naver_rate_limit", "naver_access_denied",
    }
)


def normalize_block_ext(engine: str, block_type: str, http_status: int | None = None) -> str:
    """block_type(+http_status)를 normalized_block으로 환원한다(엔진 인시던트 축 확장).

    구글은 키트 매핑을 그대로 위임하고(기본 매핑 불변), bing·naver 등 저장소 엔진은 같은
    계열 접두(captcha_*, http_429_rate_limit, http_403_access_denied)를 <엔진>_<계열>로
    환원한다. 미확인 엔진·유형은 "other".
    """
    name = (engine or "").strip().lower()
    if name == "google":
        return _kit_normalize_block(name, block_type, http_status)
    kind = block_type or ""
    if kind.startswith("captcha_"):
        candidate = f"{name}_captcha"
    elif kind == "http_429_rate_limit" or http_status == 429:
        candidate = f"{name}_rate_limit"
    elif kind == "http_403_access_denied" or http_status == 403:
        candidate = f"{name}_access_denied"
    else:
        return "other"
    return candidate if candidate in EXTENDED_NORMALIZED_BLOCKS else "other"


def _env_float(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


class SolverGate:
    """경로별로 재시도 가능 시각을 관리한다.

    경로 키는 엔진 이름 또는 엔드포인트 URL이다. 프로세스 안에서는 monotonic 시계를 쓰고
    재시작 후 남은 시간을 복원할 수 있도록 저장할 때만 실제 시각으로 변환한다.
    브리지는 동기 요청을 스레드 풀로 보내므로 상태 조회와 갱신, 저장을 잠금으로 보호한다.
    """

    def __init__(
        self,
        *,
        enabled: bool,
        strike_threshold: int = 2,
        cooldown_sec: float = 900.0,
        cooldown_max_sec: float = 7200.0,
        circuit_failures: int = 3,
        store: GateStore | None = None,
        ledger: JsonlLedger | None = None,
        settings: SolverSettings | None = None,
        signals: dict[str, EngineBlockSignals] | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        log: logging.Logger | None = None,
    ) -> None:
        self._enabled = bool(enabled)
        self._strike_threshold = max(1, int(strike_threshold))
        self._cooldown_sec = max(0.0, float(cooldown_sec))
        self._cooldown_max_sec = max(self._cooldown_sec, float(cooldown_max_sec))
        self._circuit_failures = max(1, int(circuit_failures))
        self._store = store
        self._restore_failed = False
        self._ledger = ledger
        self._settings = settings
        self._signals = dict(signals) if signals is not None else load_engine_signals()
        self._clock = clock
        self._wall = wall
        self._log = log or LOG
        self._routes: dict[str, LiveRouteState] = {}
        self._episode_started: dict[str, float] = {}
        self._last_vlm_health: tuple[bool, str] | None = None
        self._lock = threading.RLock()
        if store is not None:
            store.attach_export(self.export)

    # — 구성 —
    @classmethod
    def from_env(cls) -> SolverGate:
        """환경에서 게이트를 조립한다. 마스터 스위치는 키트 규약(SOLVERKIT_SOLVER_ENABLED).

        브리지 운영 항목(MCP_SOLVER_*)은 저장소 관례대로 직접 읽는다:
            MCP_SOLVER_GATE_STATE      게이트 상태 SQLite 경로(기본 빈 값 = 메모리 전용)
            MCP_SOLVER_LEDGER_DIR      원장 디렉터리(기본 빈 값 = 기록 없음)
            MCP_SOLVER_BLOCK_SIGNALS   엔진별 차단 신호 확장(JSON)
            MCP_SOLVER_STRIKE_THRESHOLD / MCP_SOLVER_COOLDOWN_SEC /
            MCP_SOLVER_COOLDOWN_MAX_SEC / MCP_SOLVER_CIRCUIT_FAILS   게이트 정책
        켜져 있고 경로가 있으면 기동 시 저장된 상태를 복원한다(재시작 연속성 — 카운터·잔여).
        """
        settings = SolverSettings.from_env()
        if not settings.enabled:
            return cls(enabled=False, settings=settings, signals={})
        store: GateStore | None = None
        state_path = os.getenv("MCP_SOLVER_GATE_STATE", "").strip()
        if state_path:
            store = GateStore(
                state_path,
                flush_seconds=_env_float("MCP_SOLVER_GATE_FLUSH_SEC", 5.0, 0.05, 3600.0),
            )
        ledger = None
        ledger_dir = os.getenv("MCP_SOLVER_LEDGER_DIR", "").strip()
        if ledger_dir:
            ledger = JsonlLedger(ledger_dir)
        gate = cls(
            enabled=settings.enabled,
            strike_threshold=int(_env_float("MCP_SOLVER_STRIKE_THRESHOLD", 2, 1, 100)),
            cooldown_sec=_env_float("MCP_SOLVER_COOLDOWN_SEC", 900.0, 0.0, 86400.0),
            cooldown_max_sec=_env_float("MCP_SOLVER_COOLDOWN_MAX_SEC", 7200.0, 0.0, 604800.0),
            circuit_failures=int(_env_float("MCP_SOLVER_CIRCUIT_FAILS", 3, 1, 1000)),
            store=store,
            ledger=ledger,
            settings=settings,
        )
        if store is not None:
            gate.restore()
        return gate

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def settings(self) -> SolverSettings | None:
        return self._settings

    @property
    def ledger(self) -> JsonlLedger | None:
        return self._ledger

    # — 조회(엔진 선택 필터) —
    def gated_engines(self, csv_engines: str) -> tuple[str, list[dict[str, Any]]]:
        """차단 중(쿨다운·서킷 오픈)인 엔진을 엔진 목록에서 빼낸다.

        반환 (보낼 엔진 CSV, 뺀 목록 [{engine, reason, retry_after_sec}]). 다 빼야 할 때는
        검색을 중단하지 않도록 원래 목록을 그대로 보낸다. 만료된 경로는 다시 후보에 포함한다.
        """
        if not self._enabled or not csv_engines:
            return csv_engines, []
        now = self._clock()
        kept: list[str] = []
        dropped: list[dict[str, Any]] = []
        with self._lock:
            for name in [part.strip() for part in csv_engines.split(",") if part.strip()]:
                gate_info = self._route_gate_info(name, now)
                if gate_info is None:
                    kept.append(name)
                else:
                    dropped.append(
                        {"engine": name, "reason": gate_info[0], "retry_after_sec": gate_info[1]}
                    )
        if dropped and not kept:
            self._log.info("solver gate: all engines gated (%s) — proceeding unfiltered", csv_engines)
            return csv_engines, []
        return ",".join(kept), dropped

    def _route_gate_info(self, route: str, now: float) -> tuple[str, float] | None:
        """잠금을 보유한 상태에서 경로를 가장 오래 막는 사유와 남은 초를 구한다."""
        state = self._routes.get(route)
        if state is None:
            return None
        until, reason = now, ""
        for block, default in ((state.blocked, "blocked"), (state.soft_blocked, "soft_throttle")):
            if block and block[0] > until:
                until, reason = block[0], block[1] or default
        circuit = state.circuit
        if circuit and circuit.state == "open" and circuit.until > until:
            until, reason = circuit.until, "circuit_open"
        return (reason, round(until - now, 1)) if reason else None

    def gated_endpoints(self, urls: list[str]) -> tuple[list[str], list[dict[str, Any]]]:
        """기존 백오프를 거친 주소 중 현재 사용할 수 있는 후보를 고른다.

        HTTP 403·429 또는 제한이 의심되는 빈 응답이 있으면 해당 주소를 잠시 제외한다.
        모든 후보를 제외해야 하는 경우에는 원래 순서를 유지한다.
        """
        if not self._enabled or not urls:
            return list(urls), []
        now = self._clock()
        kept: list[str] = []
        dropped: list[dict[str, Any]] = []
        with self._lock:
            for url in urls:
                gate_info = self._route_gate_info(url, now)
                if gate_info is None:
                    kept.append(url)
                else:
                    dropped.append({"endpoint": url, "reason": gate_info[0], "retry_after_sec": gate_info[1]})
        if dropped and not kept:
            self._log.info("solver gate: all endpoints gated (%s) — proceeding unfiltered", urls)
            return list(urls), []
        return kept, dropped

    # — 기록(신호 관측) —
    def observe_unresponsive(self, engine: str, detail: str = "", *, source: str = "searxng") -> bool:
        """엔진별 설정에 해당하는 차단 사유를 기록했으면 True를 반환한다."""
        if not self._enabled:
            return False
        reason = detect_engine_block(engine, unresponsive_detail=detail, signals=self._signals)
        if reason is None:
            return False
        self._record_signal(engine, reason, detail=detail[:160], source=source)
        return True

    def observe_http_status(self, route: str, status: int | None, *, source: str = "searxng") -> None:
        """엔드포인트의 HTTP 상태 신호(403·429만 — 나머지는 기존 백오프가 담당)."""
        if not self._enabled or status not in (403, 429):
            return
        reason = "http_429_rate_limit" if int(status) == 429 else "http_403_access_denied"
        self._record_signal(route, reason, http_status=int(status), source=source)

    def observe_success(self, route: str) -> None:
        """결과가 나온 경로의 카운터를 리셋하고 서킷을 닫는다."""
        if not self._enabled:
            return
        with self._lock:
            state = self._routes.get(route)
            if state is None:
                return
            changed = bool(
                state.strikes or state.soft_strikes or state.blocked or state.soft_blocked
                or (state.circuit is not None and state.circuit.state != "closed")
            )
            state.strikes = 0
            state.soft_strikes = 0
            state.blocked = None
            state.soft_blocked = None
            if state.circuit is not None:
                state.circuit.state = "closed"
                state.circuit.failures = 0
                state.circuit.until = 0.0
                state.circuit.probe_until = 0.0
            self._episode_started.pop(route, None)
            if changed:
                self._notify_store("periodic")

    def observe_soft_throttle(self, route: str) -> None:
        """빈 응답에 제한 정황이 동반되면 임계 횟수부터 고정 시간 동안 쉬게 한다."""
        if not self._enabled:
            return
        now = self._clock()
        with self._lock:
            state = self._routes.setdefault(route, LiveRouteState())
            state.soft_strikes += 1
            outcome = "soft_strike"
            if state.soft_strikes >= self._strike_threshold:
                state.soft_blocked = (now + self._cooldown_sec, "soft_throttle")
                outcome = "soft_cooling"
            self._record_ledger(
                route, outcome, strikes=state.soft_strikes, reason="soft_throttle",
                detail="", source="searxng", duration_s=None,
            )
            self._notify_store("periodic")

    def record_escalation(self, route: str, category: str, *, detail: str = "", source: str = "searxng") -> None:
        """시도가 끝날 때까지 문제가 남아 있으면 그 시점부터 다시 대기한다."""
        if not self._enabled:
            return
        now = self._clock()
        with self._lock:
            state = self._routes.setdefault(route, LiveRouteState())
            wait = self._cooldown(state.strikes)
            state.blocked = (now + wait, category)
            started = self._episode_started.setdefault(route, now)
            self._record_ledger(
                route, "escalated", strikes=state.strikes, reason=category,
                detail=detail, source=source, duration_s=max(0.0, now - started),
            )
            self._notify_store("periodic")

    def _cooldown(self, exponent: int) -> float:
        # 단일 경로에서 실패가 계속돼도 거대한 정수를 float로 변환하지 않는다.
        return min(self._cooldown_max_sec, self._cooldown_sec * 2.0 ** min(1023, max(0, exponent)))

    def _record_signal(
        self, route: str, reason: str, *, detail: str = "",
        http_status: int | None = None, source: str = "searxng",
    ) -> None:
        """차단 한 건을 기록하고 실패 횟수, 쿨다운과 서킷 상태를 갱신한다."""
        now = self._clock()
        with self._lock:
            state = self._routes.setdefault(route, LiveRouteState())
            was_open = bool(state.circuit is not None and state.circuit.state == "open")
            state.strikes += 1
            wait = self._cooldown(state.strikes - 1)
            state.blocked = (now + wait, reason)
            outcome = "cooling" if state.strikes >= self._strike_threshold else "strike"
            if state.strikes >= self._circuit_failures:
                circuit = state.circuit or CircuitLive()
                if was_open:
                    # 이미 열려 있는 중 추가 신호 — 폭주 방지를 위해 지수 증가 없이 연장만.
                    circuit.until = max(float(circuit.until or 0.0), now + self._cooldown_sec)
                    circuit.generation += 1
                    outcome = "circuit_reopen"
                else:
                    circuit.state = "open"
                    circuit.failures = state.strikes
                    circuit.until = now + self._cooldown_max_sec
                    outcome = "circuit_open"
                state.circuit = circuit
            started = self._episode_started.setdefault(route, now)
            self._record_ledger(
                route, outcome, strikes=state.strikes, reason=reason, detail=detail,
                http_status=http_status, source=source, duration_s=max(0.0, now - started),
            )
            self._notify_store("impact" if outcome.startswith("circuit") else "periodic")

    def _record_ledger(
        self, route: str, outcome: str, *, strikes: int, reason: str, detail: str,
        source: str, http_status: int | None = None, duration_s: float | None = None,
    ) -> None:
        """attempts.jsonl에 한 건을 기록한다. 기록 실패 시 경고를 남긴다."""
        if self._ledger is None:
            return
        engine = route if route and "://" not in route and not route.startswith("http") else ""
        try:
            record = attempt_record(
                aid=route,
                mode="solver_gate",
                outcome=outcome,
                rounds=int(strikes),
                timeline=[{"round": 0, "type": "gate", "action": reason, "detail": detail[:160]}],
                duration_s=duration_s,
                engine=engine or None,
                block_type=reason,
                http_status=http_status,
                normalized_block=normalize_block_ext(engine, reason, http_status) if engine else "other",
                block_path=_kit_block_path(source),
                source=source,
            )
            self._ledger.append_attempt(record)
        except Exception:  # noqa: BLE001 — 원장 실패가 게이트 판정을 바꾸지 않는다
            self._log.warning("solver gate ledger append failed route=%s", route, exc_info=True)

    def _notify_store(self, kind: str) -> None:
        if self._store is not None:
            self._store.notify_change(kind)

    # — 영속화(키트 규약: 시계 변환·만료 버림·강등) —
    def export(self) -> dict:
        with self._lock:
            return serialize_routes(self._routes, mono_now=self._clock(), wall_now=self._wall())

    def restore(self) -> int:
        """저장된 게이트 상태를 복원한다(재시작 후 카운터·잔여 연속성). 반환 복원한 경로 수."""
        if not self._enabled or self._store is None:
            return 0
        try:
            snapshot = self._store.load()
        except (OSError, sqlite3.Error):
            # 읽지 못한 기존 파일에 빈 스냅샷을 덮어쓰지 않는다.
            self._restore_failed = True
            self._log.warning("solver gate restore failed, using memory only", exc_info=True)
            return 0
        self._restore_failed = False
        if not snapshot:
            return 0
        with self._lock:
            count = restore_routes(
                self._routes, snapshot,
                mono_now=self._clock(), wall_now=self._wall(),
                cooldown_max=self._cooldown_max_sec,
            )
        if count:
            self._log.info("solver gate restored %d route(s) from %s", count, self._store.path)
        return count

    def flush_if_due(self) -> bool:
        if not self._enabled or self._store is None or self._restore_failed:
            return False
        with self._lock:
            return self._store.flush_if_due()

    def final_flush(self) -> bool:
        if not self._enabled or self._store is None or self._restore_failed:
            return False
        with self._lock:
            return self._store.final_flush()

    # — 상태 노출(준비 상태 정합 — 전체 ok/degraded 판정은 건드리지 않는다) —
    def status(self) -> dict:
        now = self._clock()
        with self._lock:
            routes: dict[str, Any] = {}
            for route, state in sorted(self._routes.items()):
                entry: dict[str, Any] = {"strikes": int(state.strikes), "soft_strikes": int(state.soft_strikes)}
                blocked = state.blocked
                if blocked and float(blocked[0]) > now:
                    entry["blocked_reason"] = str(blocked[1] or "")
                    entry["blocked_remaining_s"] = round(float(blocked[0]) - now, 1)
                soft = state.soft_blocked
                if soft and float(soft[0]) > now:
                    entry["soft_blocked_remaining_s"] = round(float(soft[0]) - now, 1)
                circuit = state.circuit
                if circuit is not None and (circuit.state != "closed" or circuit.failures):
                    entry["circuit"] = {
                        "state": circuit.state,
                        "failures": int(circuit.failures),
                        "generation": int(circuit.generation),
                        "open_remaining_s": round(max(0.0, float(circuit.until or 0.0) - now), 1),
                    }
                routes[route] = entry
        return {
            "enabled": self._enabled,
            "routes": routes,
            "persist": {
                "path": str(self._store.path) if self._store is not None else None,
                "degraded": self._restore_failed or bool(self._store and self._store.degraded),
            },
            "ledger": self._ledger is not None,
            "vlm": self._vlm_status(),
        }

    def _vlm_status(self) -> dict:
        provider = self._settings.provider if self._settings is not None else ProviderConfig()
        status: dict[str, Any] = {"configured": bool(provider.configured)}
        if self._last_vlm_health is not None:
            ok, detail = self._last_vlm_health
            status["last_health"] = {"ok": bool(ok), "detail": detail[:160]}
        return status

    def note_vlm_health(self, ok: bool, detail: str) -> None:
        """상태 확인 결과를 기록한다(준비 상태 노출용 — 준비 판정에는 반영하지 않는다)."""
        self._last_vlm_health = (bool(ok), str(detail or ""))

    # — 체인 연결(페이지 표면 주입 시) —
    def blocked_routes(self) -> list[tuple[str, str]]:
        """쿨다운 중인 경로와 사유를 반환한다.

        전송 시각의 엔진 필터와 달리 여기서는 하드 쿨다운 중인 경로만 돌려준다.
        """
        now = self._clock()
        with self._lock:
            out: list[tuple[str, str]] = []
            for route, state in sorted(self._routes.items()):
                blocked = state.blocked
                if blocked and float(blocked[0]) > now:
                    out.append((route, str(blocked[1] or "")))
            return out

    def budget_contract(self, deadline: float | None) -> BudgetFromDeadline:
        """호스트 예산 계약 — 데드라인(monotonic)에서 잔여를 계산한다.

        체인에는 같은 계약을 deadline 인자로 전달한다(solve_challenge가 내부에서 소진량을
        계산한다). 프로바이더를 직접 부르는 후속 연결자가 쓰는 표면이다.
        """
        return BudgetFromDeadline(deadline)


def _kit_reason_to_block_type(reason: str | None) -> str | None:
    """키트 화면 판정 문구(block_reason/probe_page 반환값)를 인시던트 block_type 어휘로 환원한다.

    키트 detect는 사람 읽기 좋은 문구를 돌려준다("google sorry page", "block text: ..."). 체인
    연결 경계에서 이 모듈의 block_type 어휘(captcha_*/consent_wall)로 맞춘다 — 정규화 매핑과
    에스컬레이션 기록이 같은 축을 쓰게 하기 위해서다. 알려지지 않은 화면 차단은 챌린지 계열로
    본다(보수적 — 체인의 분류 단계가 유형을 가린다). consent wall은 별도 경로(체인 대상 아님).
    """
    if reason is None:
        return None
    if reason == "consent wall":
        return "consent_wall"
    if reason == "google sorry page":
        return "captcha_sorry"
    if reason == "captcha widget":
        return "captcha_widget"
    if reason.startswith("block text:"):
        return "captcha_text"
    return "captcha_text"


def observe_searxng_response(
    gate: SolverGate, data: dict[str, Any],
    record: dict[str, Any] | None = None,
) -> None:
    """보조 엔진을 분리한 SearXNG 응답에서 차단과 성공을 확인한다.

    실제 결과가 있는 엔진만 초기화한다. 결과가 없다는 사실만으로는 차단을 기록하지 않는다.
    """
    if not gate.enabled or not isinstance(data, dict):
        return
    counts: dict[str, int] = {}
    if isinstance(record, dict):
        raw_counts = record.get("engine_result_counts")
        if isinstance(raw_counts, dict):
            counts = {str(key): int(value) for key, value in raw_counts.items() if isinstance(value, int)}
    failures = data.get("unresponsive_engines")
    observed = set()
    for entry in failures if isinstance(failures, (list, tuple)) else ():
        name = entry[0] if isinstance(entry, (list, tuple)) and entry else entry
        if not isinstance(name, str) or not name.strip():
            continue
        name = name.strip()
        if name in observed:
            continue
        detail = ""
        if isinstance(entry, (list, tuple)) and len(entry) > 1:
            detail = str(entry[1] or "")[:160]
        if gate.observe_unresponsive(name, detail=detail or "unresponsive", source="searxng"):
            observed.add(name)
    for engine, count in counts.items():
        if count > 0:
            gate.observe_success(engine)


def observe_browser_response(gate: SolverGate, payload: dict[str, Any]) -> None:
    """제공자별 새 차단만 센다. 후속 제공자가 성공해도 앞선 차단은 남는다."""
    if not gate.enabled or not isinstance(payload, dict) or payload.get("cached"):
        return
    diagnostics = payload.get("diagnostics") or []
    if not isinstance(diagnostics, (list, tuple)):
        return
    if diagnostics:
        providers = [
            d.get("provider") for d in diagnostics
            if isinstance(d, dict) and d.get("outcome") == "blocked" and not d.get("solver_cleared")
        ]
    else:
        providers = payload.get("blocked_providers") or []
        if not isinstance(providers, (list, tuple)):
            return
        if not providers and payload.get("blocked"):
            providers = [payload.get("provider")]
    engines = {"cloak": "google", "playwright": "google", "ucd": "google", "google": "google", "naver": "naver"}
    seen = set()
    for provider in providers:
        name = str(provider or "").strip().lower()
        engine = engines.get(name)
        if engine and engine not in seen:
            gate.observe_unresponsive(engine, detail=f"headless blocked (provider={name})", source="browser")
            seen.add(engine)
    winner = engines.get(str(payload.get("provider") or "").strip().lower())
    if winner and payload.get("results") and winner not in seen:
        gate.observe_success(winner)


def run_solver_for_route(
    gate: SolverGate,
    route: str,
    *,
    deadline: float | None,
    page_factory: Callable[[], Any] | None,
    captcha_selector: str = DEFAULT_CAPTCHA_SELECTOR,
    clock: Callable[[], float] = time.monotonic,
) -> dict | None:
    """호스트가 이미 연 페이지를 제공할 때만 해당 엔진의 차단 상태를 다시 확인한다.

    페이지가 정상이면 오래된 상태를 지운다. 확인 실패나 동의 화면은 기존 상태를 유지한다.
    deadline과 clock은 같은 monotonic 시계를 사용한다. 기본 배포에서는 브라우저 서비스가
    페이지를 소유하므로 MCP 브리지에서 이 함수를 호출하지 않는다.
    """
    if not gate.enabled or page_factory is None or gate.settings is None:
        return None
    from solverkit import chain as kit_chain
    from solverkit import detect as kit_detect

    if "://" in route or route.startswith("http"):
        return None  # 엔드포인트 — 페이지 확인 대상이 아니다
    engine = route
    try:
        page = page_factory()
    except Exception:
        LOG.warning("solver page factory failed route=%s", route, exc_info=True)
        return None

    def probe(status: int | None):
        counter = getattr(page, "solver_count_results", None)
        return kit_detect.probe_page(
            page, engine,
            captcha_selector=captcha_selector,
            count_results=counter if callable(counter) else None,
            http_status=status,
        )

    try:
        state = probe(None)
    except Exception:
        LOG.warning("solver page probe failed route=%s", route, exc_info=True)
        return None
    if state.blocked_reason is None:
        # 페이지가 정상이면 게이트 신호는 낡은 것 — 카운터를 리셋한다.
        gate.observe_success(route)
        return {"route": route, "cleared": True, "category": None, "stale": True}
    if _kit_reason_to_block_type(state.blocked_reason) == "consent_wall":
        return None  # consent wall — 챌린지 아님(체인 별도 경로), 차단 상태를 유지한 채 종료

    def health_probe(config, *, timeout_s=None):
        ok, detail = _kit_health_gate(config, timeout_s=timeout_s)
        gate.note_vlm_health(ok, detail)
        return ok, detail

    try:
        outcome = kit_chain.solve_challenge(
            page,
            probe=probe,
            captcha_selector=captcha_selector,
            profile=None,
            deadline=deadline,
            settings=gate.settings,
            ledger=gate.ledger,
            aid=route,
            health_probe=health_probe,
            clock=clock,
        )
    except Exception:
        LOG.warning("solver chain failed route=%s", route, exc_info=True)
        return None
    solver = dict(outcome.solver or {})
    solver.update({"route": route, "cleared": bool(outcome.cleared), "category": outcome.category})
    if outcome.cleared:
        gate.observe_success(route)
    elif outcome.category:
        # 체인 에스컬레이션의 관측 경로는 페이지 표면 제공자가 달라 알 수 없다(키트 규약: other).
        gate.record_escalation(route, outcome.category, source="other",
                               detail=str(getattr(outcome.verdict, "reason", "") or "")[:160])
    return solver
