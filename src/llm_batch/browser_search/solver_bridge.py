"""solverkit 해결 체인을 이 서비스의 차단 지점에 연결한다 — 기본 off.

vulnforge에서 이식한 검색 챌린지 솔버 키트(`src/solverkit`, 출처는 NOTICE.md)를
Google/Naver 차단 화면 처리에 연결하는 브리지다. 마스터 스위치는 키트 규약대로
`SOLVERKIT_SOLVER_ENABLED`(기본 false)이고, 꺼져 있으면 페이지·프로바이더·장부를
전혀 만지지 않는다 — 기존 차단 동작(제공자 쿨다운, blocked 표시)과 응답 모양이 그대로다.

켜면 차단이 관측된 페이지에서 해결 루프(감지->캡처->분류->재시도->기록->에스컬레이션)를
한 번 시도한다. 통과하면 호출자가 결과 재추출을 계속하고, 통과하지 못하면 기존 차단
경로를 타되 시도 요약이 `/search` 응답의 `solver` 키에 실린다(개입했을 때만 추가).
행동기(클릭·입력)는 키트 액션 화이트리스트를 따라 기본 off다 — 구조 단계만 돈다.

설정(자세한 표와 롤백: docs/devs/BROWSER_SEARCH_SOLVER_KO.md):
  - 키트 설정표(`SOLVERKIT_*`): 프로바이더 엔드포인트·모델·키, 예산
    (`SOLVERKIT_SOLVER_BUDGET_S`, 기본 20초), 장부 디렉터리(`SOLVERKIT_LEDGER_DIR`).
  - `BROWSER_SEARCH_SOLVER_ENGINES`(기본 `google,naver`): 엔진별 개입 범위.
  - `BROWSER_SEARCH_SOLVER_CAPTCHA_SELECTOR`(기본 빈 값=키트 기본 셀렉터): 챌린지 위젯 조회.

브리지가 남은 검색 시간을 전달하면 키트 예산과 함께 적용한다.
직접 호출에서 기한을 생략하면 키트 예산만 사용한다.
"""
from __future__ import annotations

import logging
import os
import re
import time
import uuid
from typing import Any, Callable, Dict, Optional

from solverkit import envutil
from solverkit.adapters.playwright_page import missing_surface
from solverkit.chain import SolverSettings, solve_challenge
from solverkit.classify import OpenAICompatProvider
from solverkit.detect import DEFAULT_CAPTCHA_SELECTOR, probe_page
from solverkit.ledger import JsonlLedger
from solverkit.normalize import apply_normalization

LOG = logging.getLogger("llm_batch.browser_search.solver")

DEFAULT_ENGINES = ("google", "naver")


def _host_str(name: str, default: str = "") -> str:
    raw = os.getenv(name)
    if raw is None:
        return default
    raw = raw.strip()
    return raw if raw else default


def allowed_engines() -> tuple:
    raw = _host_str("BROWSER_SEARCH_SOLVER_ENGINES", ",".join(DEFAULT_ENGINES))
    tokens = {token.strip().lower() for token in raw.split(",") if token.strip()}
    return tuple(sorted(tokens))


def engine_allowed(engine: str) -> bool:
    return (engine or "").strip().lower() in allowed_engines()


def captcha_selector() -> str:
    return _host_str("BROWSER_SEARCH_SOLVER_CAPTCHA_SELECTOR") or DEFAULT_CAPTCHA_SELECTOR


def build_ledger() -> Optional[JsonlLedger]:
    directory = envutil.env_str("LEDGER_DIR", "")
    return JsonlLedger(directory) if directory else None


def _make_aid(engine: str, purpose: str) -> str:
    scope = re.sub(r"[^a-z0-9_-]+", "-", (purpose or "").strip().lower())[:32].strip("-")
    return "browser-search-%s-%s-%s" % (scope or "anon", engine, uuid.uuid4().hex[:10])


def empty_summary() -> Dict[str, Any]:
    """개입하지 않았을 때의 요약 — 응답에는 싣지 않는다(attempted=False)."""
    return {"attempted": False, "cleared": False, "category": None,
            "normalized_block": None, "block_path": None, "solver": None,
            "gate": None, "error": None}


def health_snapshot() -> Dict[str, Any]:
    """healthz에 실을 설정 요약 — 호출 시점 환경 변수를 그대로 읽는다."""
    settings = SolverSettings.from_env()
    return {
        "enabled": settings.enabled,
        "engines": list(allowed_engines()),
        "provider_configured": settings.configured,
        "provider_model": settings.provider.model,
        "ledger_dir_set": bool(envutil.env_str("LEDGER_DIR", "")),
    }


def try_solve_blocked_page(page: Any, *, engine: str, route: str = "", query: str = "",
                           purpose: str = "", deadline: float | None = None,
                           count_results: Optional[Callable[[], int]] = None,
                           model_provider: Any = None,
                           health_probe: Optional[Callable[..., tuple]] = None) -> Dict[str, Any]:
    """차단이 관측된 페이지 하나에 대해 해결 루프를 한 번 시도한다. 예외를 밖으로 던지지 않는다.

    `route`는 호스트 제공자 이름(cloak·playwright·naver 등)으로 로그·기록용이다.
    `count_results`는 현재 페이지의 결과 행 수를 돌려주는 콜백이어야 한다 — 체인이 재시도
    후 통과(cleared)를 판정할 때 쓴다. `model_provider`/`health_probe`는 시험·호스트 주입
    지점이고, 넘기지 않으면 `SOLVERKIT_*` 설정으로 키트가 만든다.
    반환 요약의 `cleared`가 참이면 호출자는 `page`에서 결과를 다시 추출한다.
    """
    summary = empty_summary()
    engine = (engine or "").strip().lower()
    try:
        settings = SolverSettings.from_env()
        if not settings.enabled or not engine_allowed(engine):
            return summary
        # 키트가 응답 처리에 남기는 3초조차 없으면 페이지나 모델에 접근하지 않는다.
        if settings.budget_s <= 0 or (deadline is not None and deadline - time.monotonic() <= 3.0):
            return summary
        missing = missing_surface(page)
        if missing:
            summary.update(attempted=True, error="page surface missing: %s" % ",".join(missing))
            LOG.warning("solver skipped: page surface missing route=%s engine=%s missing=%s",
                        route, engine, ",".join(missing))
            return summary
        selector = captcha_selector()
        ledger = build_ledger()
        aid = _make_aid(engine, purpose)
        provider = model_provider or OpenAICompatProvider(settings.provider, ledger=ledger)
        outcome = solve_challenge(
            page,
            probe=lambda status: probe_page(page, engine, captcha_selector=selector,
                                            http_status=status, count_results=count_results),
            captcha_selector=selector,
            settings=settings,
            provider=provider,
            ledger=ledger,
            aid=aid,
            health_probe=health_probe,
            deadline=deadline,
        )
        normalization = apply_normalization({"engine": engine,
                                             "block_type": outcome.category,
                                             "provider": "browser",
                                             "http_status": None})
        summary.update(attempted=True,
                       cleared=bool(outcome.cleared),
                       category=outcome.category,
                       normalized_block=normalization["normalized_block"],
                       block_path=normalization["block_path"],
                       solver=outcome.solver,
                       gate=outcome.gate)
        LOG.info("solver attempt route=%s engine=%s aid=%s cleared=%s category=%s gate=%s",
                 route, engine, aid, summary["cleared"], summary["category"], summary["gate"])
    except Exception as exc:  # noqa: BLE001 — 솔버 실패가 검색 응답을 깨뜨리지 않는다
        summary.update(attempted=True, error="%s: %s" % (type(exc).__name__, exc))
        LOG.warning("solver failed route=%s engine=%s: %s", route, engine, exc, exc_info=True)
    return summary
