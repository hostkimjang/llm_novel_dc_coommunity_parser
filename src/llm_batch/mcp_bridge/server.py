from __future__ import annotations

import asyncio
import os
import re
import time
import hashlib
import json
import marshal
import subprocess
from collections.abc import Callable
from contextlib import asynccontextmanager
from html.parser import HTMLParser
from itertools import zip_longest
from math import isfinite
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import random
import base64
import threading
import uuid

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
import sys

from .openserp import ENGINE_LABEL as _OPENSERP_GOOGLE_ENGINE
from .openserp import OpenSerpError, search_google as search_openserp_google
from ..search.client import fetch_trace_id
from ..search.character_age import CHARACTER_AGE_QUERY, character_age_protagonist_pattern

# ── UA 로테이션: 업스트림 차단 회피를 위해 실제 브라우저 UA를 순환 사용 ──
_BROWSER_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:134.0) Gecko/20100101 Firefox/134.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.2 Safari/605.1.15",
]


def _random_browser_ua() -> str:
    return random.choice(_BROWSER_USER_AGENTS)


# ── 비한국어 노이즈 도메인 블랙리스트 ──
_NOISE_DOMAIN_BLACKLIST = {
    # 중국 포털/커뮤니티
    "zhihu.com", "www.zhihu.com", "zhuanlan.zhihu.com",
    "baidu.com", "www.baidu.com", "tieba.baidu.com", "baike.baidu.com", "zhidao.baidu.com",
    "bilibili.com", "www.bilibili.com",
    "douban.com", "www.douban.com",
    "weibo.com", "www.weibo.com",
    "sohu.com", "www.sohu.com",
    "sina.com.cn", "www.sina.com.cn",
    "163.com", "www.163.com",
    "qq.com", "www.qq.com",
    "csdn.net", "blog.csdn.net",
    "jianshu.com", "www.jianshu.com",
    "sogou.com", "www.sogou.com",
    "360.cn", "www.360.cn",
    "ifeng.com", "www.ifeng.com",
    "toutiao.com", "www.toutiao.com",
    "xiaohongshu.com", "www.xiaohongshu.com",
    "taobao.com", "www.taobao.com",
    "jd.com", "www.jd.com",
    "alipay.com", "www.alipay.com",
    "cnblogs.com", "www.cnblogs.com",
    "51cto.com", "www.51cto.com",
    "ithome.com", "www.ithome.com",
    # 인도 도메인
    "epfindia.gov.in",
}

# 블랙리스트 TLD 패턴 (중국 .cn, 인도 .in 정부 사이트 등)
_NOISE_TLD_PATTERNS = {".gov.in", ".gov.cn", ".edu.cn", ".ac.cn"}


def _is_blacklisted_host(hostname: str) -> bool:
    """도메인 블랙리스트 및 TLD 패턴 검사"""
    if hostname in _NOISE_DOMAIN_BLACKLIST:
        return True
    # 서브도메인도 검사 (예: xxx.zhihu.com)
    for bd in _NOISE_DOMAIN_BLACKLIST:
        if hostname.endswith("." + bd):
            return True
    # TLD 패턴 검사
    for tld in _NOISE_TLD_PATTERNS:
        if hostname.endswith(tld):
            return True
    return False


class SearchRequest(BaseModel):
    query: str
    num_results: int = 10  # 기본값: 10개 결과
    purpose: str = ""
    cse_only: bool = False
    run_id: Optional[str] = None
    post_id: Optional[str] = None
    source_receipt: Optional[Dict[str, Any]] = None


class FetchRequest(BaseModel):
    url: str
    request_id: Optional[str] = None
    run_id: Optional[str] = None
    post_id: Optional[str] = None
    max_length: int = 0  # 0 = 무제한 (제한 없음)


def _env_bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name, "1" if default else "0").strip().lower()
    return val in {"1", "true", "yes", "on"}


def _load_solver_gate():
    # 기존 shard는 llm_batch만 마운트한다. 꺼진 상태에서는 별도 키트가 없어도 기동해야 한다.
    flag = os.getenv("SOLVERKIT_SOLVER_ENABLED", "").strip() or os.getenv("BROWSER_SOLVER_ENABLED", "")
    if flag.strip().lower() not in {"1", "true", "yes", "on"}:
        return None
    from .solver_gate import SolverGate

    return SolverGate.from_env()


_SOLVER_GATE = _load_solver_gate()
# 기본 구성에서는 browser-search가 페이지를 소유한다. 브리지에는 페이지를 전달하지 않는다.
SOLVER_PAGE_FACTORY: Callable[[], Any] | None = None


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    try:
        yield
    finally:
        if _SOLVER_GATE and _SOLVER_GATE.enabled:
            _SOLVER_GATE.final_flush()


app = FastAPI(title="SearchXNG MCP Bridge", lifespan=_lifespan)
SEARCHXNG_URL = os.getenv("SEARCHXNG_URL", "http://searchxng:8080")
CRAWL4AI_URL = os.getenv("CRAWL4AI_URL", "http://crawl4ai:11235")
DEFAULT_NUM_RESULTS = int(os.getenv("MCP_DEFAULT_NUM_RESULTS", "10"))
HEADLESS_SEARCH_ENABLED = _env_bool("HEADLESS_SEARCH_ENABLED", True)
MCP_BRIDGE_TOTAL_SEARCH_BUDGET_SEC = 17.5
MIN_BROWSER_BUDGET_SEC = 1.5
HEADLESS_SEARCH_URL = os.getenv("HEADLESS_SEARCH_URL", "http://browser-search:8765/search").strip()
HEADLESS_COOLDOWN_SEC = 900
_HEADLESS_BACKOFF_UNTIL = 0.0
_RETRYABLE_SEARCH_STATUS = {403, 429, 500, 502, 503, 504}
_BLOCKED_ENGINES = {
    "yahoo",
    "yahoo_news",
    "wikidata",
    "wikipedia",
}
_DIRECTORY_ONLY_HOSTS = {
    "searx.space",
    "www.searx.space",
}
_ENDPOINT_BACKOFF_UNTIL: Dict[str, float] = {}
_DISCOVERY_CACHE: Dict[str, Any] = {"at": 0.0, "urls": []}

# 공개 인스턴스 발견 실패 시 사용할 하드코딩 폴백 인스턴스 목록
# - searx.space 접근 불가 시에도 최소한의 외부 인스턴스 사용 가능
# - 주기적으로 업데이트 필요 (searx.space에서 상위 안정 인스턴스 선별)
_HARDCODED_FALLBACK_INSTANCES: List[str] = [
    "https://search.im-in.space",
    "https://searxng.site",
    "https://search.mdosch.de",
    "https://searxng.website",
    "https://www.gruble.de",
]

# URL 페칭 허용 도메인 (웹소설 관련 공식/커뮤니티 + 주요 검색 결과 소스)
_ALLOWED_FETCH_DOMAINS = {
    # 위키/나무위키
    "namu.wiki", "ko.wikipedia.org",
    # 웹소설 공식 플랫폼
    "novelpia.com", "www.novelpia.com",
    "book.novelpia.com",
    "munpia.com", "mm.munpia.com", "m.munpia.com", "novel.munpia.com", "square.munpia.com",
    "series.naver.com", "m.series.naver.com",
    "ridibooks.com", "www.ridibooks.com",
    "kakaopage.com", "page.kakao.com",
    "joara.com", "www.joara.com",
    # 커뮤니티
    "arca.live",
    "gall.dcinside.com", "m.dcinside.com",
    "m.fmkorea.com", "www.fmkorea.com",
    "m.ruliweb.com", "www.ruliweb.com",
    "teamblind.com", "www.teamblind.com",
    # 블로그/리뷰
    "blog.naver.com", "m.blog.naver.com",
    "tistory.com",  # *.tistory.com 매칭용은 endswith 로직에서 처리
    "brunch.co.kr",
}

_OFFICIAL_PLATFORM_DOMAINS = {
    "novelpia.com", "www.novelpia.com",
    "book.novelpia.com",
    "munpia.com", "mm.munpia.com", "m.munpia.com", "novel.munpia.com", "square.munpia.com",
    "series.naver.com", "m.series.naver.com",
    "ridibooks.com", "www.ridibooks.com",
    "kakaopage.com", "page.kakao.com",
    "joara.com", "www.joara.com",
}

_COMMUNITY_DOMAINS = {
    "arca.live",
    "gall.dcinside.com", "m.dcinside.com",
    "m.fmkorea.com", "www.fmkorea.com",
    "m.ruliweb.com", "www.ruliweb.com",
    "teamblind.com", "www.teamblind.com",
}

_REFERENCE_DOMAINS = {
    "namu.wiki", "ko.wikipedia.org", "thewiki.kr",
    "blog.naver.com", "m.blog.naver.com", "brunch.co.kr",
}

_DIRECT_OFFICIAL_DETAIL_URL_RE = re.compile(
    r"(?i)"
    r"(?:novelpia\.com/novel/\d+|book\.novelpia\.com/novel/\d+|"
    r"(?:m\.)?novel\.munpia\.com/\d+|m\.munpia\.com/novel/detail/\d+|"
    r"(?:m|mm)\.munpia\.com/\?menu=novel&id=\d+|"
    r"page\.kakao\.com/content/\d+|"
    r"series\.naver\.com/novel/detail\.series\?productNo=\d+|"
    r"ridibooks\.com/books/\d+)"
)

_DIRECT_NON_DETAIL_URL_RE = re.compile(
    r"(?i)/(?:viewer|episode|search|ranking|rank|author|fanart|community|review|board|forum|arena|freeboard)(?:/|$)|"
    r"detailSearch|keyword=|tab_type=comment"
)

_QUERY_GENERIC_HANGUL_TOKENS = {
    "검색", "정식", "제목", "작품", "작품명", "작가", "추천", "리뷰", "후기",
    "웹소설", "소설", "문피아", "노벨피아", "시리즈", "카카오", "카카오페이지",
    "네이버", "플랫폼", "웹", "등장인물", "캐릭터", "정식제목", "의미", "뜻",
    "무슨", "어디", "나오는", "나오냐", "나오는지", "어디서", "정보",
}

def _get_searchxng_urls(*, deadline: Optional[float] = None) -> List[str]:
    """쉼표로 구분한 SEARCHXNG_URLS를 우선하고 값이 없으면 SEARCHXNG_URL을 쓴다.
    SEARCHXNG_URLS(콤마구분)가 있으면 우선 사용, 없으면 SEARCHXNG_URL 단일값 사용.
    예: SEARCHXNG_URLS=http://searchxng:8080,https://searx.space
    """
    raw_list = os.getenv("SEARCHXNG_URLS", "").strip()
    urls: List[str] = []
    if raw_list:
        for u in raw_list.split(","):
            u2 = (u or "").strip().rstrip("/")
            if not u2:
                continue
            try:
                host = (urlparse(u2).hostname or "").lower()
            except Exception:
                host = ""
            # searx.space 자체는 인스턴스 디렉터리 포털이며 검색 API(/search)를 제공하지 않는다.
            # 잘못 추가되어도 자동 제외해 404 재시도를 방지한다.
            if host in _DIRECTORY_ONLY_HOSTS:
                continue
            if u2 not in urls:
                urls.append(u2)
    primary = (os.getenv("SEARCHXNG_URL", SEARCHXNG_URL) or "").strip().rstrip("/")
    if primary and primary not in urls:
        urls.insert(0, primary)

    # 공개 인스턴스 자동 발견 (옵션): searx.space instances.json 메타 기반 선별
    if _env_bool("MCP_DISCOVER_PUBLIC_INSTANCES", False):
        for u in _discover_public_instances(deadline=deadline):
            if u not in urls:
                urls.append(u)

    if not urls:
        urls = [SEARCHXNG_URL.rstrip("/")]
    return urls


def _discover_public_instances(*, deadline: Optional[float] = None) -> List[str]:
    """searx.space 인스턴스 메타를 기반으로 공개 인스턴스 후보를 선별한다.

    주의:
    - 포털(searx.space) 자체는 제외한다.
    - 이 함수는 메타데이터로 거르기만 한다(능동 프로빙 없음).
    - 실제 요청 실패는 런타임 백오프로 자동 격리된다.
    """
    now = time.time()
    ttl_sec = max(60, min(int(os.getenv("MCP_DISCOVERY_CACHE_SEC", "1800")), 86400))
    if (now - float(_DISCOVERY_CACHE.get("at", 0.0))) < ttl_sec:
        cached = _DISCOVERY_CACHE.get("urls") or []
        return [u for u in cached if isinstance(u, str)]

    source_url = os.getenv("MCP_DISCOVERY_SOURCE_URL", "https://searx.space/data/instances.json").strip()
    max_urls = max(1, min(int(os.getenv("MCP_DISCOVERY_MAX_URLS", "3")), 10))
    min_search_success = float(os.getenv("MCP_DISCOVERY_MIN_SEARCH_SUCCESS", "80.0"))

    discovered: List[str] = []
    try:
        timeout = 8.0 if deadline is None else min(8.0, deadline - time.monotonic())
        if timeout <= 0:
            return []
        resp = httpx.get(source_url, timeout=timeout)
        resp.raise_for_status()
        payload = resp.json()
        instances = payload.get("instances") or {}
        scored: List[tuple[float, str]] = []

        for raw_url, meta in instances.items():
            if not isinstance(raw_url, str) or not isinstance(meta, dict):
                continue
            url = raw_url.strip().rstrip("/")
            if not url.startswith(("http://", "https://")):
                continue
            try:
                host = (urlparse(url).hostname or "").lower()
            except Exception:
                host = ""
            if host in _DIRECTORY_ONLY_HOSTS:
                continue
            if meta.get("network_type") != "normal":
                continue
            if not bool(meta.get("main", False)):
                continue
            http_status = int((meta.get("http") or {}).get("status_code") or 0)
            if http_status != 200:
                continue
            search_ok = float((((meta.get("timing") or {}).get("search") or {}).get("success_percentage")) or 0.0)
            if search_ok < min_search_success:
                continue
            latency = float(((((meta.get("timing") or {}).get("initial") or {}).get("all") or {}).get("value")) or 999.0)
            scored.append((latency, url))

        scored.sort(key=lambda x: x[0])
        for _, u in scored[:max_urls]:
            discovered.append(u)

    except Exception as e:
        try:
            print(f"[mcp-bridge] public instance discovery failed: {e!r}", file=sys.stderr, flush=True)
        except Exception:
            pass
        discovered = []

    # 발견 실패 시 하드코딩 폴백 인스턴스 사용
    if not discovered:
        fallback_count = max(1, min(max_urls, len(_HARDCODED_FALLBACK_INSTANCES)))
        discovered = list(_HARDCODED_FALLBACK_INSTANCES[:fallback_count])
        try:
            print(
                f"[mcp-bridge] using {len(discovered)} hardcoded fallback instances",
                file=sys.stderr, flush=True,
            )
        except Exception:
            pass

    _DISCOVERY_CACHE["at"] = now
    _DISCOVERY_CACHE["urls"] = discovered
    return discovered


def _mark_endpoint_backoff(endpoint: str, status_code: Optional[int] = None, exc: Optional[Exception] = None) -> None:
    if not endpoint:
        return
    ttl = 60
    if status_code == 404:
        ttl = 6 * 60 * 60
    elif status_code in {403, 429}:
        ttl = 15 * 60
    elif status_code in _RETRYABLE_SEARCH_STATUS:
        ttl = 3 * 60
    elif isinstance(exc, (httpx.ConnectError, httpx.TimeoutException)):
        ttl = 90
    _ENDPOINT_BACKOFF_UNTIL[endpoint] = time.time() + ttl


def _active_searchxng_urls(*, deadline: Optional[float] = None) -> List[str]:
    base = _get_searchxng_urls(deadline=deadline)
    now = time.time()
    active = [u for u in base if _ENDPOINT_BACKOFF_UNTIL.get(u, 0.0) <= now]
    return active or base


def _sanitize_engines(raw: str, default_csv: str) -> str:
    """쉼표로 구분한 엔진 목록에서 차단된 엔진을 빼고 표기를 통일한다."""
    parts = [p.strip() for p in (raw or "").split(",") if p.strip()]
    parts = [p for p in parts if p not in _BLOCKED_ENGINES]
    if not parts:
        parts = [p.strip() for p in default_csv.split(",") if p.strip()]
        parts = [p for p in parts if p not in _BLOCKED_ENGINES]
    return ",".join(parts)


def _optional_engine_names() -> set:
    """예산 관리 대상 엔진을 반환한다. CSE 우선 전용 설정도 CSE를 포함한다."""
    engines = {p.strip() for p in os.getenv("MCP_SEARCH_OPTIONAL_ENGINES", "").split(",") if p.strip()}
    if _env_bool("MCP_SEARCH_CSE_PRIORITY_ONLY"):
        engines.add("google cse")
    return engines


# 보조 엔진 예산. bridge는 shard마다 하나의 프로세스로 돌므로 이 상태가 shard별 예산이 된다.
# google cse는 같은 IPv6 /64로 요청이 쌓이면 429로 막히고, 막힘이 수십 분 이어진다(2026-11-18 시험).
_OPTIONAL_ENGINE_LOCK = threading.Lock()
_OPTIONAL_ENGINE_STATE: Dict[str, Dict[str, float]] = {}
_OPTIONAL_BOOTSTRAP_STARTED_AT = time.time()
_OPENSERP_GOOGLE_LOCK = threading.Lock()
_SEARXNG_GOOGLE_ENGINES = {"google", "google cse"}
_CSE_PRIORITY_PURPOSES = frozenset({
    "abbreviation_verification",
    "candidate_alias_relation_source_probe",
    "character_age_probe",
    "official_title_verify",
    "source_bound_exact_official_detail",
    "title_anchor_exact_probe",
    "title_anchor_official_probe",
})
_CSE_NOVELPIA_SINGLE_TERM_PROBE = re.compile(
    r'(?:site:novelpia\.com/novel/?\s+"[^"\s]+"|"[^"\s]+"\s+site:novelpia\.com/novel/?)',
    re.IGNORECASE,
)


def _optional_now() -> float:
    return time.monotonic()


def _optional_env_float(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except Exception:
        value = default
    return max(low, min(high, value)) if isfinite(value) else default


def _optional_engine_budget_config() -> Dict[str, float]:
    """보조 엔진 예산 설정. MCP_SEARCH_OPTIONAL_BUCKET이 0이면 예산 제한을 끄고 쿨다운만 쓴다."""
    return {
        "capacity": _optional_env_float("MCP_SEARCH_OPTIONAL_BUCKET", 8, 0, 1000),
        "refill_sec": _optional_env_float("MCP_SEARCH_OPTIONAL_REFILL_SEC", 240, 1, 86400),
        "cse_priority_reserve": _optional_env_float("MCP_SEARCH_CSE_PRIORITY_RESERVE", 0, 0, 1000),
        "cse_min_interval_sec": _optional_env_float("MCP_SEARCH_CSE_MIN_INTERVAL_SEC", 0, 0, 86400),
        "cooldown_sec": _optional_env_float("MCP_SEARCH_OPTIONAL_COOLDOWN_SEC", 900, 0, 86400),
        "cooldown_max_sec": _optional_env_float("MCP_SEARCH_OPTIONAL_COOLDOWN_MAX_SEC", 7200, 0, 86400),
    }


def _optional_state_for(engine: str, capacity: float, now: float) -> Dict[str, float]:
    state = _OPTIONAL_ENGINE_STATE.get(engine)
    if state is not None:
        return state
    state = {"tokens": capacity, "updated": now, "cooldown_until": 0.0, "failures": 0, "in_flight": False}
    try:
        # 처음 조회할 때 이미 만료됐더라도 서버 시작 시점에 유효했던 대기 시간만 복원한다.
        bootstrapped = json.loads(os.getenv("MCP_SEARCH_OPTIONAL_BOOTSTRAP_STATE", "{}"))[engine]
        expires_at = float(bootstrapped["cooldown_until_unix"])
        if 0 < expires_at - _OPTIONAL_BOOTSTRAP_STARTED_AT < float("inf"):
            state["failures"] = min(32, max(1, int(bootstrapped["failures"])))
            remaining = expires_at - time.time()
            if remaining > 0:
                state["cooldown_until"] = now + remaining
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    _OPTIONAL_ENGINE_STATE[engine] = state
    return state


def _reserve_optional_engines(
    engines: set, *, cse_priority: bool = False, health_check: bool = False,
) -> tuple:
    """이번 검색에 쓸 보조 엔진과 건너뛸 보조 엔진(사유 포함)을 정한다.

    쿨다운 중이거나 토큰이 없으면 그 엔진을 이번 검색에서 뺀다. 빠진 검색은 나머지 엔진으로 진행한다.
    """
    if not engines:
        return set(), []
    cfg = _optional_engine_budget_config()
    priority_reserve = min(cfg["capacity"], cfg["cse_priority_reserve"])
    cse_priority_only = _env_bool("MCP_SEARCH_CSE_PRIORITY_ONLY")
    cse_min_interval = cfg["cse_min_interval_sec"]
    now = _optional_now()
    allowed: set = set()
    skipped: List[Dict[str, Any]] = []
    with _OPTIONAL_ENGINE_LOCK:
        for engine in sorted(engines):
            state = _optional_state_for(engine, cfg["capacity"], now)
            if cfg["capacity"] > 0:
                state["tokens"] = min(cfg["capacity"], state["tokens"] + (now - state["updated"]) / cfg["refill_sec"])
            state["updated"] = now
            if state["cooldown_until"] > now:
                skipped.append({"engine": engine, "reason": "cooldown", "retry_after_sec": round(state["cooldown_until"] - now, 1)})
                continue
            if state.get("in_flight"):
                skipped.append({"engine": engine, "reason": "in_flight"})
                continue
            if engine == "google cse":
                if health_check and (cse_min_interval or cse_priority_only):
                    skipped.append({"engine": engine, "reason": "health_check"})
                    continue
                if cse_priority_only and not cse_priority:
                    skipped.append({"engine": engine, "reason": "priority_only"})
                    continue
                last_completed = state.get("last_completed")
                if cse_min_interval and last_completed is not None:
                    remaining = cse_min_interval - (now - last_completed)
                    if remaining > 0:
                        skipped.append({"engine": engine, "reason": "min_interval", "retry_after_sec": round(remaining, 1)})
                        continue
            if cfg["capacity"] > 0 and state["tokens"] < 1:
                skipped.append({"engine": engine, "reason": "budget", "retry_after_sec": round((1 - state["tokens"]) * cfg["refill_sec"], 1)})
                continue
            if engine == "google cse" and not cse_priority and priority_reserve and state["tokens"] - 1 < priority_reserve:
                skipped.append({"engine": engine, "reason": "priority_reserve"})
                continue
            if cfg["capacity"] > 0:
                # 대기가 끝나면 요청이 몰리지 않도록 한 건만 먼저 허용한다.
                state["tokens"] = 0.0 if state["failures"] else state["tokens"] - 1
            state["in_flight"] = True
            allowed.add(engine)
    return allowed, skipped


def _release_optional_engines(used: set) -> None:
    if used:
        with _OPTIONAL_ENGINE_LOCK:
            for engine in used:
                state = _OPTIONAL_ENGINE_STATE[engine]
                state["in_flight"] = False
                if engine == "google cse":
                    state["last_completed"] = _optional_now()


def _record_optional_engine_outcome(
    used: set, failed_entries: Any, *, retry_after_sec: Optional[float] = None,
) -> None:
    """보조 엔진 결과를 기록한다. 실패하면 쿨다운을 시작하고 연속 실패마다 두 배로 늘린다. 성공하면 초기화한다."""
    if not used:
        return
    cfg = _optional_engine_budget_config()
    now = _optional_now()
    failed = set()
    for entry in failed_entries or []:
        name = entry[0] if isinstance(entry, (list, tuple)) and entry else entry
        failed.add(str(name).strip())
    with _OPTIONAL_ENGINE_LOCK:
        for engine in used:
            state = _optional_state_for(engine, cfg["capacity"], now)
            if engine not in failed:
                state["failures"] = 0
                continue
            if state["cooldown_until"] > now:
                if retry_after_sec is not None:
                    state["cooldown_until"] = max(state["cooldown_until"], now + retry_after_sec)
                # 동시에 나간 요청들이 함께 실패한 경우다. 같은 막힘으로 보고 다시 늘리지 않는다.
                continue
            state["failures"] = min(32, int(state["failures"]) + 1)
            wait = min(cfg["cooldown_max_sec"], cfg["cooldown_sec"] * (2 ** (int(state["failures"]) - 1)))
            if retry_after_sec is not None:
                wait = max(wait, retry_after_sec)
            state["cooldown_until"] = now + wait
            try:
                print(
                    f"[mcp-bridge] optional engine cooldown: engine={engine} wait={int(wait)}s failures={int(state['failures'])}",
                    file=sys.stderr,
                    flush=True,
                )
            except Exception:
                pass


def _log_optional_engine_usage(
    used: set, skipped: List[Dict[str, Any]], failed_entries: Any, attempt: int, *, page: int = 1,
) -> None:
    """검색마다 보조 엔진을 썼는지, 실패했는지, 왜 뺐는지를 JSON 한 줄로 남긴다.

    예산(budget)으로 뺀 검색은 쿨다운과 달리 따로 로그가 없어서, 런이 끝난 뒤 사용·건너뜀 비율을 세려면 이 줄이 필요하다.
    """
    if not used and not skipped:
        return
    failed: List[List[str]] = []
    for entry in failed_entries or []:
        if isinstance(entry, (list, tuple)) and entry:
            name = str(entry[0]).strip()
            detail = str(entry[1])[:80] if len(entry) > 1 else ""
        else:
            name, detail = str(entry).strip(), ""
        if name in used:
            failed.append([name, detail])
    record = {
        "used": sorted(used),
        "failed": failed,
        "skipped": [{"engine": item.get("engine"), "reason": item.get("reason")} for item in skipped],
        "attempt": int(attempt),
        "page": page,
    }
    try:
        print(f"[mcp-bridge] optional engines: {json.dumps(record, ensure_ascii=False)}", file=sys.stderr, flush=True)
    except Exception:
        pass


def _drop_engines(csv: str, drop: set) -> str:
    return ",".join(name for part in csv.split(",") if (name := part.strip()) and name not in drop)


def _split_optional_unresponsive(data: Any, optional_engines: set) -> Any:
    """보조 엔진의 정지·오류를 unresponsive_engines에서 분리한다.

    파이프라인은 unresponsive_engines가 하나라도 있으면 그 검색을 실패로 닫고 결과를 버릴 수 있다.
    MCP_SEARCH_OPTIONAL_ENGINES에 든 엔진(예: 요청이 몰리면 429로 180초 정지되는 google cse)은
    결과가 있을 때만 보태는 보조 엔진이므로, 그 엔진만 멈춘 검색은 나머지 엔진 기준으로 판단한다.
    분리한 항목은 optional_unresponsive_engines에 남긴다.
    """
    if not optional_engines or not isinstance(data, dict) or not isinstance(data.get("unresponsive_engines"), list):
        return data
    core: List[Any] = []
    optional: List[Any] = []
    for entry in data.get("unresponsive_engines") or []:
        name = entry[0] if isinstance(entry, (list, tuple)) and entry else entry
        (optional if str(name).strip() in optional_engines else core).append(entry)
    if not optional:
        return data
    out = dict(data)
    out["unresponsive_engines"] = core
    out["optional_unresponsive_engines"] = list(out.get("optional_unresponsive_engines") or []) + optional
    return out


_SEARCH_DIAGNOSTIC_LOCK = threading.Lock()
_DIAGNOSTIC_DISPATCH_KEYS = (
    "provider", "endpoint", "attempt", "page", "status", "http_status", "error", "error_detail",
    "sent_engines", "unresponsive_engines", "optional_unresponsive_engines", "optional_skipped", "solver_dropped",
    "character_age_refinement_query", "engine_errors",
    "raw_result_count", "content_type", "response_head", "elapsed_ms",
)


def _response_head(response: Any, limit: int = 300) -> str:
    """오류 응답 본문의 앞부분을 공백을 줄여 돌려준다. 실패 원인 기록용이다."""
    try:
        return " ".join(str(response.text or "").split())[:limit]
    except Exception:
        return ""


def _search_diagnostic_reasons(payload: Dict[str, Any]) -> List[str]:
    reasons: List[str] = []
    if payload.get("partial_timeout_reason"):
        reasons.append(payload["partial_timeout_reason"])
    if payload.get("degraded"):
        reasons.append("degraded")
    if not payload.get("results"):
        reasons.append("empty")
    if any(
        isinstance(dispatch, dict) and dispatch.get("status") in {"http_error", "request_error"}
        for dispatch in payload.get("search_dispatches") or []
    ):
        reasons.append("dispatch_error")
    if payload.get("headless_used") and (payload.get("headless_error") or payload.get("headless_blocked")):
        reasons.append("headless_failure")
    if payload.get("direct_search_errors"):
        reasons.append("direct_failure")
    return reasons


def _log_search_diagnostic(payload: Dict[str, Any], request: "SearchRequest", started: float) -> None:
    """비었거나 저하되거나 실패한 검색의 원인을 JSON 한 줄로 남긴다.

    stderr에는 항상 남기고, MCP_SEARCH_DIAGNOSTIC_LOG에 파일 경로가 있으면 같은 줄을 덧붙인다.
    search_request_id로 검색 응답과 이 기록을 잇는다.
    """
    reasons = _search_diagnostic_reasons(payload)
    if not reasons:
        return
    record: Dict[str, Any] = {
        "search_request_id": payload.get("search_request_id"),
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "reasons": reasons,
        "query": request.query,
        "purpose": request.purpose,
        "results": len(payload.get("results") or []),
        "raw_total": payload.get("raw_total"),
        "degraded": payload.get("degraded"),
        "possible_throttle": payload.get("possible_throttle"),
        "unresponsive_engines": payload.get("unresponsive_engines") or [],
        "optional_unresponsive_engines": payload.get("optional_unresponsive_engines") or [],
        "engine_errors": list(payload.get("engine_errors") or [])[:5],
        "retry_errors": payload.get("retry_errors") or [],
        "partial_timeout_reason": payload.get("partial_timeout_reason"),
        "remaining_budget_ms": payload.get("remaining_budget_ms"),
        "browser_budget_exhausted": payload.get("browser_budget_exhausted"),
        "lang_filter_reasons": payload.get("lang_filter_reasons") or {},
        "filtered_preview": [
            {key: item.get(key) for key in ("title", "url", "filter_reason")}
            for item in (payload.get("filtered_preview") or [])[:3]
            if isinstance(item, dict)
        ],
        "dispatches": [
            {key: dispatch.get(key) for key in _DIAGNOSTIC_DISPATCH_KEYS if dispatch.get(key) not in (None, "", [])}
            for dispatch in payload.get("search_dispatches") or []
            if isinstance(dispatch, dict)
        ],
        "elapsed_ms": round((time.monotonic() - started) * 1000),
    }
    if payload.get("headless_used"):
        record["headless"] = {
            "reason": payload.get("headless_reason"),
            "count": payload.get("headless_count"),
            "raw_total": payload.get("headless_raw_total"),
            "blocked": payload.get("headless_blocked"),
            "error": str(payload.get("headless_error") or "")[:300],
            "errors": payload.get("headless_errors") or [],
            "timeout_count": payload.get("headless_timeout_count"),
            "diagnostics": payload.get("headless_diagnostics") or [],
        }
    if payload.get("direct_search_used"):
        record["direct"] = {
            "reason": payload.get("direct_search_reason"),
            "count": payload.get("direct_search_count"),
            "errors": list(payload.get("direct_search_errors") or [])[:5],
        }
    try:
        line = json.dumps(record, ensure_ascii=False, default=str)
    except Exception:
        return
    try:
        print(f"[mcp-bridge] search_diagnostic {line}", file=sys.stderr, flush=True)
    except Exception:
        pass
    path = os.getenv("MCP_SEARCH_DIAGNOSTIC_LOG", "").strip()
    if not path:
        return
    try:
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        with _SEARCH_DIAGNOSTIC_LOCK, open(path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except Exception as exc:
        try:
            print(f"[mcp-bridge] search_diagnostic write failed: {exc!r}", file=sys.stderr, flush=True)
        except Exception:
            pass


def _dispatch_searxng_page(
    endpoint: str, params: Dict[str, str], headers: Dict[str, str], timeout_sec: float,
    optional_engines: set, attempt: int, dispatches: List[Dict[str, Any]], *,
    refinement: bool = False, cse_priority: bool = False, health_check: bool = False,
    dropped_endpoints: list[dict[str, Any]] | None = None,
) -> Optional[Dict[str, Any]]:
    params = dict(params)
    engines = params.get("engines")
    requested = engines.split(",") if engines else []
    gate = _SOLVER_GATE
    solver_dropped = []
    if gate and gate.enabled and requested:
        # 보조 엔진은 자체 예산과 쿨다운을 유지한다. 핵심 엔진을 모두 빼게 되면 원래 목록을 쓴다.
        core = ",".join(name for name in requested if name not in optional_engines)
        _, solver_dropped = gate.gated_engines(core)
        if solver_dropped:
            engines = _drop_engines(engines, {entry["engine"] for entry in solver_dropped})
    page = int(params["pageno"])
    cse_priority = cse_priority and attempt == 1 and page == 1
    used, skipped = _reserve_optional_engines(
        set(requested) & optional_engines, cse_priority=cse_priority, health_check=health_check,
    )
    if engines is not None:
        params["engines"] = _drop_engines(engines, {entry["engine"] for entry in skipped})
    sent = [name for name in params.get("engines", "").split(",") if name] if engines is not None else None
    record = {
        "provider": "searxng", "endpoint": endpoint, "attempt": attempt, "page": page,
        "requested_engines": requested, "sent_engines": sent, "optional_used": sorted(used),
        "optional_skipped": skipped,
    }
    if solver_dropped or dropped_endpoints:
        record["solver_dropped"] = [*solver_dropped, *(dropped_endpoints or [])]
    if "google cse" in requested:
        record["cse_priority"] = cse_priority
    if refinement:
        record["character_age_refinement_query"] = params["q"]
    dispatches.append(record)
    optional_failed = []
    started = time.monotonic()
    try:
        if sent == []:
            record["status"] = "skipped"
            return None
        response = httpx.get(f"{endpoint.rstrip('/')}/search", params=params, headers=headers, timeout=timeout_sec)
        response.raise_for_status()
        try:
            data = response.json() if response.content else None
        except ValueError:
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            record.update(content_type=response.headers.get("content-type", ""), response_head=_response_head(response))
            raise httpx.RemoteProtocolError("SearXNG response did not contain a results list")
        data = _split_optional_unresponsive(data, optional_engines)
        optional_failed = data.get("optional_unresponsive_engines") or []
        _record_optional_engine_outcome(used, optional_failed)
        counts: Dict[str, int] = {}
        for item in data["results"]:
            if isinstance(item, dict):
                engines = item.get("engines")
                names = engines if isinstance(engines, list) and engines else [item.get("engine")]
                for name in {name for name in names if isinstance(name, str) and name}:
                    counts[name] = counts.get(name, 0) + 1
        record.update(
            status="response", http_status=response.status_code,
            engine_errors=data.get("errors") or [],
            unresponsive_engines=data.get("unresponsive_engines") or [],
            optional_unresponsive_engines=optional_failed, raw_result_count=len(data["results"]),
            engine_result_counts=counts,
        )
        if gate and gate.enabled:
            from .solver_gate import observe_searxng_response

            observe_searxng_response(gate, data, record)
            if data["results"]:
                gate.observe_success(endpoint)
        return data
    except httpx.HTTPStatusError as exc:
        if gate and gate.enabled:
            gate.observe_http_status(endpoint, exc.response.status_code)
        record.update(
            status="http_error", http_status=exc.response.status_code, response_head=_response_head(exc.response),
        )
        raise
    except httpx.HTTPError as exc:
        record.update(status="request_error", error=type(exc).__name__, error_detail=str(exc)[:200])
        raise
    finally:
        _release_optional_engines(used)
        record["elapsed_ms"] = round((time.monotonic() - started) * 1000)
        _log_optional_engine_usage(used, skipped, optional_failed, attempt, page=page)


def _dispatch_openserp_google(
    base_url: str, query: str, limit: int, timeout_sec: float, dispatches: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    engine = _OPENSERP_GOOGLE_ENGINE
    record = {"provider": "openserp", "attempt": 1, "page": 1, "requested_engines": [engine], "sent_engines": []}
    dispatches.append(record)
    if timeout_sec < 0.1:
        record.update(status="skipped", optional_skipped=[{"engine": engine, "reason": "deadline"}])
        return []
    if not _OPENSERP_GOOGLE_LOCK.acquire(blocking=False):
        record.update(status="skipped", optional_skipped=[{"engine": engine, "reason": "busy"}])
        return []
    started = time.monotonic()
    used = set()
    try:
        used, skipped = _reserve_optional_engines({engine})
        if not used:
            record.update(status="skipped", optional_skipped=skipped)
            return []
        record.update(sent_engines=[engine], optional_used=[engine])
        try:
            rows = search_openserp_google(base_url, query, limit, timeout_sec=timeout_sec)
        except OpenSerpError as exc:
            failure = [[engine, exc.code]]
            _record_optional_engine_outcome(used, failure, retry_after_sec=exc.retry_after_sec)
            record.update(status="error", optional_unresponsive_engines=failure)
            return []
        _record_optional_engine_outcome(used, [])
        record.update(status="response", raw_result_count=len(rows), engine_result_counts={engine: len(rows)})
        return rows
    finally:
        _release_optional_engines(used)
        record["elapsed_ms"] = round((time.monotonic() - started) * 1000)
        _OPENSERP_GOOGLE_LOCK.release()


def _contains_hangul(text: str) -> bool:
    return bool(re.search(r"[\uac00-\ud7a3]", text or ""))


def _extract_hangul_tokens(text: str) -> List[str]:
    toks = re.findall(r"[\uac00-\ud7a3]{2,}", text or "")
    # 길이가 너무 짧거나 의미 약한 범용어는 제외
    stop = {"검색", "정식", "제목", "작품", "작가", "추천", "리뷰", "웹소설", "소설"}
    out: List[str] = []
    seen = set()
    for t in toks:
        cand = [t]
        # 합성어를 보수적으로 분해해 부분 일치(예: 즉사무림 -> 즉사, 무림) 허용
        if len(t) >= 4:
            cand.extend([t[:2], t[2:]])
        if len(t) >= 6:
            cand.extend([t[:3], t[3:]])
        for c in cand:
            if c in stop or len(c) < 2:
                continue
            if c not in seen:
                seen.add(c)
                out.append(c)
    return out


def _is_korean_friendly_host(url: str) -> bool:
    try:
        from urllib.parse import urlparse

        host = (urlparse(url or "").hostname or "").lower()
    except Exception:
        host = ""
    if not host:
        return False
    if host.endswith(".kr"):
        return True
    for dom in _ALLOWED_FETCH_DOMAINS:
        _d = str(dom or "").lower()
        if host == _d or host.endswith("." + _d):
            return True
    return False


def _host_matches(hostname: str, allowed: set[str]) -> bool:
    if not hostname:
        return False
    for dom in allowed:
        _d = str(dom or "").lower()
        if hostname == _d or hostname.endswith("." + _d):
            return True
    return False


def _classify_korean_host(url: str) -> str:
    try:
        host = (urlparse(url or "").hostname or "").lower()
    except Exception:
        host = ""
    if _host_matches(host, _OFFICIAL_PLATFORM_DOMAINS):
        return "official"
    if _host_matches(host, _COMMUNITY_DOMAINS):
        return "community"
    if _host_matches(host, _REFERENCE_DOMAINS) or host.endswith(".tistory.com"):
        return "reference"
    if host.endswith(".kr"):
        return "korean"
    return "other"


def _is_direct_official_detail_url(url: str) -> bool:
    return bool(_DIRECT_OFFICIAL_DETAIL_URL_RE.search(str(url or "")))


def _is_direct_non_detail_url(url: str) -> bool:
    text = str(url or "")
    if not text:
        return True
    try:
        host = (urlparse(text).hostname or "").lower()
    except Exception:
        host = ""
    if _host_matches(host, _REFERENCE_DOMAINS) or _host_matches(host, _COMMUNITY_DOMAINS):
        return True
    return bool(_DIRECT_NON_DETAIL_URL_RE.search(text))


def _extract_query_core_tokens(query: str) -> List[str]:
    toks = re.findall(r"[\uac00-\ud7a3]{2,}[\u3131-\u314e]?", query or "")
    out: List[str] = []
    seen = set()
    for tok in toks:
        if tok in _QUERY_GENERIC_HANGUL_TOKENS or len(tok) < 2:
            continue
        if tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


def _query_token_fragments(token: str) -> List[str]:
    norm = re.sub(r"\s+", "", token or "")
    if len(norm) < 4:
        return []
    frags: List[str] = []
    for cand in (norm[:2], norm[-2:], norm[:3], norm[-3:]):
        if len(cand) < 2 or cand in _QUERY_GENERIC_HANGUL_TOKENS:
            continue
        if cand not in frags:
            frags.append(cand)
    return frags


_PURPOSE_RELAXED_TITLE_RESOLUTION = {
    "official_title_verify",
    "platform_title_search",
    "title_search_community",
    "alias_bridge_search",
    "known_abbr_fullname_search",
    "abbreviation_fullname_search",
    "abbreviation_verification",
    "decoder_recall_verification",
    "adaptive_official_url",
    "adaptive_wiki",
}

_PURPOSE_HEADLESS_ALLOWED = {
    "official_title_verify",
    "platform_title_search",
    "adaptive_official_url",
    "abbreviation_verification",
    "title_search_community",
    "alias_bridge_search",
    "known_abbr_fullname_search",
    "abbreviation_fullname_search",
    "decoder_recall_verification",
}

_PURPOSE_HEADLESS_CRITICAL_OFFICIAL = {
    "official_title_verify",
    "platform_title_search",
    "adaptive_official_url",
    "abbreviation_verification",
}

_PURPOSE_HEADLESS_EXCLUDED = {
    "trope_discussion",
    "genre_trope_discussion",
    "recommendation",
    "recommendation_request",
    "term_definition",
    "dictionary",
    "meaning",
    "counter_evidence_character_track",
}

_PURPOSE_STRICT_ANCHOR = {
    "community_chain_search",
    "community_chain_verify",
    "character_verify",
    "character_event_reverse_track",
    "counter_evidence_character_track",
}

_NOVEL_CUE_TOKENS = {
    "웹소설", "소설", "문피아", "노벨피아", "시리즈", "카카오페이지", "조아라",
    "리디", "작가", "연재", "완결", "줄거리", "선호작", "추천수", "#novel",
}


def _purpose_key(raw: str) -> str:
    return str(raw or "").split(":", 1)[0].strip().lower()


def _has_novel_cues(text: str) -> bool:
    norm = (text or "").lower()
    if not norm:
        return False
    return any(tok.lower() in norm for tok in _NOVEL_CUE_TOKENS)


def _source_bound_compound_wiki_character_role(
    query: str, item: Dict[str, Any], purpose: str,
) -> bool:
    """복합 질의에 등장인물 이름이 있으면 작품명이 정확히 일치하는 위키 검색 결과를 남긴다.

    작품 식별과 인물 관계 검증, 공개 여부 판단은 이후에 진행한다.
    """
    if _purpose_key(purpose) != "title_anchor_exact_probe":
        return False
    query_text = str(query or "").strip()
    if not re.fullmatch(r"[가-힣]{6,20}", query_text):
        return False
    url = str(item.get("url") or "").strip()
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if (parsed.hostname or "").lower() not in {"namu.wiki", "thewiki.kr"}:
        return False
    if not parsed.path.startswith("/w/"):
        return False
    page_title = unquote(parsed.path[3:]).replace("_", " ").strip()
    row_title = str(item.get("title") or "").strip()
    normalize = lambda value: re.sub(r"[^0-9A-Za-z가-힣]", "", value.lower())
    if not page_title or "/" in page_title or normalize(page_title) != normalize(row_title):
        return False
    content = str(item.get("content") or "").strip()
    if not content:
        return False
    clauses = [part.strip() for part in re.split(r"(?<=[.!?。！？])|[\r\n]+", content) if part.strip()]
    nonaffirmative = re.compile(
        r"[?？]|다른\s*(?:작품|소설)|별개|비교(?!적)|아니|않|없|오인|혼동|착각|무관|"
        r"(?:일|인|했을)\s*수(?:도)?\s*있|가정|추정|소문|것\s*같|듯(?:하|싶)|"
        r"등장하지|나오지|(?:의부|스승|등장인물|주인공).{0,8}(?:아니|아님)"
    )
    for index, clause in enumerate(clauses):
        if nonaffirmative.search(clause):
            continue
        following = " ".join(clauses[index + 1:index + 3])
        if re.match(r"^(?:아니|정정|틀리|오류|그렇지\s*않)", following) or re.search(
            r"다른\s*(?:작품|소설)|별개|무관|"
            r"(?:이|해당)\s*작품.{0,12}(?:나오지|등장하지|아니)", following,
        ):
            continue
        for length in (2, 3, 4):
            if len(query_text) - length < 3:
                continue
            character = re.escape(query_text[-length:])
            if re.search(
                rf"(?<![0-9A-Za-z가-힣]){character}"
                r"(?:은|는|이|가|의)?\s*(?:작가|저자)(?:는|은|가|를|의)?(?![0-9A-Za-z가-힣])",
                clause,
            ):
                continue
            role = re.compile(
                rf"(?<![0-9A-Za-z가-힣]){character}"
                rf"(?:은|는|이|가|을|를|의|도|만)?(?![0-9A-Za-z가-힣]).{{0,24}}"
                r"(?:주인공|등장인물|캐릭터|인물|의부|스승)"
            )
            if role.search(clause):
                return True
    return False


def _non_korean_noise_reason(query: str, item: Dict[str, Any], purpose: str = "") -> Optional[str]:
    """
    한글 질의에서 한국 웹소설 문맥과 무관한 외국어 결과의 필터 사유를 반환한다.

    None 이면 유지, 문자열이면 해당 사유로 브릿지에서 제외한다.
    """
    if not _contains_hangul(query):
        return None
    url = str(item.get("url") or "")
    # 0) 노이즈 도메인 블랙리스트 (중국 포털, 인도 정부 등)
    try:
        _host = (urlparse(url).hostname or "").lower()
    except Exception:
        _host = ""
    if _is_blacklisted_host(_host):
        return f"blacklisted_host:{_host or 'unknown'}"
    title = str(item.get("title") or "")
    content = str(item.get("content") or "")
    merged = f"{title} {content}"
    host_kind = _classify_korean_host(url)
    purpose_key = _purpose_key(purpose)
    novel_cues = _has_novel_cues(merged)
    # 2) 한글이 전혀 없으면 바로 노이즈
    if not _contains_hangul(merged):
        return f"no_hangul:{host_kind}"
    # 3) 질의의 한글 핵심 토큰이 스니펫에 없으면 노이즈
    q_tokens = _extract_query_core_tokens(query)
    if q_tokens:
        merged_norm = re.sub(r"\s+", "", merged)
        full_overlap = any(tok in merged_norm for tok in q_tokens)
        frag_overlap = any(
            frag in merged_norm
            for tok in q_tokens
            for frag in _query_token_fragments(tok)
        )
        if purpose_key in _PURPOSE_RELAXED_TITLE_RESOLUTION:
            # 제목/플랫폼 검증 계열은 약칭→정식명 브리지가 필요한 경우가 많다.
            # 공식/커뮤니티/참고 도메인에서는 "웹소설/연재/작가/플랫폼" 단서가 있으면
            # 질의 토큰 직접 일치가 약해도 일단 후보를 남긴다.
            if host_kind == "official":
                if not (full_overlap or frag_overlap or novel_cues):
                    return f"token_mismatch:{host_kind}"
            elif host_kind in {"community", "reference", "korean"}:
                if not (full_overlap or frag_overlap or novel_cues):
                    return f"token_mismatch:{host_kind}"
            else:
                if not (full_overlap or frag_overlap):
                    return f"token_mismatch:{host_kind or 'other'}"
        elif purpose_key in _PURPOSE_STRICT_ANCHOR:
            # 캐릭터/체인 검색은 인명 일반어 노이즈가 많아서 더 엄격하게 본다.
            if not (full_overlap or frag_overlap):
                return f"strict_anchor_mismatch:{host_kind or 'other'}"
            if len(q_tokens) <= 1 and not novel_cues:
                return f"strict_anchor_without_novel_cue:{host_kind or 'other'}"
        elif host_kind == "official":
            if not (full_overlap or frag_overlap):
                return f"token_mismatch:{host_kind}"
        elif host_kind == "community":
            if not (full_overlap or frag_overlap):
                return f"token_mismatch:{host_kind}"
        elif host_kind in {"reference", "korean"}:
            if not full_overlap and not _source_bound_compound_wiki_character_role(
                query, item, purpose,
            ):
                return f"token_mismatch:{host_kind}"
        else:
            if not full_overlap:
                return f"token_mismatch:{host_kind or 'other'}"
    # 4) 중국어/일본어/베트남어 위주 콘텐츠 탐지 (한글이 있더라도 중국어가 더 많으면 노이즈)
    _cjk_non_hangul = len(re.findall(r'[\u4e00-\u9fff\u3040-\u309f\u30a0-\u30ff]', merged))
    _hangul_count = len(re.findall(r'[\uac00-\ud7a3]', merged))
    if _cjk_non_hangul > 0 and _cjk_non_hangul > _hangul_count * 2:
        return f"cjk_dominant:{host_kind or 'other'}"
    return None


def _is_non_korean_noise_result(query: str, item: Dict[str, Any], purpose: str = "") -> bool:
    return _non_korean_noise_reason(query, item, purpose) is not None


def _merge_count_map(dst: Dict[str, int], src: Dict[str, int]) -> None:
    for key, value in (src or {}).items():
        if not key:
            continue
        try:
            delta = int(value)
        except Exception:
            continue
        if delta <= 0:
            continue
        dst[key] = int(dst.get(key, 0)) + delta


def _filter_korean_noise(
    query: str,
    items: List[Dict[str, Any]],
    purpose: str = "",
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, int]]:
    kept: List[Dict[str, Any]] = []
    removed: List[Dict[str, Any]] = []
    reason_counts: Dict[str, int] = {}

    for item in items or []:
        if not isinstance(item, dict):
            continue
        reason = _non_korean_noise_reason(query, item, purpose)
        if not reason:
            kept.append(item)
            continue
        reason_key = str(reason).split(":", 1)[0].strip() or "unknown"
        reason_counts[reason_key] = int(reason_counts.get(reason_key, 0)) + 1
        removed_item = dict(item)
        removed_item["filter_reason"] = reason
        removed.append(removed_item)

    return kept, removed, reason_counts


def _dedupe_search_items(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    deduped: List[Dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        title = str(item.get("title") or "").strip()
        key = (url, title)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return deduped


def _dedupe_by_url(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    deduped: List[Dict[str, Any]] = []
    seen_urls: set[str] = set()
    seen_title_url: set[tuple[str, str]] = set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        title = str(item.get("title") or "").strip()
        if url:
            key_url = re.sub(r"#.*$", "", url)
            if key_url in seen_urls:
                continue
            seen_urls.add(key_url)
        else:
            key = (title, str(item.get("content") or "")[:80])
            if key in seen_title_url:
                continue
            seen_title_url.add(key)
        deduped.append(item)
    return deduped


_DIRECT_SEARCH_PROVIDERS = {"naver", "bing"}
_DIRECT_SEARCH_EXCLUDED_HOSTS = {
    "search.naver.com",
    "m.search.naver.com",
    "www.naver.com",
    "naver.com",
    "search.shopping.naver.com",
    "dict.naver.com",
    "map.naver.com",
    "m.map.naver.com",
    "book.naver.com",
    "ader.naver.com",
    "adcr.naver.com",
    "m.adcr.naver.com",
    "www.bing.com",
    "bing.com",
    "www.google.com",
    "google.com",
    "search.daum.net",
}


class _SearchAnchorParser(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self._in_anchor = False
        self._href = ""
        self._parts: List[str] = []
        self.anchors: List[Dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: List[tuple[str, Optional[str]]]) -> None:
        if tag.lower() != "a":
            return
        attr_map = {str(k).lower(): str(v or "") for k, v in attrs}
        href = attr_map.get("href", "").strip()
        if not href:
            return
        self._in_anchor = True
        self._href = urljoin(self.base_url, href)
        self._parts = []

    def handle_data(self, data: str) -> None:
        if self._in_anchor and data:
            self._parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() != "a" or not self._in_anchor:
            return
        text = re.sub(r"\s+", " ", " ".join(self._parts)).strip()
        if text and self._href:
            self.anchors.append({"title": text, "url": self._href})
        self._in_anchor = False
        self._href = ""
        self._parts = []


def _decode_bing_redirect_url(url: str) -> str:
    try:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        encoded = (qs.get("u") or [""])[0]
        if not encoded:
            return url
        if encoded.startswith("a1"):
            encoded = encoded[2:]
        padded = encoded + "=" * (-len(encoded) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", "ignore")
        return decoded if decoded.startswith(("http://", "https://")) else url
    except Exception:
        return url


def _clean_direct_search_url(url: str) -> str:
    candidate = unquote(str(url or "").strip())
    if not candidate:
        return ""
    parsed = urlparse(candidate)
    host = (parsed.hostname or "").lower()
    if host in {"www.bing.com", "bing.com"} and parsed.path.startswith("/ck/"):
        candidate = _decode_bing_redirect_url(candidate)
        parsed = urlparse(candidate)
        host = (parsed.hostname or "").lower()
    if host in _DIRECT_SEARCH_EXCLUDED_HOSTS:
        qs = parse_qs(parsed.query)
        for key in ("url", "u", "r", "target"):
            for raw in qs.get(key, []):
                decoded = _decode_bing_redirect_url(unquote(raw))
                if decoded.startswith(("http://", "https://")):
                    return _clean_direct_search_url(decoded)
        return ""
    if not candidate.startswith(("http://", "https://")):
        return ""
    if re.search(r"\.(?:css|js|png|jpe?g|gif|svg|ico)(?:$|[?#])", candidate, re.IGNORECASE):
        return ""
    return candidate


def _is_naver_original_product_id_url(url: str) -> bool:
    """시리즈 검색 URL의 식별자는 페이지를 요청해 이동 경로를 확인한 뒤에만 상세 조회에 쓴다."""
    try:
        parsed = urlparse(str(url or ""))
        query = parse_qs(parsed.query, keep_blank_values=True)
        original_ids = [value for key, values in query.items()
                        if key.lower() == "originalproductid" for value in values]
        return bool(
            parsed.scheme == "https"
            and (parsed.hostname or "").lower() in {"series.naver.com", "m.series.naver.com"}
            and parsed.username is None and parsed.password is None
            and parsed.port is None and "#" not in url
            and parsed.path.lower() in {"/novel/detail.series", "/novel/detail.nhn"}
            and len(query) == 1 and len(original_ids) == 1
            and re.fullmatch(r"[0-9]+", original_ids[0]) is not None
        )
    except ValueError:
        return False


def _title_from_direct_url(url: str) -> str:
    try:
        parsed = urlparse(url or "")
        host = (parsed.hostname or "").lower()
        path = unquote(parsed.path or "")
    except Exception:
        return ""
    if host == "namu.wiki" and path.startswith("/w/"):
        title = path.split("/w/", 1)[1].split("/", 1)[0]
        return re.sub(r"[_\s]+", " ", title).strip()
    if host in {"arca.live"} and "/b/" in path:
        return ""
    return ""


def _is_direct_search_breadcrumb_title(title: str, url: str) -> bool:
    clean = re.sub(r"\s+", " ", title or "").strip()
    if not clean:
        return True
    lower = clean.lower()
    try:
        host = (urlparse(url or "").hostname or "").lower()
    except Exception:
        host = ""
    if clean in {"NAVER", "Bing", "Google", "Daum"}:
        return True
    if clean.endswith("›"):
        return True
    if "›" in clean and host:
        host_label = host.replace("www.", "").split(".", 1)[0]
        if host_label and host_label in lower and len(clean) <= 80:
            return True
    if host and lower in {host, host.replace("www.", ""), f"{host} ›"}:
        return True
    return False


def _direct_search_url(provider: str, query: str) -> str:
    from urllib.parse import urlencode

    if provider == "naver":
        return "https://search.naver.com/search.naver?" + urlencode({"query": query})
    if provider == "bing":
        return "https://www.bing.com/search?" + urlencode({"q": query})
    raise ValueError(f"unsupported direct search provider: {provider}")


def _normalize_direct_search_items(
    *,
    html: str,
    provider: str,
    base_url: str,
    query: str,
    purpose: str,
    limit: int,
) -> List[Dict[str, Any]]:
    parser = _SearchAnchorParser(base_url)
    try:
        parser.feed(html or "")
    except Exception:
        return []
    items: List[Dict[str, Any]] = []
    seen_urls: set[str] = set()
    for anchor in parser.anchors:
        title = re.sub(r"\s+", " ", str(anchor.get("title") or "")).strip()
        url = _clean_direct_search_url(anchor.get("url") or "")
        if not title or len(title) < 2 or not url:
            continue
        clean_title = re.sub(r"\s*[-|:]\s*(네이버\s*검색|Bing|검색)$", "", title).strip()
        if _is_direct_search_breadcrumb_title(clean_title or title, url):
            recovered_title = _title_from_direct_url(url)
            if not recovered_title:
                continue
            clean_title = recovered_title
        item = {
            "title": clean_title or title,
            "url": url,
            "content": clean_title or title,
            "engine": f"direct_{provider}",
            "source_url_original": url,
            "official_detail_verified": False,
            "official_detail_verification_state": "hold_pending_normal_fetch_redirect",
        }
        if _non_korean_noise_reason(query, item, purpose):
            continue
        key = re.sub(r"#.*$", "", url)
        if key in seen_urls:
            continue
        seen_urls.add(key)
        items.append(item)
        if len(items) >= limit:
            break
    return items


def _direct_search_fallback_reason(
    *,
    filtered_items: List[Dict[str, Any]],
    degraded: bool,
    possible_throttle: bool,
    num_results: int,
    raw_items: Optional[List[Dict[str, Any]]] = None,
    filtered_out_items: Optional[List[Dict[str, Any]]] = None,
    filter_reason_counts: Optional[Dict[str, int]] = None,
) -> str:
    if not _env_bool("MCP_DIRECT_SEARCH_FALLBACK", True):
        return ""
    accepted_count = len(filtered_items or [])
    raw_count = len(raw_items or [])
    reason_counts = filter_reason_counts or {}
    mismatch_count = sum(
        int(reason_counts.get(key, 0) or 0)
        for key in ("token_mismatch", "no_hangul", "blacklisted_host", "cjk_dominant")
    )
    noise_ratio = _foreign_noise_ratio(list(filtered_out_items or []) + list(raw_items or []))
    if accepted_count == 0:
        if raw_count >= 8 and mismatch_count >= max(4, raw_count // 2):
            return "low_bridge_after_filter"
        if raw_count >= 8 and noise_ratio >= 0.65:
            return "foreign_noise_dominant"
        return "empty_results"
    if (degraded or possible_throttle) and accepted_count < min(3, max(1, num_results // 3)):
        return "degraded_low_accepted"
    if raw_count >= 8 and accepted_count <= 2 and mismatch_count >= max(4, raw_count // 2):
        return "low_bridge_after_filter"
    if raw_count >= 8 and noise_ratio >= 0.65 and accepted_count < num_results:
        return "foreign_noise_dominant"
    return ""


def _run_exact_title_direct_fallback_reason(
    request: SearchRequest,
    *,
    filtered_items: List[Dict[str, Any]],
    raw_items: List[Dict[str, Any]],
    filtered_out_items: List[Dict[str, Any]],
) -> str:
    """정확한 제목으로 직접 검색할 때는 연구 범위가 확인된 요청만 허용한다."""
    if not _env_bool("MCP_DIRECT_SEARCH_FALLBACK", False):
        return ""
    if _purpose_key(request.purpose) != "official_title_verify":
        return ""
    if not _run_direct_source_binding_digest(request):
        return ""
    if filtered_items:
        return ""
    if not raw_items:
        return "run_exact_title_empty"
    if len(raw_items) != 10 or len(filtered_out_items) != 10:
        return ""
    unrelated_reasons = ("token_mismatch:", "no_hangul:", "blacklisted_host:", "cjk_dominant:")
    for raw, rejected in zip(raw_items, filtered_out_items):
        if not isinstance(raw, dict) or not isinstance(rejected, dict):
            return ""
        url = str(raw.get("url") or "").strip()
        if not url or "filter_reason" in raw:
            return ""
        # _filter_korean_noise는 원본 행에 제외 사유 하나만 덧붙인다.
        # URL이 같아도 나머지 필드가 다르면 같은 행으로 볼 수 없다.
        if {key: value for key, value in rejected.items() if key != "filter_reason"} != raw:
            return ""
        reason = str(rejected.get("filter_reason") or "")
        if not reason.startswith(unrelated_reasons):
            return ""
        if _non_korean_noise_reason(request.query, raw, request.purpose) != reason:
            return ""
    return "run_exact_title_irrelevant10"


def _run_direct_source_binding_digest(request: SearchRequest) -> str:
    """지정한 실행과 행을 검증하고 실행 시점의 출처 확인 기록에서 해시를 반환한다."""
    run_id = str(request.run_id or "").strip()
    post_id = str(request.post_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", run_id):
        return ""
    if not re.fullmatch(r"[0-9]{1,20}", post_id):
        return ""
    if run_id != os.getenv("MCP_DIRECT_SEARCH_RUN_ID", "").strip():
        return ""
    if post_id != os.getenv("MCP_DIRECT_SEARCH_POST_ID", "").strip():
        return ""
    receipt = request.source_receipt
    fields = {
        "schema_version", "run_id", "post_id", "canonical_title",
        "author_alias_span", "author_source", "original_post_sha256",
        "alias_relation_evidence_ref", "alias_relation_evidence_sha256",
        "relation_kind", "required_site_query",
    }
    if not isinstance(receipt, dict) or set(receipt) != fields:
        return ""
    if any(not isinstance(receipt.get(key), str) for key in fields):
        return ""
    if (receipt["schema_version"] != "source_bound_canonical_title_v1"
            or receipt["relation_kind"] != "alias_of"
            or receipt["run_id"] != run_id
            or receipt["post_id"] != post_id
            or receipt["author_source"] not in {"author_title", "author_body"}):
        return ""
    normalized_query = re.sub(r"\s+", " ", request.query or "").strip()
    normalized_title = re.sub(r"\s+", " ", receipt["canonical_title"]).strip()
    if not normalized_query or normalized_query != normalized_title:
        return ""
    if re.search(r"(?i)(?:\bsite:|https?://|[\"“”‘’])", normalized_query):
        return ""
    if receipt["required_site_query"] not in {
        f'site:novelpia.com/novel "{normalized_title}"',
        f'site:munpia.com "{normalized_title}"',
    }:
        return ""
    if not 1 <= len(receipt["author_alias_span"].strip()) <= 120:
        return ""
    if not 1 <= len(receipt["alias_relation_evidence_ref"].strip()) <= 500:
        return ""
    if not all(re.fullmatch(r"[0-9a-f]{64}", receipt[key]) for key in (
        "original_post_sha256", "alias_relation_evidence_sha256",
    )):
        return ""
    from hashlib import sha256
    from json import dumps

    digest = sha256(dumps(
        receipt, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    return digest


def _direct_search_fallback_readyz_ok() -> bool:
    if _env_bool("MCP_DIRECT_SEARCH_EXACT_TITLE_ONLY", False):
        return False
    if not _env_bool("MCP_DIRECT_SEARCH_FALLBACK_READYZ_OK", False):
        return False
    if not _env_bool("MCP_DIRECT_SEARCH_FALLBACK", True):
        return False
    providers = [
        p.strip().lower()
        for p in os.getenv("MCP_DIRECT_SEARCH_PROVIDERS", "naver,bing").split(",")
        if p.strip().lower() in _DIRECT_SEARCH_PROVIDERS
    ]
    return bool(providers)


def _call_direct_search_fallback(query: str, num_results: int, purpose: str, *, deadline: float) -> Dict[str, Any]:
    providers_raw = os.getenv("MCP_DIRECT_SEARCH_PROVIDERS", "naver,bing")
    providers = list(dict.fromkeys(
        p.strip().lower()
        for p in providers_raw.split(",")
        if p.strip().lower() in _DIRECT_SEARCH_PROVIDERS
    )) or ["naver", "bing"]
    try:
        timeout_sec = max(3.0, min(float(os.getenv("MCP_DIRECT_SEARCH_TIMEOUT_SEC", "12")), 30.0))
    except Exception:
        timeout_sec = 12.0
    max_items = max(1, min(int(num_results or DEFAULT_NUM_RESULTS), 10))
    headers = {
        "User-Agent": _random_browser_ua(),
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    items: List[Dict[str, Any]] = []
    errors: List[str] = []
    used_providers: List[str] = []
    attempted_providers: List[str] = []
    for provider in providers:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            errors.append(f"{provider}:search_budget_exhausted")
            break
        attempted_providers.append(provider)
        search_url = _direct_search_url(provider, query)
        try:
            resp = httpx.get(search_url, headers=headers, timeout=min(timeout_sec, remaining), follow_redirects=True)
            resp.raise_for_status()
            found = _normalize_direct_search_items(
                html=resp.text,
                provider=provider,
                base_url=search_url,
                query=query,
                purpose=purpose,
                limit=max_items,
            )
            if found:
                used_providers.append(provider)
                items = _dedupe_by_url(items + found)
            if len(items) >= max_items:
                break
        except Exception as exc:
            errors.append(f"{provider}:{exc}")
    return {
        "results": _rank_direct_search_items(items, query)[:max_items],
        "count": len(_rank_direct_search_items(items, query)[:max_items]),
        "providers": used_providers,
        "attempted_providers": attempted_providers,
        "errors": errors[-5:],
    }


def _rank_direct_search_items(items: List[Dict[str, Any]], query: str) -> List[Dict[str, Any]]:
    def _rank(item: Dict[str, Any], idx: int) -> tuple[int, int, int]:
        url = str(item.get("url") or "")
        kind = _classify_korean_host(url)
        if _is_direct_official_detail_url(url):
            tier = 0
        elif kind == "official" and not _is_direct_non_detail_url(url):
            tier = 1
        else:
            tier = {
                "official": 2,
                "reference": 3,
                "community": 4,
                "korean": 5,
            }.get(kind, 6)
        merged = re.sub(r"\s+", "", f"{item.get('title') or ''} {item.get('content') or ''}")
        overlap = sum(1 for tok in _extract_query_core_tokens(query) if tok and tok in merged)
        return (tier, -overlap, idx)

    return [
        item
        for _, item in sorted(
            enumerate(items or []),
            key=lambda pair: _rank(pair[1], pair[0]),
        )
    ]


def _has_official_platform_result(items: List[Dict[str, Any]]) -> bool:
    for item in items or []:
        if not isinstance(item, dict):
            continue
        try:
            host = (urlparse(str(item.get("url") or "")).hostname or "").lower()
        except Exception:
            host = ""
        if _host_matches(host, _OFFICIAL_PLATFORM_DOMAINS):
            return True
    return False


def _is_short_generic_query(query: str) -> bool:
    tokens = _extract_query_core_tokens(query)
    if not tokens:
        return True
    non_generic = [tok for tok in tokens if tok not in _QUERY_GENERIC_HANGUL_TOKENS]
    if len(non_generic) == 1 and len(non_generic[0]) <= 2:
        return True
    return False


def _is_meaning_only_query(query: str, purpose: str) -> bool:
    purpose_key = _purpose_key(purpose)
    if purpose_key in {"term_definition", "dictionary", "meaning"}:
        return True
    q = str(query or "")
    if re.search(r"(뜻|의미|차이|무슨\s*뜻|무슨\s*의미)", q) and not re.search(
        r"(정식\s*제목|작품명|웹소설|소설|노벨피아|문피아|시리즈|카카오페이지)",
        q,
    ):
        return True
    return False


def _foreign_noise_ratio(items: List[Dict[str, Any]]) -> float:
    if not items:
        return 0.0
    noisy = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        reason = str(item.get("filter_reason") or "")
        if reason.startswith(("no_hangul", "blacklisted_host", "cjk_dominant", "token_mismatch")):
            noisy += 1
            continue
        merged = f"{item.get('title') or ''} {item.get('content') or ''}"
        hangul = len(re.findall(r"[\uac00-\ud7a3]", merged))
        cjk = len(re.findall(r"[\u4e00-\u9fff\u3040-\u30ff]", merged))
        latin = len(re.findall(r"[A-Za-z]", merged))
        if (cjk > hangul * 2 and cjk > 6) or (latin > max(20, hangul * 5)):
            noisy += 1
    return noisy / max(1, len(items))


def _headless_fallback_reason(
    *,
    request: SearchRequest,
    filtered_items: List[Dict[str, Any]],
    raw_items: List[Dict[str, Any]],
    filtered_out_items: List[Dict[str, Any]],
    filter_reason_counts: Dict[str, int],
    degraded: bool,
    possible_throttle: bool,
    num_results: int,
) -> Optional[str]:
    if not HEADLESS_SEARCH_ENABLED:
        return None
    if time.time() < _HEADLESS_BACKOFF_UNTIL:
        return None
    query = request.query.strip()
    purpose_key = _purpose_key(request.purpose)
    if not _contains_hangul(query):
        return None
    if purpose_key in _PURPOSE_HEADLESS_EXCLUDED:
        return None
    if _is_meaning_only_query(query, request.purpose):
        return None
    if _is_short_generic_query(query):
        return None

    accepted_count = len(filtered_items or [])
    raw_count = len(raw_items or [])
    official_missing = not _has_official_platform_result(filtered_items)
    allowed_purpose = purpose_key in _PURPOSE_HEADLESS_ALLOWED
    critical_official_purpose = purpose_key in _PURPOSE_HEADLESS_CRITICAL_OFFICIAL
    noise_ratio = _foreign_noise_ratio(list(filtered_out_items or []) + list(raw_items or []))
    mismatch_count = sum(
        int(filter_reason_counts.get(key, 0))
        for key in ("token_mismatch", "no_hangul", "blacklisted_host", "cjk_dominant")
    )

    if accepted_count == 0:
        return "empty_results"
    if (degraded or possible_throttle) and accepted_count < min(3, max(1, num_results // 3)):
        return "degraded_low_accepted"
    if raw_count >= 8 and accepted_count <= 2 and mismatch_count >= max(4, raw_count // 2):
        return "low_bridge_after_filter"
    if raw_count >= 8 and noise_ratio >= 0.65 and accepted_count < num_results:
        return "foreign_noise_dominant"
    if critical_official_purpose and official_missing and accepted_count < min(5, max(2, num_results // 2)):
        return "official_candidate_missing"
    if allowed_purpose and official_missing and (degraded or accepted_count < 3 or mismatch_count >= 5):
        return "official_candidate_missing"
    return None


async def _post_headless_search(body: dict, timeout: float) -> httpx.Response:
    async with httpx.AsyncClient(timeout=timeout) as client:
        return await client.post(HEADLESS_SEARCH_URL, json=body)


_AUDIT_INSTANCE = str(uuid.uuid4())
_AUDIT_LOCK = threading.Lock()
_AUDIT_SEQ = 0
_AUDIT_STARTED = 0
_AUDIT_FINISHED = 0


def _audit_snapshot():
    with _AUDIT_LOCK:
        return dict(instance_id=_AUDIT_INSTANCE, seq=_AUDIT_SEQ, started=_AUDIT_STARTED,
                    finished=_AUDIT_FINISHED, in_flight=_AUDIT_STARTED - _AUDIT_FINISHED)


def _audit_event(context, event, **fields):
    global _AUDIT_SEQ, _AUDIT_STARTED, _AUDIT_FINISHED
    with _AUDIT_LOCK:
        _AUDIT_SEQ += 1
        if event in ("dispatch", "start"):
            _AUDIT_STARTED += 1
        elif event == "terminal":
            _AUDIT_FINISHED += 1
        row = dict(context, schema="v2", service="bridge", event=event,
                   instance_id=_AUDIT_INSTANCE, seq=_AUDIT_SEQ,
                   utc_ns=time.time_ns(), mono_ns=time.monotonic_ns(), **fields)
        line = json.dumps(row, separators=(",", ":"))
        # -u 모드에서는 다른 스레드가 본문만 쓰고 아직 줄을 바꾸지 않았을 수 있다.
        if sys.stderr is sys.__stderr__ and sys.stderr.write_through:
            line = "\n" + line
        sys.stderr.write(line + "\n")
        sys.stderr.flush()


def _headless_shard():
    host = urlparse(HEADLESS_SEARCH_URL).hostname or "local"
    return host.removeprefix("warp-")


def _call_headless_search(query: str, num_results: int, purpose: str, *, timeout: float,
                          budget_limited: bool = False, search_request_id=None, run_id=None,
                          origin="bridge", canary_bypass_cache=False) -> Dict[str, Any]:
    global _HEADLESS_BACKOFF_UNTIL
    started = time.monotonic_ns()
    deadline = time.time_ns() + int(timeout * 1_000_000_000)
    ids = dict(attempt_id=uuid.uuid4().hex, search_request_id=search_request_id or uuid.uuid4().hex,
               run_id=run_id, shard=_headless_shard(), origin=origin)
    audit = dict(ids, deadline_unix_ns=deadline, budget_ms=round(timeout * 1000))
    body = dict(ids, query=query, num_results=max(1, min(int(num_results or 10), 10)),
                purpose=purpose or "", budget_sec=timeout, bridge_deadline_unix_ns=deadline)
    if canary_bypass_cache:
        body["canary_bypass_cache"] = True
    outcome, status, abort_ns = "error", None, None
    _audit_event(audit, "dispatch")
    try:
        response = asyncio.run(asyncio.wait_for(_post_headless_search(body, timeout), timeout))
        status = response.status_code
        response.raise_for_status()
        payload = response.json() if response.content else {}
        if not isinstance(payload, dict):
            raise ValueError("invalid browser response")
        if any(key in payload and payload[key] != ids[key] for key in ("attempt_id", "search_request_id", "run_id")):
            raise ValueError("browser attempt identity mismatch")
        if payload.get("blocked"):
            _HEADLESS_BACKOFF_UNTIL = time.time() + HEADLESS_COOLDOWN_SEC
        outcome = "reply"
        return {**payload, **ids, "http_status": status}
    except asyncio.CancelledError:
        outcome, abort_ns = "cancel", time.time_ns()
        raise
    except Exception as exc:
        abort_ns = time.time_ns()
        transport_timeout = isinstance(exc, (httpx.TimeoutException, asyncio.TimeoutError, TimeoutError))
        outcome = "timeout" if transport_timeout else "error"
        if not (budget_limited and transport_timeout):
            _HEADLESS_BACKOFF_UNTIL = time.time() + min(HEADLESS_COOLDOWN_SEC, 120)
        print(f"[mcp-bridge] headless fallback failed: {exc!r}", file=sys.stderr, flush=True)
        return {**ids, "http_status": status, "results": [], "blocked": False, "raw_total": 0,
                "error": str(exc) or type(exc).__name__, "degraded": True,
                "transport_timeout": transport_timeout}
    finally:
        _audit_event(audit, "terminal", outcome=outcome, status=status, abort_ns=abort_ns,
                     elapsed_ms=(time.monotonic_ns() - started) / 1e6)


def _headless_degraded(payload):
    return (payload.get("degraded") is not False or payload.get("cleanup_ok") is False
            or any(payload.get(k) for k in ("blocked", "error", "errors", "skipped", "deadline_exceeded",
                                            "timeout", "transport_timeout")))


def _normalize_headless_items(payload: Dict[str, Any], query: str, purpose: str) -> List[Dict[str, Any]]:
    raw_results = payload.get("results") or []
    normalized: List[Dict[str, Any]] = []
    if not isinstance(raw_results, list):
        return normalized
    for item in raw_results:
        if not isinstance(item, dict):
            continue
        candidate = {
            "title": str(item.get("title") or "").strip(),
            "url": str(item.get("url") or "").strip(),
            "content": str(item.get("content") or "").strip(),
            "engine": str(item.get("engine") or "headless_google").strip() or "headless_google",
        }
        if not candidate["title"] or not candidate["url"]:
            continue
        if _non_korean_noise_reason(query, candidate, purpose):
            continue
        normalized.append(candidate)
    return normalized


def _build_search_preview_items(items: List[Dict[str, Any]], *, limit: int = 5) -> List[Dict[str, Any]]:
    preview: List[Dict[str, Any]] = []
    try:
        safe_limit = max(1, min(int(limit), 10))
    except Exception:
        safe_limit = 5

    for item in (items or [])[:safe_limit]:
        if not isinstance(item, dict):
            continue
        preview.append(
            {
                "title": str(item.get("title") or "").strip(),
                "url": str(item.get("url") or "").strip(),
                "content": str(item.get("content") or "").strip()[:240],
                "engine": str(item.get("engine") or "").strip(),
                "filter_reason": str(item.get("filter_reason") or "").strip(),
            }
        )
    return preview


@app.get("/readyz")
@app.get("/healthz/deep")
def readyz():
    """SearXNG와 헤드리스 브라우저 연결을 포함해 서비스 준비 상태를 확인한다."""
    urls = _get_searchxng_urls()
    checks: List[Dict[str, Any]] = []
    any_ok = False
    for u in urls:
        try:
            resp = httpx.get(f"{u}/healthz", timeout=5.0)
            ok = bool(resp.status_code == 200)
            checks.append(
                {
                    "url": u,
                    "ok": ok,
                    "status_code": resp.status_code,
                    "backoff_until": _ENDPOINT_BACKOFF_UNTIL.get(u, 0.0),
                }
            )
            any_ok = any_ok or ok
        except Exception as e:
            checks.append(
                {
                    "url": u,
                    "ok": False,
                    "error": str(e),
                    "backoff_until": _ENDPOINT_BACKOFF_UNTIL.get(u, 0.0),
                }
            )
    headless_ok = _headless_health_ok()
    direct_fallback_ready = _direct_search_fallback_readyz_ok()
    payload = {
        "status": "ok" if (any_ok or headless_ok or direct_fallback_ready) else "degraded",
        "searxng": any_ok,
        "headless_search": headless_ok,
        "direct_search_fallback": direct_fallback_ready,
        "direct_search_degraded_provider": bool(direct_fallback_ready and not any_ok and not headless_ok),
        "checks": checks,
    }
    if _SOLVER_GATE and _SOLVER_GATE.enabled:
        payload["solver"] = _SOLVER_GATE.status()
    return payload


def _headless_health_ok() -> bool:
    if not HEADLESS_SEARCH_ENABLED:
        return False
    try:
        url = HEADLESS_SEARCH_URL.rsplit("/", 1)[0].rstrip("/") + "/healthz"
        response = httpx.get(url, timeout=2.0)
        if response.status_code != 200:
            return False
        payload = response.json()
        return isinstance(payload, dict) and payload.get("status") == "ok"
    except Exception:
        return False


def _character_age_naver_refinement(request: SearchRequest, dispatches: List[Dict[str, Any]]) -> tuple:
    """CSE를 쓸 수 없으면 같은 검색 인스턴스에서 등장인물 단서를 다시 찾는다."""
    match = CHARACTER_AGE_QUERY.fullmatch(request.query)
    if request.purpose != "character_age_probe" or not match:
        return "", None
    cse_missing = any(
        any(
            entry.get("engine") == "google cse" and entry.get("reason") not in {"priority_reserve", "min_interval"}
            for entry in dispatch.get("optional_skipped") or []
        )
        or any(
            (entry[0] if isinstance(entry, (tuple, list)) and entry else entry) == "google cse"
            for entry in dispatch.get("optional_unresponsive_engines") or []
        )
        for dispatch in dispatches
    )
    if not cse_missing:
        return "", None
    character, age = match.groups()
    return f"{character} {age}세 본작 웹소설", character_age_protagonist_pattern(character, age)


def _loopback(peer: Request | None) -> bool:
    return bool(peer and peer.client and peer.client.host in {"127.0.0.1", "::1"})


def _canary_payload(body):
    return (isinstance(body, dict) and set(body) == {"query", "num_results", "purpose", "run_id"}
            and body["query"] == "전지적 독자 시점" and type(body["num_results"]) is int
            and body["num_results"] == 5 and body["purpose"] == "official_title_verify"
            and isinstance(body["run_id"], str) and re.fullmatch(r"w50-canary-[A-Za-z0-9_-]+", body["run_id"]) is not None)


@app.post("/internal/naver-canary")
async def naver_canary(request: Request):
    if not _loopback(request):
        raise HTTPException(403, "loopback only")
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "invalid canary") from None
    if not _canary_payload(body):
        raise HTTPException(400, "invalid canary")
    started = time.monotonic_ns()
    request_id = uuid.uuid4().hex
    result = await asyncio.to_thread(
        _call_headless_search, **body, timeout=8.0, budget_limited=True, origin="canary",
        canary_bypass_cache=True, search_request_id=request_id)
    items = _normalize_headless_items(result, body["query"], body["purpose"])
    elapsed = (time.monotonic_ns() - started) / 1e6
    fields = {k: result.get(k) for k in ("http_status", "nav_http_status", "cached", "provider",
                                        "engine", "raw_total", "attempt_id", "error", "diagnostics")}
    return dict(fields, normalized_count=len(items), elapsed_ms=elapsed, search_request_id=request_id,
                run_id=body["run_id"], shard=_headless_shard(),
                degraded=(_headless_degraded(result) or not items or elapsed >= 8000),
                deadline_exceeded=bool(result.get("deadline_exceeded")))


async def _canary_peer(peer: Request):
    # Pydantic이 자료형을 바꾸거나 추가 필드를 제거하기 전에 원래 자료형과 키를 확인한다.
    if not _loopback(peer):
        return False
    try:
        return _canary_payload(await peer.json())
    except ValueError:
        return False


@app.post("/mcp/search")
def mcp_search(request: SearchRequest, bypass: bool = Depends(_canary_peer)) -> Dict[str, Any]:
    try:
        return _mcp_search(request, canary_bypass_cache=bypass is True)
    finally:
        # HTTP 502로 종료한 전송에서도 관측된 제한을 보존한다.
        if _SOLVER_GATE and _SOLVER_GATE.enabled:
            _SOLVER_GATE.flush_if_due()


def _mcp_search(request: SearchRequest, *, canary_bypass_cache=False) -> dict[str, Any]:
    if not request.query.strip():
        raise HTTPException(status_code=400, detail="query is required")

    started = time.monotonic()
    budget = _optional_env_float("MCP_BRIDGE_TOTAL_SEARCH_BUDGET_SEC", MCP_BRIDGE_TOTAL_SEARCH_BUDGET_SEC, 0.1, 300)
    deadline = started + budget
    partial_timeout_reason = ""

    def retry_after(delay: float) -> bool:
        nonlocal partial_timeout_reason
        if deadline - time.monotonic() <= delay:
            partial_timeout_reason = "searxng_retry_budget_exhausted"
            return False
        time.sleep(delay)
        return True

    search_request_id = uuid.uuid4().hex[:12]
    num_results = request.num_results or DEFAULT_NUM_RESULTS
    params = {"q": request.query, "format": "json", "safesearch": "0", "pageno": "1"}
    default_language = os.getenv("MCP_SEARCH_LANGUAGE", "ko-KR").strip()
    if default_language:
        params["language"] = default_language
    try:
        max_retries = max(0, min(int(os.getenv("MCP_SEARCH_MAX_RETRIES", "1")), 8))
    except Exception:
        max_retries = 1
    try:
        max_pages = max(1, min(int(os.getenv("MCP_SEARCH_MAX_PAGES", "2")), 5))
    except Exception:
        max_pages = 2
    try:
        backoff_ms = max(50, min(int(os.getenv("MCP_SEARCH_RETRY_BACKOFF_MS", "250")), 5000))
    except Exception:
        backoff_ms = 250
    retry_on_empty = _env_bool("MCP_SEARCH_RETRY_ON_EMPTY", True)
    soft_fail = _env_bool("MCP_SEARCH_SOFT_FAIL", True)
    timeout_sec = float(os.getenv("MCP_SEARCH_TIMEOUT_SEC", "20"))
    all_candidates = (
        [(os.getenv("SEARCHXNG_URL") or SEARCHXNG_URL).strip().rstrip("/")]
        if request.cse_only else _active_searchxng_urls(deadline=deadline)
    )
    gate = _SOLVER_GATE
    endpoint_candidates = all_candidates
    dropped_endpoints = []
    if gate and gate.enabled and not request.cse_only:
        endpoint_candidates, dropped_endpoints = gate.gated_endpoints(all_candidates)
    # 기본 엔진을 명시해 인스턴스 기본값(yahoo/wikidata 등) 유입을 방지한다.
    # presearch는 access denied가 반복되어 모든 검색을 degraded로 만들 수 있어 기본값에서 제외한다.
    # CAPTCHA가 잦은 startpage/duckduckgo/brave는 기본값에서 제외한다.
    _query_has_hangul = _contains_hangul(request.query)
    _default_primary = "google,bing,webcrawler,naver"
    _default_fallback = "webcrawler,google,bing,naver"
    primary_engines = _sanitize_engines(
        os.getenv("MCP_SEARCH_ENGINES", _default_primary).strip(),
        _default_primary,
    )
    fallback_engines = _sanitize_engines(
        os.getenv("MCP_SEARCH_FALLBACK_ENGINES", _default_fallback).strip(),
        _default_fallback,
    )
    optional_engines = _optional_engine_names()
    openserp_google_url = os.getenv("MCP_OPENSERP_GOOGLE_URL", "").strip()
    if openserp_google_url:
        primary_engines = _drop_engines(primary_engines, _SEARXNG_GOOGLE_ENGINES)
        fallback_engines = _drop_engines(fallback_engines, _SEARXNG_GOOGLE_ENGINES)
    if request.cse_only:
        if "google cse" not in primary_engines.split(","):
            raise HTTPException(status_code=503, detail="Google CSE is not enabled on the primary search instance")
        if request.source_receipt is not None:
            raise HTTPException(status_code=422, detail="CSE-only search does not accept a direct-search receipt")
        max_retries = 0
        max_pages = 1
        primary_engines = "google cse"
        optional_engines = {"google cse"}
    dispatches: List[Dict[str, Any]] = []
    purpose_key = _purpose_key(request.purpose)
    cse_priority = request.cse_only or purpose_key in _CSE_PRIORITY_PURPOSES
    if (
        not request.cse_only
        and purpose_key == "title_anchor_official_probe"
        and _env_bool("MCP_SEARCH_CSE_PRIORITY_ONLY")
        and _CSE_NOVELPIA_SINGLE_TERM_PROBE.fullmatch(request.query.strip())
    ):
        # 범위가 좁은 조회는 기본 엔진 결과를 유지하고 호출 간격에 제한이 있는 CSE는 아껴 둔다.
        cse_priority = False
    health_check = not request.cse_only and purpose_key == "health_check"

    # SearXNG botdetection은 X-Forwarded-For / X-Real-IP 헤더가 없으면 에러/차단을 유발할 수 있음.
    # 실제 브라우저 UA 로테이션으로 업스트림 검색엔진 차단 회피
    headers = {
        "User-Agent": _random_browser_ua(),
        "X-Forwarded-For": "127.0.0.1",
        "X-Real-IP": "127.0.0.1",
        "X-Forwarded-Proto": "http",
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
    }
    data: Dict[str, Any] = {}
    attempts = 0
    possible_throttle = False
    throttled_endpoints = set()
    retry_errors: List[str] = []
    used_endpoint = endpoint_candidates[0] if endpoint_candidates else SEARCHXNG_URL.rstrip("/")
    local_endpoint = used_endpoint
    remote_candidates = endpoint_candidates[1:] if len(endpoint_candidates) > 1 else []

    _local_degraded = False  # 로컬 인스턴스에서 연속 저하 감지
    pages_fetched = 0
    raw_items: List[Dict[str, Any]] = []
    filtered_items: List[Dict[str, Any]] = []
    filtered_out_items: List[Dict[str, Any]] = []
    filter_reason_counts: Dict[str, int] = {}

    for attempt in range(max_retries + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            partial_timeout_reason = "searxng_budget_exhausted"
            break
        attempts = attempt + 1
        raw_items = []
        filtered_items = []
        filtered_out_items = []
        filter_reason_counts = {}
        pages_fetched = 0
        # 재시도 전략:
        # 1) 로컬 인스턴스의 기본 엔진을 사용한다.
        # 2) 로컬 보조 엔진을 시도한다. 로컬 검색 품질이 떨어졌으면 바로 원격으로 전환한다.
        # 원격 기본 엔진은 bridge가 엔진 목록을 제어할 필요가 없는 경우에만 사용한다.
        if attempt == 0:
            used_endpoint = local_endpoint
        elif attempt == 1 and not _local_degraded:
            used_endpoint = local_endpoint
        else:
            if remote_candidates:
                # 로컬 저하 시 attempt=1부터 바로 원격 사용
                ridx = (attempt - (1 if _local_degraded else 2)) % len(remote_candidates)
                used_endpoint = remote_candidates[ridx]
            else:
                used_endpoint = local_endpoint
        if attempt and gate and gate.enabled:
            # 직전 시도에서 새로 403·429가 발생한 경우에도 쓸 수 있는 후보를 먼저 고른다.
            eligible, dropped_endpoints = gate.gated_endpoints(all_candidates)
            if eligible and used_endpoint not in eligible:
                used_endpoint = eligible[0]
        req_params = dict(params)
        if used_endpoint == local_endpoint or optional_engines or openserp_google_url:
            req_params["engines"] = primary_engines if attempt == 0 else fallback_engines
        # 원격 인스턴스에서는 site: 접두어를 제거한 단순 쿼리 사용
        # (공개 인스턴스는 site: 연산자 지원이 불안정할 수 있음)
        if used_endpoint != local_endpoint and "site:" in req_params.get("q", ""):
            _orig_q = req_params["q"]
            _clean_q = re.sub(r"site:\S+\s*(?:OR\s+site:\S+\s*)*", "", _orig_q).strip()
            if _clean_q:
                req_params["q"] = _clean_q
        try:
            response_data = _dispatch_searxng_page(
                used_endpoint, req_params, headers, min(timeout_sec, remaining), optional_engines, attempts, dispatches,
                cse_priority=cse_priority, health_check=health_check, dropped_endpoints=dropped_endpoints,
            )
            if response_data is None:
                data = {"errors": ["no_eligible_searxng_engines"]}
                break
            data = response_data
        except httpx.HTTPError as exc:
            # 원인을 파악할 수 있게 stderr에 세부 내용을 남긴다.
            try:
                print(
                    f"[mcp-bridge] searchxng request failed: endpoint={used_endpoint} err={exc!r}",
                    file=sys.stderr,
                    flush=True,
                )
            except Exception:
                pass
            retry_errors.append(str(exc) or type(exc).__name__)
            if isinstance(exc, httpx.TimeoutException) and time.monotonic() >= deadline:
                partial_timeout_reason = "searxng_budget_exhausted"
            status_code = None
            if isinstance(exc, httpx.HTTPStatusError):
                status_code = int(exc.response.status_code)
            # 일부 퍼블릭 인스턴스는 /search JSON API를 비활성화(404)한다.
            # 이런 경우 현재 인스턴스를 건너뛰고 다음 시도로 넘어간다.
            if status_code == 404 and attempt < max_retries:
                _mark_endpoint_backoff(used_endpoint, status_code=status_code)
                retry_errors.append("http:404(search_api_unsupported)")
                sleep_sec = (backoff_ms / 1000.0) * (attempt + 1)
                if retry_after(sleep_sec):
                    continue
            if status_code in _RETRYABLE_SEARCH_STATUS:
                possible_throttle = True
                throttled_endpoints.add(used_endpoint)
                _mark_endpoint_backoff(used_endpoint, status_code=status_code)
                if attempt < max_retries:
                    sleep_sec = (backoff_ms / 1000.0) * (attempt + 1)
                    if retry_after(sleep_sec):
                        continue
            if attempt < max_retries and isinstance(exc, (httpx.ConnectError, httpx.TimeoutException)):
                _mark_endpoint_backoff(used_endpoint, status_code=status_code, exc=exc)
                sleep_sec = (backoff_ms / 1000.0) * (attempt + 1)
                if retry_after(sleep_sec):
                    continue
            if soft_fail:
                data = {
                    "results": [],
                    "errors": retry_errors[-5:],
                    "unresponsive_engines": [],
                }
                break
            _log_search_diagnostic(
                {
                    "search_request_id": search_request_id,
                    "results": [],
                    "degraded": True,
                    "engine_errors": retry_errors[-5:],
                    "search_dispatches": dispatches,
                },
                request,
                started,
            )
            raise HTTPException(
                status_code=502, detail=str(exc), headers={"X-Search-Request-Id": search_request_id},
            ) from exc

        # 첫 페이지에서 언어나 브리지 필터로 결과가 부족해지면 몇 페이지만 더 확인한다.
        # 페이지나 재시도가 많아지면 직접 검색과 브라우저 검색이 늦어져 대규모 실행에서
        # 결과 저장이 밀릴 수 있다.
        raw_items = list(data.get("results", []) or [])
        if _query_has_hangul:
            filtered_items, _removed_items, _removed_counts = _filter_korean_noise(
                request.query,
                raw_items,
                request.purpose,
            )
            filtered_out_items = list(_removed_items)
            filter_reason_counts = dict(_removed_counts)
        else:
            filtered_items = list(raw_items)
        pages_fetched = 1
        all_filtered_first_page = bool(raw_items) and not filtered_items

        if max_pages > 1 and (len(filtered_items) < num_results or all_filtered_first_page):
            for page_no in range(2, max_pages + 1):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    partial_timeout_reason = "searxng_page_budget_exhausted"
                    break
                page_params = dict(req_params)
                page_params["pageno"] = str(page_no)
                try:
                    page_data = _dispatch_searxng_page(
                        used_endpoint, page_params, headers, min(timeout_sec, remaining), optional_engines, attempts, dispatches,
                        health_check=health_check,
                    )
                except httpx.HTTPError as exc:
                    if isinstance(exc, httpx.TimeoutException) and time.monotonic() >= deadline:
                        partial_timeout_reason = "searxng_page_budget_exhausted"
                    status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                    if status in _RETRYABLE_SEARCH_STATUS:
                        possible_throttle = True
                        _mark_endpoint_backoff(used_endpoint, status_code=status)
                    reason = f"http:{status}" if status is not None else type(exc).__name__
                    data["errors"] = [*(data.get("errors") or []), f"page{page_no}:{reason}"]
                    if all_filtered_first_page and page_no < max_pages and status not in {403, 429}:
                        continue
                    break
                if page_data is None:
                    break
                for key in ("unresponsive_engines", "optional_unresponsive_engines", "errors"):
                    if page_data.get(key):
                        merged = list(data.get(key) or [])
                        merged.extend(entry for entry in page_data[key] if entry not in merged)
                        data[key] = merged

                page_raw_items = list(page_data.get("results", []) or [])
                if not page_raw_items:
                    if all_filtered_first_page and page_no < max_pages:
                        continue
                    break
                if _query_has_hangul:
                    page_filtered_items, _page_removed, _page_removed_counts = _filter_korean_noise(
                        request.query,
                        page_raw_items,
                        request.purpose,
                    )
                    filtered_out_items.extend(_page_removed)
                    _merge_count_map(filter_reason_counts, _page_removed_counts)
                else:
                    page_filtered_items = list(page_raw_items)
                raw_items.extend(page_raw_items)
                filtered_items.extend(page_filtered_items)
                pages_fetched = page_no
                if len(filtered_items) >= num_results:
                    break

        raw_items = _dedupe_search_items(raw_items)
        filtered_items = _dedupe_search_items(filtered_items)
        data = dict(data or {})
        data["results"] = filtered_items

        unresponsive_engines = data.get("unresponsive_engines") or []
        engine_errors = data.get("errors") or []
        degraded = bool(unresponsive_engines) or bool(engine_errors)
        empty_result = len(filtered_items) == 0

        # 로컬 인스턴스에서 저하/빈결과 감지 시 → 다음 시도부터 원격으로 전환
        if used_endpoint == local_endpoint and (degraded or (empty_result and possible_throttle)):
            _local_degraded = True
        # 다른 주소의 실패나 필터로 인한 0건을 이 주소의 제한으로 기록하지 않는다.
        if gate and gate.enabled and not raw_items and used_endpoint in throttled_endpoints:
            gate.observe_soft_throttle(used_endpoint)

        # 한국어 질의에 네이버만 사용해 결과가 없으면 보조 엔진으로 한 번 더 검색한다.
        if (
            empty_result
            and _query_has_hangul
            and attempt == 0
            and fallback_engines
            and fallback_engines != primary_engines
            and max_retries > 0
        ):
            sleep_sec = max(0.05, backoff_ms / 1000.0)
            if retry_after(sleep_sec):
                continue
            break
        if empty_result and retry_on_empty and attempt < max_retries:
            # 200 + 빈 결과가 연속될 때, 엔진 지연/차단 가능성을 고려해 짧게 재시도
            if degraded:
                possible_throttle = True
                throttled_endpoints.add(used_endpoint)
            if degraded or possible_throttle:
                sleep_sec = (backoff_ms / 1000.0) * (attempt + 1)
                if retry_after(sleep_sec):
                    continue
        break

    _unresponsive = data.get("unresponsive_engines") or []
    _engine_errors = data.get("errors") or []
    degraded = bool(_unresponsive) or bool(_engine_errors)
    optional_unresponsive = list(data.get("optional_unresponsive_engines") or [])
    searxng_skipped = not dispatches or (dispatches[-1]["status"] == "skipped" and pages_fetched == 0)
    refinement_query, character_evidence = _character_age_naver_refinement(request, dispatches)
    same_shard_character_age_recovered = False
    if not request.cse_only and refinement_query and "naver" in primary_engines.split(","):
        def supports_character_age(row):
            return bool(character_evidence.search(str(row.get("content") or "")))

        remaining = min(deadline, started + timeout_sec) - time.monotonic()
        if remaining >= 0.1 and not any(supports_character_age(row) for row in filtered_items):
            try:
                refinement_data = _dispatch_searxng_page(
                    local_endpoint, {**params, "q": refinement_query, "engines": "naver"}, headers,
                    remaining, set(), attempts, dispatches, refinement=True,
                )
            except httpx.HTTPError:
                refinement_data = None
            refinement_raw = list((refinement_data or {}).get("results") or [])
            refinement_rows, refinement_removed, refinement_reasons = _filter_korean_noise(
                request.query, refinement_raw, request.purpose,
            )
            supported = [row for row in refinement_rows if supports_character_age(row)]
            raw_items = _dedupe_search_items(raw_items + refinement_raw)
            filtered_out_items.extend(refinement_removed)
            _merge_count_map(filter_reason_counts, refinement_reasons)
            if supported:
                filtered_items = _dedupe_by_url(supported + filtered_items)
                same_shard_character_age_recovered = True
    if openserp_google_url:
        configured_timeout = _optional_env_float("MCP_OPENSERP_GOOGLE_TIMEOUT_SEC", 5, 0.1, 30)
        openserp_timeout = min(configured_timeout, min(deadline, started + timeout_sec) - time.monotonic())
        openserp_items = _dispatch_openserp_google(
            openserp_google_url, request.query, num_results, openserp_timeout, dispatches,
        )
        if deadline - time.monotonic() < 0.1 and any(
            skip["reason"] == "deadline" for skip in dispatches[-1].get("optional_skipped", [])
        ):
            partial_timeout_reason = "openserp_budget_exhausted"
        optional_unresponsive.extend(dispatches[-1].get("optional_unresponsive_engines", []))
        if openserp_items:
            openserp_filtered = openserp_items
            if _query_has_hangul:
                openserp_filtered, removed, reasons = _filter_korean_noise(
                    request.query, openserp_items, request.purpose,
                )
                filtered_out_items.extend(removed)
                _merge_count_map(filter_reason_counts, reasons)
            raw_items = _dedupe_search_items(raw_items + openserp_items)
            filtered_items = _dedupe_search_items([
                item for pair in zip_longest(filtered_items, openserp_filtered)
                for item in pair if item is not None
            ])
    headless_used = False
    headless_reason = ""
    headless_count = 0
    headless_raw_total = None
    headless_blocked = False
    headless_error = ""
    headless_errors: List[str] = []
    headless_timeout_count = 0
    browser_budget_exhausted = False
    browser_timeout = 0.0
    headless_payload = {}
    headless_diagnostics: List[Dict[str, Any]] = []
    direct_search_used = False
    direct_search_reason = ""
    direct_search_count = 0
    direct_search_held_candidates: List[Dict[str, Any]] = []
    direct_search_providers: List[str] = []
    direct_search_attempted_providers: List[str] = []
    direct_search_errors: List[str] = []

    fallback_reason = "" if request.cse_only or openserp_google_url or searxng_skipped else _headless_fallback_reason(
        request=request,
        filtered_items=filtered_items,
        raw_items=raw_items,
        filtered_out_items=filtered_out_items,
        filter_reason_counts=filter_reason_counts,
        degraded=degraded,
        possible_throttle=possible_throttle,
        num_results=num_results,
    )
    if fallback_reason:
        headless_reason = fallback_reason
        remaining = deadline - time.monotonic()
        browser_budget_exhausted = remaining <= MIN_BROWSER_BUDGET_SEC
        if browser_budget_exhausted:
            partial_timeout_reason = "browser_budget_exhausted"
    if fallback_reason and not browser_budget_exhausted:
        configured_timeout = _optional_env_float("MCP_BRIDGE_BROWSER_TIMEOUT_SEC", 45.0, 0.1, 300)
        browser_timeout = min(configured_timeout, remaining)
        headless_payload = _call_headless_search(
            request.query, num_results, request.purpose, timeout=browser_timeout, budget_limited=remaining < configured_timeout,
            search_request_id=search_request_id, run_id=request.run_id,
            origin="mcp_search", canary_bypass_cache=canary_bypass_cache,
        )
        headless_blocked = bool(headless_payload.get("blocked"))
        if gate and gate.enabled:
            from .solver_gate import observe_browser_response

            observe_browser_response(gate, headless_payload)
        headless_error = str(headless_payload.get("error") or "")
        headless_errors = list(headless_payload.get("errors") or [])
        if headless_payload.get("deadline_exceeded"):
            browser_budget_exhausted = True
            headless_timeout_count = 1
            headless_raw_total = headless_payload.get("raw_total")
            partial_timeout_reason = "browser_deadline_exceeded"
            headless_error = headless_error or "deadline_exceeded"
        elif headless_payload.get("transport_timeout"):
            headless_timeout_count = 1
            browser_budget_exhausted = time.monotonic() >= deadline
            partial_timeout_reason = "browser_transport_timeout"
        else:
            headless_raw_total = headless_payload.get("raw_total")
            headless_timeout_count = sum(bool(re.search(r"timeout|timed out", str(error), re.I))
                                         for error in (headless_errors or [headless_error]))
            if headless_timeout_count:
                partial_timeout_reason = "browser_provider_timeout"
        if not headless_error and headless_errors:
            headless_error = "; ".join(map(str, headless_errors))[:500]
        diagnostics = headless_payload.get("diagnostics")
        if isinstance(diagnostics, list):
            headless_diagnostics = [item for item in diagnostics if isinstance(item, dict)]
        headless_items = _normalize_headless_items(headless_payload, request.query, request.purpose)
        headless_count = len(headless_items)
        headless_used = True
        if headless_items:
            filtered_items = _dedupe_by_url(list(filtered_items or []) + headless_items)
            raw_items = _dedupe_by_url(list(raw_items or []) + headless_items)
        try:
            print(
                "[mcp-bridge] headless_google fallback: "
                f"reason={fallback_reason}, accepted={headless_count}, "
                f"blocked={headless_blocked}, error={headless_error[:120]}",
                file=sys.stderr,
                flush=True,
            )
        except Exception:
            pass

    direct_search_pre_raw_total = len(raw_items)
    direct_search_pre_accepted_total = len(filtered_items)
    direct_search_source_receipt_sha256 = ""
    if request.cse_only:
        direct_reason = ""
    elif _env_bool("MCP_DIRECT_SEARCH_EXACT_TITLE_ONLY", False):
        if _purpose_key(request.purpose) == "official_title_verify":
            direct_search_source_receipt_sha256 = _run_direct_source_binding_digest(request)
        direct_reason = _run_exact_title_direct_fallback_reason(
            request,
            filtered_items=filtered_items,
            raw_items=raw_items,
            filtered_out_items=filtered_out_items,
        )
    else:
        direct_reason = _direct_search_fallback_reason(
            filtered_items=filtered_items,
            raw_items=raw_items,
            filtered_out_items=filtered_out_items,
            filter_reason_counts=filter_reason_counts,
            degraded=degraded,
            possible_throttle=possible_throttle,
            num_results=num_results,
        )
    if direct_reason and time.monotonic() >= deadline and not partial_timeout_reason:
        partial_timeout_reason = "direct_search_budget_exhausted"
    if direct_reason and not searxng_skipped and not partial_timeout_reason:
        direct_search_reason = direct_reason
        direct_payload = _call_direct_search_fallback(request.query, num_results, request.purpose, deadline=deadline)
        direct_items = []
        for item in (direct_payload.get("results") or []):
            if not isinstance(item, dict):
                continue
            if _is_naver_original_product_id_url(str(item.get("url") or "")):
                direct_search_held_candidates.append({
                    "title": item.get("title"),
                    "url": item.get("url"),
                    "source_url_original": item.get("source_url_original") or item.get("url"),
                    "engine": item.get("engine"),
                    "official_detail_verified": False,
                    "official_detail_verification_state": "hold_pending_normal_fetch_redirect",
                })
            else:
                direct_items.append(item)
        direct_search_count = len(direct_items)
        direct_search_providers = list(direct_payload.get("providers") or [])
        direct_search_attempted_providers = list(direct_payload.get("attempted_providers") or [])
        direct_search_errors = list(direct_payload.get("errors") or [])
        direct_search_used = True
        if direct_items:
            filtered_items = _dedupe_by_url(list(filtered_items or []) + direct_items)
            raw_items = _dedupe_by_url(list(raw_items or []) + direct_items)
        try:
            print(
                "[mcp-bridge] direct_search fallback: "
                f"reason={direct_reason}, accepted={direct_search_count}, "
                f"providers={direct_search_providers}, errors={direct_search_errors[:2]}",
                file=sys.stderr,
                flush=True,
            )
        except Exception:
            pass

    if gate and gate.enabled and SOLVER_PAGE_FACTORY is not None:
        from .solver_gate import run_solver_for_route

        for route, _ in gate.blocked_routes():
            if time.monotonic() >= deadline:
                break
            run_solver_for_route(gate, route, deadline=deadline, page_factory=SOLVER_PAGE_FACTORY)

    results: List[Dict[str, Any]] = []
    # 요청한 개수만큼만 반환 (SearXNG가 더 많이 반환할 수 있음)
    for item in filtered_items[:num_results]:
        result_item = {
            "title": item.get("title"),
            "url": item.get("url"),
            "content": item.get("content"),
            "engine": item.get("engine"),
        }
        if str(item.get("engine") or "").startswith("direct_"):
            result_item.update({
                "source_url_original": item.get("source_url_original") or item.get("url"),
                "official_detail_verified": False,
                "official_detail_verification_state": "hold_pending_normal_fetch_redirect",
            })
        results.append(result_item)
    fallback_recovered = bool(
        same_shard_character_age_recovered or (headless_used and headless_count > 0)
        or (direct_search_used and direct_search_count > 0)
    )
    degraded_recovered = bool((degraded or possible_throttle) and fallback_recovered and results)
    optional_used = {name for dispatch in dispatches for name in dispatch.get("optional_used", [])}
    optional_skipped = [
        {**entry, "attempt": dispatch["attempt"], "page": dispatch["page"]}
        for dispatch in dispatches for entry in dispatch.get("optional_skipped", [])
    ]
    final_first_page = next((
        dispatch for dispatch in reversed(dispatches)
        if dispatch["provider"] == "searxng" and dispatch["page"] == 1
        and "character_age_refinement_query" not in dispatch
    ), {})
    remaining = deadline - time.monotonic()
    if remaining <= 0 and direct_search_errors and not partial_timeout_reason:
        partial_timeout_reason = "direct_search_budget_exhausted"
    payload = {
        "search_request_id": search_request_id,
        "query": request.query,
        "results": results,
        "total": len(filtered_items),
        "raw_total": len(raw_items),
        "raw_preview": _build_search_preview_items(raw_items, limit=5),
        "filtered_preview": _build_search_preview_items(filtered_out_items, limit=5),
        "lang_filtered": max(0, len(raw_items) - len(filtered_items)),
        "lang_filter_reasons": filter_reason_counts,
        "attempts": attempts,
        "retry_count": max(0, attempts - 1),
        "retry_errors": retry_errors,
        "pages_fetched": pages_fetched,
        "possible_throttle": possible_throttle,
        "degraded": (degraded or bool(partial_timeout_reason)
                     or (headless_used and _headless_degraded(headless_payload))
                     or (canary_bypass_cache and not results)),
        "partial": bool(partial_timeout_reason) or (degraded and bool(results)),
        "total_search_budget_ms": round(budget * 1000),
        "remaining_budget_ms": max(0, round(remaining * 1000)),
        "partial_timeout_reason": partial_timeout_reason,
        "browser_budget_exhausted": browser_budget_exhausted,
        "browser_timeout_ms": round(browser_timeout * 1000),
        "attempt_id": headless_payload.get("attempt_id"),
        "run_id": request.run_id,
        "deadline_exceeded": bool(headless_payload.get("deadline_exceeded")),
        "engines": ",".join(final_first_page.get("sent_engines") or []),
        "requested_language": default_language,
        "request_accept_language": headers.get("Accept-Language", ""),
        "provider_url": used_endpoint,
        "provider_candidates": endpoint_candidates,
        "unresponsive_engines": _unresponsive if isinstance(_unresponsive, list) else [],
        "optional_unresponsive_engines": optional_unresponsive,
        "optional_engines_used": sorted(optional_used),
        "optional_engines_skipped": optional_skipped,
        "search_dispatches": dispatches,
        "engine_errors": _engine_errors if isinstance(_engine_errors, list) else retry_errors[-5:],
        "headless_used": headless_used,
        "headless_reason": headless_reason,
        "headless_count": headless_count,
        "headless_raw_total": headless_raw_total,
        "headless_blocked": headless_blocked,
        "headless_error": headless_error,
        "headless_errors": headless_errors,
        "headless_timeout_count": headless_timeout_count,
        "headless_diagnostics": headless_diagnostics,
        "fallback_recovered": fallback_recovered,
        "same_shard_character_age_recovered": same_shard_character_age_recovered,
        "degraded_recovered": degraded_recovered,
        "direct_search_used": direct_search_used,
        "direct_search_binding_verified": bool(direct_search_source_receipt_sha256),
        "direct_search_source_receipt_sha256": direct_search_source_receipt_sha256,
        "direct_search_degraded_provider": direct_search_used,
        "direct_search_pre_raw_total": direct_search_pre_raw_total,
        "direct_search_pre_accepted_total": direct_search_pre_accepted_total,
        "direct_search_reason": direct_search_reason,
        "direct_search_count": direct_search_count,
        "direct_search_held_count": len(direct_search_held_candidates),
        "direct_search_held_candidates": direct_search_held_candidates[:num_results],
        "direct_search_providers": direct_search_providers,
        "direct_search_attempted_providers": direct_search_attempted_providers,
        "direct_search_errors": direct_search_errors,
    }
    if request.cse_only:
        payload["cse_only"] = True
    _log_search_diagnostic(payload, request, started)
    return payload


def _extract_domain(url: str) -> str:
    """URL에서 도메인 추출"""
    from urllib.parse import urlparse
    try:
        parsed = urlparse(url)
        return parsed.hostname or ""
    except Exception:
        return ""


def _html_to_text(html: str, max_length: int = 0) -> str:
    """HTML → 순수 텍스트 추출 (경량, 외부 의존성 없음)

    max_length=0 이면 길이 제한 없음 (전문 반환).
    """
    # script, style 태그 제거
    text = re.sub(r'<script[^>]*>.*?</script>', '', html, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r'<style[^>]*>.*?</style>', '', text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r'<nav[^>]*>.*?</nav>', '', text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r'<footer[^>]*>.*?</footer>', '', text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r'<header[^>]*>.*?</header>', '', text, flags=re.DOTALL | re.IGNORECASE)
    # 모든 HTML 태그 제거
    text = re.sub(r'<[^>]+>', ' ', text)
    # HTML 엔티티 디코딩
    import html as html_mod
    text = html_mod.unescape(text)
    # 연속 공백/개행 정리
    text = re.sub(r'\s+', ' ', text).strip()
    # 길이 제한 (max_length > 0 일 때만)
    if max_length > 0 and len(text) > max_length:
        text = text[:max_length]
    return text


# ---------------------------------------------------------------------------
# 마크다운 클리닝 — crawl4ai 반환 마크다운에서 LLM에 불필요한 요소 제거
# ---------------------------------------------------------------------------

def _clean_markdown_for_llm(md: str) -> str:
    """crawl4ai 마크다운에서 URL/이미지/네비게이션 노이즈를 제거하여 텍스트만 남긴다.

    나무위키 등 링크 밀도가 높은 페이지에서 233K→30~50K로 대폭 축소.
    LLM 컨텍스트 효율을 위해 의미 있는 텍스트만 보존한다.
    """
    if not md:
        return md
    import re as _re_cm

    # 1) 이미지 제거: ![alt](url) → (빈 문자열)
    md = _re_cm.sub(r'!\[[^\]]*\]\([^)]*\)', '', md)

    # 2) 하이퍼링크 → 텍스트만 보존: [텍스트](url) → 텍스트
    #    중첩 대괄호 처리: [[편집]](url) → [편집]
    md = _re_cm.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', md)
    # 나무위키 [[편집]](url) 잔여 처리 (2pass)
    md = _re_cm.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', md)

    # 3) 베어 URL 제거 (http/https로 시작하는 단독 URL)
    md = _re_cm.sub(r'https?://\S+', '', md)

    # 4) [편집] 같은 잔여 위키 액션 링크 텍스트 제거
    md = _re_cm.sub(r'\[편집\]', '', md)

    # 4) 빈 마크다운 헤더 제거 (# 만 남은 줄)
    md = _re_cm.sub(r'^#+\s*$', '', md, flags=_re_cm.MULTILINE)

    # 5) 연속 빈 줄 정리 (3줄 이상 → 2줄)
    md = _re_cm.sub(r'\n{3,}', '\n\n', md)

    # 6) 각 줄 앞뒤 공백 정리 + 빈 줄 최소화
    lines = md.split('\n')
    cleaned = []
    prev_empty = False
    for line in lines:
        stripped = line.strip()
        if not stripped:
            if not prev_empty:
                cleaned.append('')
            prev_empty = True
        else:
            cleaned.append(stripped)
            prev_empty = False

    return '\n'.join(cleaned).strip()


# ---------------------------------------------------------------------------
# Crawl4AI 연동 — Playwright 기반 심층 크롤링 + 마크다운 변환
# ---------------------------------------------------------------------------

_MUNPIA_FANART_DETAIL_URL = re.compile(
    r"https://www\.munpia\.com/communities/novels-fanart/posts/[0-9]+\Z"
)
_MUNPIA_OFFICIAL_DETAIL_URL = re.compile(
    r"https://www\.munpia\.com/novel/detail/[0-9]+\Z"
)
_MAX_FANART_RAW_HTML_BYTES = 2 * 1024 * 1024


def _is_munpia_official_detail_shell(url: str, info: Dict[str, Any]) -> bool:
    """문피아 작품 상세 페이지에서 본문 없이 자바스크립트 실행용 틀만 왔는지 확인한다."""
    return bool(
        _MUNPIA_OFFICIAL_DETAIL_URL.fullmatch(url)
        and str(info.get("title") or "").strip().casefold() == "novel - munpia"
        and not info.get("author")
        and info.get("content_status") in {None, "unavailable"}
    )


def _has_munpia_official_detail_content(info: Dict[str, Any]) -> bool:
    """다시 받은 페이지에서 작품 식별 정보를 읽을 수 있을 때만 결과를 채택한다."""
    return bool(
        info.get("page_type") == "novel_page"
        and info.get("content_status") == "active"
        and str(info.get("title") or "").strip()
        and str(info.get("title") or "").strip().casefold() != "novel - munpia"
        and str(info.get("author") or "").strip()
    )


def _fetch_transport_provenance(
    requested_url: str, final_url: Any, method: str, status_code: Any,
) -> Dict[str, Any]:
    """페이지 요청에 성공했을 때 확인한 최종 도착 주소를 반환한다."""
    if not isinstance(final_url, str) or not final_url.strip():
        return {}
    if method not in {"crawl4ai", "httpx"}:
        return {}
    if type(status_code) is not int or not 200 <= status_code < 300:
        return {}
    requested = urlparse(requested_url)
    final = urlparse(final_url)
    if (requested.scheme not in {"http", "https"} or not requested.netloc
            or final.scheme not in {"http", "https"} or not final.netloc):
        return {}
    return {
        "final_url": final_url,
        "fetch_transport_provenance": {
            "requested_url": requested_url,
            "final_url": final_url,
            "method": method,
            "status_code": status_code,
            "redirected": final_url != requested_url,
        },
    }


def _munpia_official_detail_transport_receipt(
    requested_url: str, final_url: Any, method: str, status_code: Any,
) -> Dict[str, Any]:
    """지정한 문피아 작품 상세 페이지 한 건의 전송 경로만 반환한다."""
    if not _MUNPIA_OFFICIAL_DETAIL_URL.fullmatch(requested_url):
        return {}
    if not isinstance(final_url, str) or final_url != requested_url:
        return {}
    if method not in {"crawl4ai", "httpx"}:
        return {}
    if type(status_code) is not int or not 200 <= status_code < 300:
        return {}
    return {"official_detail_transport_provenance": {
        "requested_url": requested_url,
        "final_url": final_url,
        "method": method,
        "status_code": status_code,
    }}


def _fanart_raw_html_receipt(
    requested_url: str, original_html: Any, final_url: Any,
    method: str, status_code: Any,
) -> Dict[str, Any]:
    """팬아트 상세 URL과 정확히 일치하는 응답에만 원본 HTML의 후보 전송 기록을 만든다."""
    if not _MUNPIA_FANART_DETAIL_URL.fullmatch(requested_url):
        return {}
    if not isinstance(final_url, str) or final_url != requested_url:
        return {}
    if type(status_code) is not int or not 200 <= status_code < 300:
        return {}
    if not isinstance(original_html, str) or not original_html:
        return {}
    try:
        encoded = original_html.encode("utf-8")
    except UnicodeEncodeError:
        return {}
    if len(encoded) > _MAX_FANART_RAW_HTML_BYTES:
        return {}
    return {
        "raw_html": original_html,
        "raw_html_sha256": hashlib.sha256(encoded).hexdigest(),
        "raw_html_provenance": {
            "requested_url": requested_url,
            "final_url": final_url,
            "method": method,
            "status_code": status_code,
        },
    }


def _fetch_log_text(message: str) -> str:
    return re.sub(r"[\x00-\x1f\x7f]+", " ", " ".join(message.splitlines()))


def _fetch_log(trace_tag: str, message: str) -> None:
    try:
        print(_fetch_log_text(f"{trace_tag} {message}"), file=sys.stderr, flush=True)
    except Exception:
        pass


def _crawl4ai_fetch(url: str, max_length: int = 0, *, trace_tag: str = "",
                    trace: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Crawl4AI 컨테이너에서 페이지 마크다운을 가져온다.

    max_length가 0이면 전문을 반환한다.

    성공하면 마크다운, 추출용 HTML, 원본 HTML, 최종 URL과 상태 정보를 사전으로 반환한다. 실패하면 None을 반환한다.
    """
    if trace is None:
        trace = {}
    crawl4ai_url = CRAWL4AI_URL.rstrip("/")

    # 자바스크립트 의존도가 높은 사이트는 텍스트 전용 모드를 끄고 더 기다린다.
    _JS_HEAVY_DOMAINS = ("novelpia.com", "kakaopage.com", "page.kakao.com", "series.naver.com", "munpia.com")
    _is_js_heavy = any(d in url for d in _JS_HEAVY_DOMAINS)

    # 광고나 웹소켓 때문에 networkidle 상태가 되지 않는 경우가 많다.
    # domcontentloaded 이후 delay_before_return_html만큼 렌더링을 기다린다.
    _delay = 5 if _is_js_heavy else 3  # JS 헤비 사이트는 5초, 일반 3초

    # ── 1) /crawl 엔드포인트 호출 ──
    payload = {
        "urls": [url],
        "browser_config": {
            "type": "BrowserConfig",
            "params": {
                "headless": True,
                "text_mode": not _is_js_heavy,  # JS 헤비 사이트는 이미지 포함 렌더링
            },
        },
        "crawler_config": {
            "type": "CrawlerRunConfig",
            "params": {
                "cache_mode": "bypass",
                "exclude_external_links": True,
                "excluded_tags": ["nav", "footer", "header", "aside", "script", "style"],
                "word_count_threshold": 5,
                "page_timeout": 60000,
                "wait_until": "domcontentloaded",
                "delay_before_return_html": _delay,
            },
        },
    }

    try:
        resp = httpx.post(
            f"{crawl4ai_url}/crawl",
            json=payload,
            timeout=90.0 if _is_js_heavy else 60.0,
        )
        trace["crawl4ai_http_status"] = getattr(resp, "status_code", None)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        trace["crawl4ai_error"] = _fetch_log_text(type(exc).__name__)
        _fetch_log(trace_tag, f"[mcp-bridge][crawl4ai] /crawl request failed: {url} → {exc!r}")
        return None

    # ── 2) 응답 파싱 ──
    # Crawl4AI /crawl 은 결과를 results[] 배열로 반환한다.
    results = data.get("results", data.get("result", [])) if isinstance(data, dict) else data
    if isinstance(results, dict):
        results = [results]
    if isinstance(results, list) and not results:
        trace["crawl4ai_error"] = "empty_results"
        _fetch_log(trace_tag, f"[mcp-bridge][crawl4ai] crawl unsuccessful: {url} → empty_results")
        return None

    def unsuccessful(reason: str) -> None:
        trace["crawl4ai_error"] = reason
        _fetch_log(trace_tag, f"[mcp-bridge][crawl4ai] crawl unsuccessful: {url} → {reason}")

    first = results[0] if isinstance(results, list) else None
    if not isinstance(first, dict) or not isinstance(first.get("success"), bool):
        return unsuccessful("malformed_crawl_result")
    if first["success"] is not True:
        error = first.get("error_message")
        return unsuccessful((_fetch_log_text(error)[:256] if isinstance(error, str) else "") or "unknown")

    # 마크다운 추출 — Crawl4AI 0.5.x+ 에서는 markdown이 dict일 수 있음
    md_field = first.get("markdown")
    if isinstance(md_field, dict):
        candidates = [md_field.get(k) for k in ("fit_markdown", "raw_markdown", "markdown_with_citations")]
    else:
        candidates = [md_field]
    candidates.append(first.get("fit_markdown"))
    # 우선순위가 낮은 필드도 추출기나 응답에 전달하기 전에 검사한다.
    html, cleaned = first.get("html"), first.get("cleaned_html")
    if any(v is not None and not isinstance(v, str) for v in (*candidates, html, cleaned)):
        return unsuccessful("malformed_crawl_result")
    markdown = next((v for v in candidates if v), None)
    if not markdown:
        return unsuccessful("empty_markdown")

    # 길이 제한 (max_length > 0 일 때만)
    if max_length > 0 and len(markdown) > max_length:
        markdown = markdown[:max_length]

    redirected = first.get("redirected_url")
    status = first.get("status_code")

    _fetch_log(trace_tag, f"[mcp-bridge][crawl4ai] success: {url}  md_len={len(markdown)}")

    return {
        "markdown": markdown,
        "html": html or cleaned or None,
        "original_html": html,
        # CrawlResult.url은 요청한 주소다. 실제 도착지는 redirected_url에서만 확인하며,
        # 값이 없으면 최종 주소를 확정하지 않는다.
        "final_url": redirected if isinstance(redirected, str) else None,
        "status_code": status if isinstance(status, int) and not isinstance(status, bool) else None,
    }


def _crawl4ai_health_ok() -> bool:
    """Crawl4AI 서비스가 살아있는지 빠르게 확인."""
    try:
        r = httpx.get(f"{CRAWL4AI_URL.rstrip('/')}/health", timeout=3.0)
        return r.status_code == 200
    except Exception:
        return False


def _extract_namu_wiki_info(html: str) -> Dict[str, Any]:
    """나무위키 페이지에서 작품 정보를 구조적으로 추출 (강화버전)"""
    info: Dict[str, Any] = {}
    info["page_type"] = "wiki"

    # 제목 추출 (h1.title 또는 document-title)
    title_match = re.search(r'<title>([^<]+)</title>', html, re.IGNORECASE)
    if title_match:
        raw_title = title_match.group(1)
        # " - 나무위키" 제거
        raw_title = re.sub(r'\s*[-–—]\s*나무위키\s*$', '', raw_title).strip()
        # 리비전 번호 제거: "(r173 판)" → ""
        raw_title = re.sub(r'\s*\(r\d+\s*판?\)\s*$', '', raw_title).strip()
        info["page_title"] = raw_title

    text = _html_to_text(html)  # 전문 추출 (길이 제한 없음)

    # ── 약칭 패턴 (5종으로 확대) ──
    _abbreviations: List[str] = []
    _abbrev_patterns = [
        # "약칭은 X", "약칭은 X 또는 Y"
        re.compile(r'약칭(?:은|으로)\s+([^\s,.]+(?:\s+또는\s+[^\s,.]+)*)'),
        # "줄여서 X라고", "줄여서 X로"
        re.compile(r'줄여서\s+([가-힣A-Za-z0-9]{2,10})(?:라고|로|이라)'),
        # "통칭 X", "통상 X"
        re.compile(r'(?:통칭|통상)\s+([가-힣A-Za-z0-9]{2,10})'),
        # "약칭: X" / "약칭 : X"
        re.compile(r'약칭\s*[:：]\s*([가-힣A-Za-z0-9]{2,10})'),
        # "(약칭 X)"
        re.compile(r'\(약칭\s+([가-힣A-Za-z0-9]{2,10})\)'),
    ]
    for pat in _abbrev_patterns:
        for m in pat.finditer(text[:3000]):
            for part in m.group(1).split("또는"):
                a = part.strip()
                if a and len(a) >= 2 and a not in _abbreviations:
                    _abbreviations.append(a)
    if _abbreviations:
        info["abbreviations"] = _abbreviations

    # ── 작가 패턴 (확대) ──
    _author_patterns = [
        re.compile(r"['\"]?([가-힣A-Za-z0-9_]{2,20})['\"]?\s*작가의"),
        re.compile(r'작가(?:는|명)\s+["\']?([가-힣A-Za-z0-9_]{2,20})'),
        re.compile(r'(?:글|원작)\s*[:：]?\s*["\']?([가-힣A-Za-z0-9_]{2,20})["\']?\s*(?:\||$|\n)'),
        re.compile(r'(?:저자|필자|작성자)\s*[:：]?\s*["\']?([가-힣A-Za-z0-9_]{2,20})'),
    ]
    for pat in _author_patterns:
        m = pat.search(text[:3000])
        if m:
            author_cand = m.group(1).strip()
            if author_cand and len(author_cand) >= 2 and author_cand not in (
                "작가", "작품", "소설", "웹소설", "원작", "글작가"
            ):
                info["author"] = author_cand
                break

    # ── 장르 패턴 ──
    genre_match = re.search(r'(?:장르|분류)\s*[:\s]\s*([^\n.]{3,40})', text)
    if genre_match:
        info["genre"] = genre_match.group(1).strip()

    # ── 연재 상태 ──
    for status_kw, status_val in [
        ("완결", "completed"), ("연재중", "ongoing"), ("연재 중", "ongoing"),
        ("휴재", "hiatus"), ("휴재중", "hiatus"),
    ]:
        if status_kw in text[:2000]:
            info["serialization_status"] = status_val
            break

    # ── 연재 플랫폼 ──
    for platform in ("노벨피아", "문피아", "카카오페이지", "네이버 시리즈", "조아라", "리디북스"):
        if platform in text:
            info.setdefault("platforms", []).append(platform)

    # ── 등장인물 추출 (나무위키 '등장인물' 섹션) ──
    _characters: List[str] = []
    # 패턴1: "등장인물" 섹션 이후 이름 패턴
    char_section = re.search(r'등장인물|등장\s*캐릭터|주요\s*인물', text)
    if char_section:
        char_text = text[char_section.end():char_section.end() + 1500]
        # 한국 이름 패턴: 2-4글자 한글 이름
        char_names = re.findall(
            r'(?:^|\n|\s)([가-힣]{2,4})(?:\s*[-:·]|\s*\()',
            char_text
        )
        for cn in char_names[:15]:
            cn = cn.strip()
            if cn and len(cn) >= 2 and cn not in _characters:
                # 일반 명사 제외
                if cn not in ("등장인물", "주인공", "히로인", "조연", "악역", "주요인물",
                              "보스몹", "사이드", "서브히로인"):
                    _characters.append(cn)
    if _characters:
        info["characters"] = _characters[:10]

    # ── 화수 정보 ──
    ep_match = re.search(r'(?:총\s*)?([\d,]+)\s*(?:화|회|편|장)', text[:2000])
    if ep_match:
        try:
            info["episode_count"] = int(ep_match.group(1).replace(",", ""))
        except ValueError:
            pass

    info["text_preview"] = text  # 전문 반환 (길이 제한 제거)
    return info


def _mine_novel_title_from_community(text: str) -> Optional[str]:
    """커뮤니티 게시글 본문에서 실제 소설 제목을 채굴한다.

    패턴 예시:
      - "망겜의 성기사 읽고 있는데"
      - "〇〇이라는 소설 추천"
      - "〇〇 연재중인데"
      - "[〇〇] 감상"
    """
    if not text:
        return None

    _patterns = [
        # "〇〇 읽고 있는데 / 읽었는데 / 읽는중"
        re.compile(
            r'["\']?([가-힣A-Za-z0-9][가-힣A-Za-z0-9\s]{2,30}?)["\']?\s*'
            r'(?:읽고\s*있|읽었|읽는\s*중|정주행|보고\s*있|봤는데)',
        ),
        # "〇〇이라는/라는 소설/작품"
        re.compile(
            r'["\']?([가-힣A-Za-z0-9][가-힣A-Za-z0-9\s]{2,30}?)["\']?\s*'
            r'(?:이라는|라는)\s*(?:소설|작품|웹소설)',
        ),
        # "〇〇 추천 / 〇〇 소설 추천"
        re.compile(
            r'["\']?([가-힣A-Za-z0-9][가-힣A-Za-z0-9\s]{2,30}?)["\']?\s*'
            r'(?:소설\s*)?(?:추천합니다|추천드|추천함|강추)',
        ),
        # "〇〇 연재중 / 완결"
        re.compile(
            r'["\']?([가-힣A-Za-z0-9][가-힣A-Za-z0-9\s]{2,30}?)["\']?\s*'
            r'(?:연재중|연재\s*중|완결|휴재)',
        ),
        # "[〇〇] 또는 <〇〇> 형태"
        re.compile(
            r'[\[<「『]([가-힣A-Za-z0-9][가-힣A-Za-z0-9\s]{2,30}?)[\]>」』]',
        ),
    ]

    # 텍스트 상위 1500자에서 탐색
    search_text = text[:1500]
    _GENERIC = {
        "이", "그", "저", "이거", "그거", "저거", "뭐", "어떤", "무슨",
        "이건", "그건", "요즘", "최근", "다른", "비슷한", "같은",
    }
    for pat in _patterns:
        m = pat.search(search_text)
        if m:
            candidate = m.group(1).strip()
            # 일반어/대명사 필터
            if candidate and len(candidate) >= 3 and candidate not in _GENERIC:
                return candidate
    return None


def _classify_platform_page_type(url: str, html: str) -> str:
    """플랫폼 URL + HTML 구조로 페이지 유형을 분류한다.

    Returns:
        "novel_page"      - 작품 메인/뷰어 페이지 (제목·작가 신뢰 가능)
        "community_post"  - 독자 커뮤니티/게시판 글 (제목은 게시글 제목, 소설 제목 아님)
        "search_page"     - 검색 결과 페이지
        "unknown"         - 분류 불가
    """
    url_lower = (url or "").lower()

    # ── 문피아 커뮤니티 (독자마당 / 자유게시판) ──
    if "square.munpia.com" in url_lower:
        return "community_post"
    if re.search(r"munpia\.com/(?:board|community|forum|square|free)", url_lower):
        return "community_post"

    # ── 노벨피아 커뮤니티 ──
    if re.search(r"novelpia\.com/(?:freeboard|forum|community|board|arena)", url_lower):
        return "community_post"
    # 노벨피아 뷰어 = 작품 페이지
    if re.search(r"novelpia\.com/(?:novel|viewer)", url_lower):
        return "novel_page"

    # ── 문피아 소설 페이지 ──
    if re.search(r"munpia\.com/(?:novel|book|page)", url_lower):
        return "novel_page"

    # ── 카카오/네이버/조아라/리디 ──
    if re.search(r"(?:kakaopage|page\.kakao|series\.naver|joara|ridibooks)\.com", url_lower):
        return "novel_page"

    # ── HTML 기반 보조 판정 (URL로 구분 불가 시) ──
    if html:
        html_lower = html[:5000].lower()
        # 커뮤니티 시그널: 댓글 입력란, 게시판 네비게이션 등
        _community_signals = (
            "글쓰기", "댓글 작성", "게시판", "추천하기", "비추천",
            "comment-write", "reply-form", "board-list",
        )
        _novel_signals = (
            "연재중", "작가:", "총 화", "이어보기", "첫화보기",
            "novel-info", "author-name", "episode-list",
        )
        community_score = sum(1 for s in _community_signals if s in html_lower)
        novel_score = sum(1 for s in _novel_signals if s in html_lower)
        if community_score >= 2 and community_score > novel_score:
            return "community_post"
        if novel_score >= 2 and novel_score > community_score:
            return "novel_page"

    return "unknown"


def _is_munpia_canvas_viewer(url: str, html: str) -> bool:
    parsed = urlparse(url)
    if (
        (parsed.hostname or "").lower() not in {"munpia.com", "www.munpia.com"}
        or not re.fullmatch(r"/novel/viewer/\d+/\d+/?", parsed.path)
        or "_scrollCanvas_" not in (html or "")
    ):
        return False
    # 본문이 HTML이어도 화면 배치에 캔버스를 쓸 수 있다. 댓글·추천 영역 밖에
    # 보이는 본문 후보가 있을 때만 캔버스 검사를 해제한다.
    class _HtmlEpisodeBodyProbe(HTMLParser):
        _void_tags = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}

        def __init__(self) -> None:
            super().__init__()
            self.stack: List[tuple[str, str]] = []
            self.has_body = False

        def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
            if tag not in self._void_tags:
                values = dict(attrs)
                marker = f"{values.get('id') or ''} {values.get('class') or ''}".lower()
                self.stack.append((tag, marker))

        def handle_endtag(self, tag: str) -> None:
            for index in range(len(self.stack) - 1, -1, -1):
                if self.stack[index][0] == tag:
                    del self.stack[index:]
                    break

        def handle_data(self, data: str) -> None:
            if not data.strip() or any(tag in {"script", "style", "template"} for tag, _ in self.stack):
                return
            markers = [marker for _, marker in self.stack]
            if any(
                any(token in marker for token in (
                    "_comment", "_recommend", "_endpage", "_footer", "_toolbar", "_sidebar", "_tutorial",
                ))
                for marker in markers
            ):
                return
            explicit_body = any(
                re.search(r"(?:chapter|episode|novel|story|reader)[-_ ]?(?:body|content|text)", marker)
                for marker in markers
            )
            in_viewer_section = any(
                "_viewersec" in marker or "_contentarea" in marker
                for marker in markers
            )
            in_article = any(tag == "article" for tag, _ in self.stack)
            if explicit_body or (in_article and in_viewer_section):
                self.has_body = True

    html_body_probe = _HtmlEpisodeBodyProbe()
    html_body_probe.feed(html)
    if html_body_probe.has_body:
        return False

    class _ScrollSpacerProbe(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.depth = 0
            self.spacer_count = 0
            self.canvas_count = 0
            self.has_text = False
            self.end_page_depth = 0
            self.ignored_depth = 0

        def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
            if self.ignored_depth:
                if tag in {"script", "style", "template"}:
                    self.ignored_depth += 1
                return
            if self.depth and tag in {"script", "style", "template"}:
                self.ignored_depth = 1
                return
            classes = str(dict(attrs).get("class") or "").split()
            if tag == "div" and self.depth == 0 and any(
                value.startswith("_scrollSpacer_") for value in classes
            ):
                self.depth = 1
                self.spacer_count += 1
            elif self.depth:
                if tag == "div":
                    self.depth += 1
                    if any(value.startswith("_endPageScrollWrapper_") for value in classes):
                        self.end_page_depth = self.depth
                elif tag == "canvas" and any(
                    value.startswith("_scrollCanvas_") for value in classes
                ):
                    self.canvas_count += 1

        def handle_endtag(self, tag: str) -> None:
            if self.ignored_depth:
                if tag in {"script", "style", "template"}:
                    self.ignored_depth -= 1
                return
            if tag == "div" and self.depth:
                if self.depth == self.end_page_depth:
                    self.end_page_depth = 0
                self.depth -= 1

        def handle_data(self, data: str) -> None:
            if self.depth and not self.end_page_depth and not self.ignored_depth and data.strip():
                self.has_text = True

    probe = _ScrollSpacerProbe()
    probe.feed(html)
    return probe.spacer_count == 1 and probe.canvas_count > 0 and not probe.has_text


def _sanitize_munpia_canvas_viewer_text(
    url: str, html: str, text: str, structured_info: Dict[str, Any],
) -> tuple[str, Dict[str, Any]]:
    """캔버스 뷰어의 독자 댓글이 공식 회차 근거에 섞이지 않도록 한다."""
    if not _is_munpia_canvas_viewer(url, html):
        return text, structured_info

    # 회차 본문은 캔버스에 그려진다. HTML과 마크다운에 남은 댓글, 추천,
    # 탐색 메뉴는 본문에서 제외한다.
    safe_info = {
        key: value for key, value in structured_info.items()
        if key in {"title", "page_type", "content_status", "fetch_method"}
    }
    safe_info["reader_body_extraction"] = "canvas_not_extracted"
    safe_info["reader_comments_excluded"] = True
    safe_text = f"회차 페이지 제목: {safe_info['title']}" if safe_info.get("title") else ""
    safe_info["text_preview"] = safe_text
    return safe_text, safe_info


def _munpia_detail_author_from_page(
    html: str, url: str, title: str, *, return_claims: bool = False,
) -> Any:
    """캐시의 근거를 재검증할 때도 같은 HTML 해석기를 사용한다."""
    from ..grounding.munpia_author_byline import _munpia_detail_author_from_page as read_author
    return read_author(html, url, title, return_claims=return_claims)


def _munpia_rendered_header_author(
    url: str, info: Dict[str, Any], rendered_text: str, raw_html: str,
    transport_receipt: Dict[str, Any],
) -> Optional[str]:
    """저자 정보가 빠진 경우 화면에서 작품명과 처음으로 정확히 일치하는 제목 옆만 확인한다."""
    provenance = transport_receipt.get("official_detail_transport_provenance")
    if not isinstance(provenance, dict) or provenance.get("method") != "crawl4ai":
        return None
    if not _MUNPIA_OFFICIAL_DETAIL_URL.fullmatch(url):
        return None
    if (provenance.get("requested_url") != url or provenance.get("final_url") != url
            or type(provenance.get("status_code")) is not int
            or not 200 <= provenance["status_code"] < 300):
        return None
    if info.get("page_type") != "novel_page" or info.get("content_status") != "active":
        return None
    if str(info.get("author") or "").strip():
        return None
    title = str(info.get("title") or "").strip()
    if not title or title.casefold() == "novel - munpia":
        return None
    # 제목에 연결된 HTML 필드가 서로 충돌하면 화면의 저자명으로 덮어쓰지 않는다.
    if raw_html and _munpia_detail_author_from_page(
        raw_html, url, title, return_claims=True,
    ):
        return None
    lines = [line.strip() for line in str(rendered_text or "").splitlines()]
    heading_at = next((i for i, line in enumerate(lines) if re.match(r"^#\s+\S", line)), None)
    if heading_at is None:
        return None
    heading = re.sub(r"^#\s+", "", lines[heading_at]).strip()
    if heading.casefold() != title.casefold():
        return None
    header = [line for line in lines[heading_at + 1:heading_at + 6] if line]
    if len(header) < 3 or header[0] != "글":
        return None
    author = header[1].strip()
    if not re.fullmatch(r"[가-힣A-Za-z0-9_·]{2,30}", author):
        return None
    if author in {"작가", "작가명", "원작", "글작가", "unknown"}:
        return None
    if not re.match(r"^(?:총\s*\d+\s*화|연재|조회수|좋아요|선호작|글자수|작품등록일)", header[2]):
        return None
    return author


def _first_published_fields(html: str, url: str, info: Dict[str, Any], text: Optional[str] = None) -> Dict[str, Any]:
    """Wave 39A: 공식 상품 상세 페이지가 밝힌 최초 연재일(작품 등록일·연재 시작일·1화 공개일).

    페이지에 내장된 JSON-LD·`__NEXT_DATA__`와 화면의 명시 라벨·1화 행에서만 읽는다. 최근 연재일·수정일·
    최신 회차 날짜는 최초 연재일로 쓰지 않는다. 읽지 못하면 빈 dict를 돌려주고 fetch 결과는 그대로다."""
    try:
        from ..hybrid_m3.catalog import canonical_official_url
        from ..hybrid_m3.metadata_gate import PUBLICATION_PARSER_VERSION, page_publication_fields

        product_url = canonical_official_url(url)
        if not product_url or not html or info.get("first_published_html_parser") == PUBLICATION_PARSER_VERSION:
            return {}
        fields = {}
        if product_url.startswith("https://page.kakao.com/content/"):
            from ..hybrid_m3.metadata_gate import kakao_detail_title
            title = kakao_detail_title(html, product_url)
            if title == "":
                fields.update(kakao_head_conflict=True, title="")
            elif title:
                fields["title"] = title
        if not fields.get("kakao_head_conflict"):
            fields.update(page_publication_fields(product_url, html_text=html))
        # 지정한 HTML 영역을 모두 읽었으면 이전 추출기가 제공한 날짜보다 우선한다.
        for key in ("first_published_at", "first_published_source", "first_episode_published_at", "first_episode_published_source"):
            if key in info and key not in fields:
                fields[key] = ""
        return {**fields, "first_published_html_parser": PUBLICATION_PARSER_VERSION}
    except Exception:
        return {}


class _NovelpiaEpisodeList(HTMLParser):
    """화면의 회차 표를 읽는다. data-episode-no는 내부 ID이므로 회차 순번으로 쓰지 않는다."""

    def __init__(self, gate):
        super().__init__()
        self.gate = gate
        self.stack = []
        self.lists = self.tables = 0
        self.anchors = set()
        self.scripts = []
        self.rows = []
        self.row = None
        self.title_depth = None
        self.hidden_depth = None

    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        ident = d.get("id")
        if len(self.stack) >= 256:
            raise ValueError("excessive nesting")
        hidden = ("hidden" in d or d.get("aria-hidden") == "true"
                  or self.gate._HIDDEN_STYLE.search(d.get("style") or "")
                  or tag in ("template", "noscript"))
        if hidden and self.hidden_depth is None and tag not in self.gate._PageDataScripts._VOID:
            self.hidden_depth = len(self.stack)
        inside = any(i == "episode_list" for _, i in self.stack)
        if ident == "episode_list":
            self.lists += 1
        if ident == "episode_table":
            if not inside or tag != "table":
                raise ValueError("unowned table")
            self.tables += 1
        if inside or ident == "episode_list":
            if len(d) != len(attrs):
                raise ValueError("duplicate attributes")
            onclick = d.get("onclick") or ""
            self.anchors.update(re.findall(r"\bnovel_page_([0-9]+)\b", onclick))
        if tag == "tr" and any(i == "episode_table" for _, i in self.stack):
            key = d.get("data-episode-no") or ""
            if self.row is not None or not re.fullmatch(r"[1-9][0-9]{0,18}", key):
                raise ValueError("ambiguous episode ID")
            self.row = dict(key=key, labels=[], dates=[], title=[], bookmark=False)
        bookmark = self.row is not None and tag == "i" and ident == "bookmark_" + self.row["key"]
        if bookmark:
            if self.row["bookmark"] or not any(t == "b" for t, _ in self.stack):
                raise ValueError("ambiguous episode title")
            self.row["bookmark"] = True
            self.title_depth = max(i for i, (t, _) in enumerate(self.stack) if t == "b")
        if (ident in ("episode_list", "episode_table") or self.row is not None) and not bookmark:
            if hidden or self.hidden_depth is not None:
                raise ValueError("hidden evidence")
        if tag not in self.gate._PageDataScripts._VOID:
            self.stack.append((tag, ident))

    def handle_endtag(self, tag):
        if tag in self.gate._PageDataScripts._VOID:
            return
        if not self.stack or self.stack[-1][0] != tag:
            if any(i == "episode_list" for _, i in self.stack):
                raise ValueError("malformed episode list")
            return
        self.stack.pop()
        if self.hidden_depth == len(self.stack):
            self.hidden_depth = None
        if self.title_depth == len(self.stack):
            self.title_depth = None
        if tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None

    def handle_data(self, data):
        if not self.stack:
            return
        if self.stack[-1][0] == "script" and self.hidden_depth is None:
            self.scripts.append(data)
            return
        if self.row is None or self.hidden_depth is not None or self.stack[-1][0] == "style":
            return
        value = data.strip()
        if self.title_depth is not None:
            self.row["title"].append(data)
        elif re.fullmatch(r"EP\.(?:0|[1-9][0-9]{0,8})", value):
            self.row["labels"].append(int(value[3:]))
        elif re.match(r"EP\s*\.", value, re.I):
            raise ValueError("invalid episode label")
        if re.search(r"비공개|삭제된\s*(?:회차|작품)", value):
            raise ValueError("unavailable episode")
        for match in self.gate._ROW_DAY_RE.finditer(value):
            if not re.fullmatch(r"[0-9]{2}\.[0-9]{2}\.[0-9]{2}", value):
                raise ValueError("ambiguous episode date")
            self.row["dates"].append(self.gate._row_day(match))

    def first_episode(self, number):
        if (self.lists != 1 or self.tables != 1 or self.anchors != {number}
                or any(i == "episode_list" for _, i in self.stack)):
            return None
        functions = [m[1] for script in self.scripts for m in re.finditer(
            r"(?m)^[ \t]*(?:async\s+)?function\s+episode_list\s*\(\s*\)\s*\{([^}]{0,600})", script)]
        if len(functions) != 1:
            return None
        body = functions[0]
        owners = re.findall(r"""(?<!\w)["']?novel_no["']?\s*:\s*["']?([0-9]+)["']?\s*(?=,|$)""", body)
        if owners != [number] or re.search(r"""sort["']?\s*[:=]\s*["']?(?:UP|DESC)\b""", body, re.I):
            return None
        first = None
        previous = None
        last_day, last_id = "", 0
        for index, row in enumerate(self.rows):
            if len(row["dates"]) != 1:
                return None
            day, key = row["dates"][0], int(row["key"])
            if not day or day < last_day or key <= last_id:
                return None
            last_day, last_id = day, key
            # 뒤에 오는 공지는 날짜와 ID 순서만 확인하고 회차 순번은 매기지 않는다.
            if index >= 2 and not row["labels"]:
                continue
            if len(row["labels"]) != 1:
                return None
            ordinal = row["labels"][0]
            if ((previous is None and ordinal not in (0, 1))
                    or (previous is not None and ordinal != previous + 1)):
                return None
            if ordinal == 1:
                first = ("".join(row["title"]).strip(), day)
            previous = ordinal
        return first


_EP1_TITLE_LIMIT = 250
_EP1_SEP = r"(?:[.:]|[-–—](?=\s|$))"
_EP1_LEAD = re.compile(rf"0{{0,3}}([0-9]{{1,4}})\s*(?:{_EP1_SEP}\s*(?=[가-힣A-Za-z]|$))")
_EP1_PART = re.compile(r"[(\[（]\s*([0-9]{1,3})\s*[)\]）]\s*$")
_EP1_LATER_PART = re.compile(r"[(\[（]\s*(?:중|하|후|후편|하편|중편)\s*[)\]）]\s*$|(?<![0-9])(?!0*1\s*$)[0-9]{1,4}\s*$")


def _ep1_lead(title):
    m = _EP1_LEAD.match(title.strip())
    return (int(m[1]), title.strip()[m.end():].strip()) if m else (None, title.strip())


def _ep1_part(title):
    m = _EP1_PART.search(title)
    return int(m[1]) if m else None


def _ep1_numbered_first_title(rows, gate):
    """R1. EP.1 제목의 '1.'이 EP 순번과 같은 말일 때만 '1화'로 바꾼다. 앞뒤 회차가 어긋나면 None."""
    titles = {r["labels"][0]: "".join(r["title"]).strip() for r in rows if len(r["labels"]) == 1}
    if 1 not in titles or 2 not in titles or any(len(titles.get(i, "")) > _EP1_TITLE_LIMIT for i in (0, 1, 2)):
        return None
    number, rest = _ep1_lead(titles[1])
    if number != 1 or _ep1_part(rest) not in (None, 1) or _EP1_LATER_PART.search(rest):
        return None
    if 0 in titles and (_ep1_lead(titles[0])[0] not in (None, 0)
                        or any(int(n) for n in gate._episode_ordinals(titles[0])) or _ep1_part(titles[0])):
        return None
    after, after_rest = _ep1_lead(titles[2])
    if not (after == 2 or (after == 1 and _ep1_part(rest) == 1 and _ep1_part(after_rest) == 2)):
        return None
    return f"1화 {rest}".strip()


def _novelpia_first_episode_fields(raw_html, url, final_url):
    """추가 요청 없이 해당 작품의 표시 행 하나를 정규화하고 제목 제외 조건을 모두 유지한다."""
    from html import escape
    from ..hybrid_m3 import metadata_gate as gate

    if (not isinstance(url, str) or url != final_url or not isinstance(raw_html, str)
            or len(raw_html) > 3_000_000
            or not (match := re.fullmatch(r"https://novelpia\.com/novel/([0-9]+)", url))):
        return {}
    number = match[1]
    try:
        parser = _NovelpiaEpisodeList(gate)
        parser.feed(raw_html)
        parser.close()
        first = parser.first_episode(number)
        if not first or not first[0] or len(first[0]) > _EP1_TITLE_LIMIT:
            return {}
        title, day = first
        for version in ("novelpia_rendered_ep1_v1", "novelpia_rendered_ep1_v2"):
            if version.endswith("_v2"):
                title = _ep1_numbered_first_title(parser.rows, gate)
                if not title:
                    return {}
            fragment = (f'<ul class="episode-list" data-novel-no="{number}"><li data-episode-no="1">'
                        f'EP.1 {escape(title)} <span>{day}</span></li></ul>')
            fields = gate.page_publication_fields(url, html_text=fragment)
            if fields.get("first_episode_published_at"):
                if (fields.get("first_episode_published_source") == "owned_first_episode_row"
                        and fields["first_episode_published_at"] == day):
                    return {**fields, "first_episode_evidence": version}
                return {}
    except (ValueError, AssertionError, RecursionError):
        pass
    return {}


def _munpia_first_episode_fields(raw_html, url, final_url, info):
    """반복 횟수가 하나인 제목은 해당 작품의 등록일에만 다시 확인한다."""
    from html import escape
    from ..hybrid_m3 import metadata_gate as gate

    if (not isinstance(url, str) or url != final_url or not isinstance(raw_html, str) or len(raw_html) > 3_000_000
            or not (match := re.fullmatch(r"https://www\.munpia\.com/novel/detail/([0-9]+)", url))
            or info.get("first_episode_published_at")
            or info.get("first_published_source") != "page_label:작품등록일"):
        return {}
    try:
        parser = gate._PageDataScripts(url)
        parser.feed(raw_html)
        parser.close()
        rows = parser.episode_rows[:2]
        if len(rows) != 2 or any(set(row[2] or ()) != {str(i)} for i, row in enumerate(rows, 1)):
            return {}
        line = rows[0][1]
        date = gate._ROW_DAY_RE.search(line)
        if not date:
            return {}
        title, hits = re.subn(r"(?<![0-9])[0-9]{1,4}\s*회차", "회차", line[:date.start()])
        line = title + line[date.start():]
        if hits != 1:
            return {}
        fragment = (f'<ul class="episode-list" data-novel-no="{match[1]}">'
                    f'<li data-episode-no="1">{escape(line)}</li></ul>')
        fields = gate.page_publication_fields(url, html_text=fragment)
        if (fields.get("first_episode_published_source") == "owned_first_episode_row"
                and fields.get("first_episode_published_at") == info.get("first_published_at")):
            return {**fields, "first_episode_evidence": "munpia_ep1_loop_title_v1"}
    except (ValueError, AssertionError, RecursionError):
        pass
    return {}


SERIES_VOLUME_LIST_TIMEOUT_SEC = 3.0
SERIES_VOLUME_LIST_MAX_BYTES = 256 * 1024
SERIES_VOLUME_LIST_MAX_IN_FLIGHT = 4
_SERIES_SLOTS = threading.BoundedSemaphore(SERIES_VOLUME_LIST_MAX_IN_FLIGHT)
_SERIES_DETAIL_URL = re.compile(r"https://series\.naver\.com/novel/detail\.series\?productNo=(\d+)\Z")


# JSON 토큰 하나를 해석하다 멈춰도 종료할 수 있도록 동기 디코더를 분리한다.
# 내부 파이프 형식은 격리된 인터프리터에서만 만들며 HTTP 응답에서 직접 받지 않는다.
_SERIES_JSON_DECODER = """
import json, marshal, sys
def unique(pairs):
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise ValueError("duplicate key")
    return obj
marshal.dump(json.load(sys.stdin.buffer, object_pairs_hook=unique), sys.stdout.buffer)
"""


def _decode_series_body(body, deadline):
    remaining = deadline - time.monotonic() - 0.18
    if remaining <= 0:
        raise TimeoutError
    # 제한 시간이 지나면 run()이 디코더를 종료하고 회수한다. 프로젝트 모듈, 셸, 파일은 쓰지 않는다.
    parsed = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", _SERIES_JSON_DECODER],
        input=bytes(body), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=True, timeout=remaining,
    )
    if time.monotonic() >= deadline:
        raise TimeoutError
    return marshal.loads(parsed.stdout)


async def _read_series_volume(product_url, number, title, deadline, detail_html):
    from ..hybrid_m3.metadata_gate import page_publication_fields

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Encoding": "identity",
        "Accept-Language": "ko-KR,ko;q=0.9",
        "Referer": product_url,
        "X-Requested-With": "XMLHttpRequest",
    }
    async with httpx.AsyncClient() as client:
        async with client.stream(
            "GET", "https://series.naver.com/novel/volumeList.series",
            params={"productNo": number, "sortOrder": "ASC"}, headers=headers,
            timeout=SERIES_VOLUME_LIST_TIMEOUT_SEC, follow_redirects=False,
        ) as response:
            if (response.status_code != 200 or "json" not in response.headers.get("content-type", "").lower()
                    or response.headers.get("content-encoding", "identity").lower() != "identity"
                    or int(response.headers.get("content-length", 0)) > SERIES_VOLUME_LIST_MAX_BYTES):
                return {}
            body = bytearray()
            async for chunk in response.aiter_raw():
                if time.monotonic() >= deadline or len(body) + len(chunk) > SERIES_VOLUME_LIST_MAX_BYTES:
                    return {}
                body.extend(chunk)
    if time.monotonic() >= deadline:
        return {}
    payload = _decode_series_body(body, deadline)
    if time.monotonic() >= deadline:
        return {}
    fields = page_publication_fields(product_url, volume_list=payload, detail_title=title,
                                     series_detail_html=detail_html)
    return fields if time.monotonic() < deadline else {}


def _series_first_volume_fields(html: str, url: str, info: Dict[str, Any]) -> Dict[str, Any]:
    """상세와 같은 상품의 회차 목록만 한 번 조회한다. 실패 시 상세 응답은 그대로 유지한다."""
    deadline = time.monotonic() + SERIES_VOLUME_LIST_TIMEOUT_SEC
    try:
        from ..hybrid_m3.catalog import canonical_official_url
        from ..hybrid_m3.metadata_gate import series_detail_title

        product_url = canonical_official_url(url)
        number = _SERIES_DETAIL_URL.fullmatch(product_url or "")
        if (not number or not html or info.get("first_episode_published_at")
                or not _env_bool("MCP_BRIDGE_SERIES_VOLUME_LIST", True)):
            return {}
        title = series_detail_title(info.get("title"))
        if not title:
            return {}
        # 연결부터 헤더·본문 수신까지 한 번에 취소하고 연결을 닫을 시간을 남긴다.
        # 동기 호출부는 DNS 종료와 잘못된 JSON 해석 등 CPU 작업 시간도 제한한다.
        result = {}

        async def read():
            remaining = deadline - time.monotonic() - 0.06
            if remaining > 0:
                return await asyncio.wait_for(
                    _read_series_volume(product_url, number[1], title, deadline, html), remaining)
            return {}

        def run():
            try:
                result.update(asyncio.run(read()))
            except Exception:
                return
            finally:
                # 호출 기한이 지나도 작업이 실제로 끝날 때까지 슬롯을 유지한다.
                _SERIES_SLOTS.release()

        worker = threading.Thread(target=run, name="series-volume-list", daemon=True)
        if not _SERIES_SLOTS.acquire(blocking=False):
            return {}
        try:
            worker.start()
        except BaseException:
            _SERIES_SLOTS.release()
            raise
        worker.join(max(0.0, deadline - time.monotonic() - 0.02))
        if worker.is_alive() or time.monotonic() >= deadline or not result.get("first_episode_published_at"):
            return {}
        if info.get("first_published_at") and info["first_published_at"] < result["first_published_at"]:
            result.pop("first_published_at")
            result.pop("first_published_source")
        return result
    except Exception:
        return {}


class _NovelCreditFields(HTMLParser):
    """화면 본문의 예문이 섞이지 않도록 저자 속성과 구조화된 스크립트에서만 읽는다."""

    def __init__(self):
        super().__init__()
        self.meta_authors = []
        self.json_scripts = []
        self.other_scripts = []
        self.script_data = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta" and any(str(attrs.get(key)).casefold() == "author" for key in ("name", "property")):
            self.meta_authors.append(attrs.get("content"))
        elif tag == "script":
            mime = str(attrs.get("type") or "").lower().split(";")[0].strip()
            self.script_data = self.json_scripts if mime in ("application/ld+json", "application/json") else self.other_scripts

    def handle_endtag(self, tag):
        if tag == "script":
            self.script_data = None

    def handle_data(self, data):
        if self.script_data is not None:
            self.script_data.append(data)


def _extract_novel_platform_info(html: str, url: str, *, trace_tag: str = "") -> Dict[str, Any]:
    """노벨피아/문피아 등 공식 플랫폼 페이지에서 정보 추출"""
    info: Dict[str, Any] = {}

    # ── page_type 분류 (커뮤니티 vs 소설 페이지) ──
    page_type = _classify_platform_page_type(url, html)
    info["page_type"] = page_type

    # <title> 태그에서 제목 추출
    title_match = re.search(r'<title>([^<]+)</title>', html, re.IGNORECASE)
    if title_match:
        raw_title = title_match.group(1).strip()
        if "series.naver.com" in url:
            from ..hybrid_m3.metadata_gate import series_detail_title
            raw_title = series_detail_title(raw_title)
        # 플랫폼 접미사 제거
        for suffix in (" - 노벨피아", " - 웹소설로 꿈꾸는 세상!", " - 문피아 웹소설", " - 문피아",
                        " | 카카오페이지"):
            if raw_title.endswith(suffix):
                raw_title = raw_title[:-len(suffix)].strip()
        # 플랫폼 접두사 제거 (예: "노벨피아 - 웹소설로 꿈꾸는 세상! - 작품명")
        for prefix in ("노벨피아 - 웹소설로 꿈꾸는 세상! - ",
                        "노벨피아 - ", "문피아 - "):
            if raw_title.startswith(prefix):
                raw_title = raw_title[len(prefix):].strip()
        info["title"] = raw_title

        # 커뮤니티 글이면 title을 page_title(게시글 제목)로 저장하고 title 제거
        if page_type == "community_post":
            info["page_title"] = raw_title
            info.pop("title", None)

    text = _html_to_text(html)  # 전문 추출 (길이 제한 없음)

    # ── Phase 34: 삭제/비공개/미존재 작품 감지 ──
    # crawl4ai로 실제 페이지를 방문했을 때, 삭제된 소설인지 콘텐츠 기반 검증
    _content_status = "active"  # 기본값: 정상
    if page_type in ("novel_page", "unknown") or not text or len(text.strip()) < 80:
        _deleted_patterns = [
            r"삭제된\s*작품", r"작품이?\s*삭제", r"해당\s*작품은?\s*삭제",
            r"존재하지\s*않는\s*(?:작품|페이지|소설)",
            r"찾을\s*수\s*없(?:습니다|는)", r"접근할\s*수\s*없",
            r"비공개\s*(?:처리|작품|된)", r"작품을?\s*비공개",
            r"서비스가?\s*종료",
            r"(?:작품|소설|페이지|콘텐츠)(?:이|가|은|는)\s*삭제\s*(?:되었습니다|됐습니다|됨)",
            r"해당\s*(?:페이지|콘텐츠)(?:를?|는?)\s*(?:찾을|존재|확인)",
            r"This\s+(?:novel|work|page)\s+(?:has been|is)\s+(?:deleted|removed)",
            r"페이지를?\s*찾을\s*수\s*없",
            r"요청하신\s*페이지",
        ]
        _check_text = (text or "")[:1500] + " " + (info.get("title") or "")
        for _dp in _deleted_patterns:
            if re.search(_dp, _check_text, re.IGNORECASE):
                _content_status = "deleted"
                break
        # 추가: 본문이 극히 짧으면(소설페이지인데 80자 미만) unavailable 의심
        if _content_status == "active" and page_type == "novel_page":
            _stripped = (text or "").strip()
            if len(_stripped) < 80 and not _is_munpia_canvas_viewer(url, html):
                _content_status = "unavailable"
    info["content_status"] = _content_status
    if _content_status != "active":
        _fetch_log(trace_tag, f"[mcp-bridge] [경고] content_status={_content_status}: {url}")

    # ── 커뮤니티 게시글이면 본문에서 실제 소설 제목 마이닝 ──
    if page_type == "community_post" and text:
        _novel_title_from_community = _mine_novel_title_from_community(text)
        if _novel_title_from_community:
            info["mined_novel_title"] = _novel_title_from_community
            _fetch_log(trace_tag, f"[mcp-bridge] community→novel title mined: "
                                  f"'{_novel_title_from_community}' from {url}")

    # 작가명 추출 (플랫폼별 표기 편차 대응)
    def _clean_author_name(name: str, source: str) -> str:
        import html as _html

        cleaned = _html.unescape(str(name or "")).strip()
        cleaned = re.sub(r"[\s\u00A0]+", " ", cleaned)
        if source in ("text_label", "script_guess"):
            cleaned = cleaned.strip(" \"'|[]()")
            cleaned = re.split(r"[|,/·•\-]", cleaned)[0].strip()
        if len(cleaned) > 30:
            return ""
        if cleaned in {"작가", "작가명", "원작", "글작가", "unknown"}:
            return ""
        # Wave 38A. 레이블 뒤의 탐색 버튼이나 문장 끝부분을 이름으로 읽지 않는다.
        from ..hybrid_m3.metadata_gate import plausible_author_name
        return plausible_author_name(cleaned, source)

    from ..grounding.munpia_author_byline import is_legacy_munpia_author_detail, is_munpia_author_detail, byline_evidence
    legacy_munpia_author_detail = is_legacy_munpia_author_detail(url)
    if is_munpia_author_detail(url):
        author_proof = byline_evidence(url, str(info.get("title") or ""), html, kind="html")
        if author_proof is not None:
            info["author_byline"] = author_proof
            if author_proof["status"] == "VERIFIED":
                info["author"] = author_proof["name"]
                info["author_source"] = "official_card"
    munpia_detail = bool(_MUNPIA_OFFICIAL_DETAIL_URL.fullmatch(url)) or legacy_munpia_author_detail
    if munpia_detail and page_type == "novel_page":
        author = _munpia_detail_author_from_page(html, url, str(info.get("title") or ""))
        if author:
            info["author"] = author
            info["author_source"] = "official_card"

    # 1) 텍스트 기반 패턴
    text_patterns = [
        r"(?<![가-힣A-Za-z0-9])(?:작가명|작가|글작가|원작)(?:\s*[:：]\s*|\s+)[\"']?([가-힣A-Za-z0-9_]{2,30})",
        r"[\"']?([가-힣A-Za-z0-9_]{2,30})[\"']?\s*(?:작가의|작가님의)",
    ]
    # 2) HTML 메타/JSON-LD 기반 패턴
    json_patterns = [
        r'"authorName"\s*:\s*"([^"]{1,60})"',
        r'"author"\s*:\s*\{[^{}]{0,300}?"name"\s*:\s*"([^"]{1,60})"',
        r'"writer"\s*:\s*"([^"]{1,60})"',
    ]
    if not munpia_detail:
        fields = _NovelCreditFields()
        try:
            fields.feed(html)
            fields.close()
        except (AssertionError, ValueError):
            # 마크업이 잘못됐어도 화면에 표시된 저자명은 읽을 수 있다.
            fields = _NovelCreditFields()
        from_json = (m[1] for data in fields.json_scripts for pat in json_patterns for m in re.finditer(pat, data))
        from_script = (m[1] for data in fields.other_scripts for pat in json_patterns for m in re.finditer(pat, data))
        from_text = (m[1] for pat in text_patterns for m in re.finditer(pat, text))
        for source, values in (("author_meta", fields.meta_authors), ("author_meta", from_json),
                               ("text_label", from_text), ("script_guess", from_script)):
            author = next((name for value in values if (name := _clean_author_name(value, source))), "")
            if author:
                info.update(author=author, author_source=source)
                break

    # 장르/태그 추출
    tags = re.findall(r'#([가-힣A-Za-z]+)', text)
    if tags:
        info["tags"] = tags[:10]

    # ── 장르 메타태그 추출 ──
    genre_meta = re.findall(
        r'(?:장르|분류|카테고리)\s*[:：]?\s*([가-힣A-Za-z/,·\s]{2,40})',
        text[:1000]
    )
    if genre_meta:
        info["genre"] = genre_meta[0].strip()

    # ── 연재 상태 추출 ──
    for status_kw, status_val in [
        ("연재중단", "hiatus"), ("연재 중단", "hiatus"), ("연재취소", "hiatus"), ("연재 취소", "hiatus"),
        ("완결", "completed"), ("연재중", "ongoing"), ("연재 중", "ongoing"),
        ("휴재", "hiatus"),
    ]:
        if status_kw in text[:1500]:
            info["serialization_status"] = status_val
            break

    # ── 화수/편수 추출 ──
    ep_match = re.search(r'(?:총\s*)?([\d,]+)\s*(?:화|회|편|장)', text[:1500])
    if ep_match:
        try:
            info["episode_count"] = int(ep_match.group(1).replace(",", ""))
        except ValueError:
            pass

    # ── HTML에서 JSON-LD 장르/태그 추가 추출 ──
    for m in re.finditer(r'"genre"\s*:\s*"([^"]{2,40})"', html[:5000], re.IGNORECASE):
        if "genre" not in info:
            info["genre"] = m.group(1).strip()
    for m in re.finditer(r'"keywords"\s*:\s*"([^"]{2,100})"', html[:5000], re.IGNORECASE):
        kw_list = [k.strip() for k in m.group(1).split(",") if k.strip()]
        info.setdefault("tags", []).extend(kw_list[:10])
        break

    info.update(_first_published_fields(html, url, info, text))

    info["text_preview"] = text  # 전문 반환 (길이 제한 제거)
    return info


def _searxng_site_fallback(url: str, domain: str, max_length: int, *, trace_tag: str = "") -> Optional[Dict[str, Any]]:
    """직접 fetch 실패 시 SearXNG site: 검색으로 대체 콘텐츠를 획득한다.

    검색엔진(Google/Bing 등)이 이미 크롤링한 내용을 SearXNG가 중계하므로,
    사이트가 봇을 차단하더라도 검색엔진 캐시에서 콘텐츠를 가져올 수 있다.
    """
    from urllib.parse import urlparse, unquote
    try:
        parsed = urlparse(url)
        # URL 경로에서 키워드 추출 (숫자 ID, 슬래시 제거 → 의미 있는 토큰)
        path_parts = [unquote(p) for p in parsed.path.strip("/").split("/") if p]
        # 쿼리 구성: "site:domain path_keyword1 path_keyword2"
        # 경로가 너무 길면 마지막 2개만 (보통 게시판/게시글 ID)
        path_keywords = " ".join(path_parts[-2:]) if len(path_parts) > 2 else " ".join(path_parts)
        query = f"site:{domain} {path_keywords}".strip()

        params = {"q": query, "format": "json", "safesearch": "0", "pageno": "1"}
        headers = {
            "User-Agent": "llm-batch/0.1 (+mcp-bridge)",
            "X-Forwarded-For": "127.0.0.1",
            "X-Real-IP": "127.0.0.1",
            "X-Forwarded-Proto": "http",
        }
        resp = httpx.get(
            f"{SEARCHXNG_URL.rstrip('/')}/search",
            params=params, headers=headers, timeout=15.0,
        )
        resp.raise_for_status()
        results = resp.json().get("results", [])
        if not results:
            return None

        # 원본 URL과 가장 가까운 결과를 우선 선택
        best = results[0]
        for r in results[:5]:
            if r.get("url", "").rstrip("/") == url.rstrip("/"):
                best = r
                break

        # 여러 검색 결과의 content를 합쳐서 최대한 정보를 확보
        combined_texts: List[str] = []
        for r in results[:5]:
            c = (r.get("content") or "").strip()
            if c and c not in combined_texts:
                combined_texts.append(c)
        fallback_text = " | ".join(combined_texts)
        # searxng fallback도 길이 제한 없이 전문 반환
        # (max_length > 0 일 때만 잘라줌)
        if max_length > 0 and len(fallback_text) > max_length:
            fallback_text = fallback_text[:max_length]

        structured_info: Dict[str, Any] = {}
        if best.get("title"):
            structured_info["title"] = best["title"]
        structured_info["fallback_source"] = "searxng_site_search"
        structured_info["fallback_query"] = query
        structured_info["fallback_result_count"] = len(results)

        return {
            "url": url,
            "domain": domain,
            "text": fallback_text,
            "structured_info": structured_info,
            "fallback": True,
        }
    except Exception as exc:
        _fetch_log(trace_tag, f"[mcp-bridge] searxng fallback also failed: {url} → {exc!r}")
        return None


@app.post("/mcp/fetch")
def mcp_fetch(request: FetchRequest, http_request: Request = None) -> Dict[str, Any]:
    headers = http_request.headers if http_request is not None else {}
    run_id = fetch_trace_id(request.run_id) or fetch_trace_id(headers.get("X-Trace-Run-Id"))
    post_id = fetch_trace_id(request.post_id) or fetch_trace_id(headers.get("X-Trace-Post-Id"))
    request_id = (fetch_trace_id(request.request_id) or fetch_trace_id(headers.get("X-Trace-Request-Id"))
                  or f"bridge-{uuid.uuid4().hex[:12]}")
    trace_tag = f"run_id={run_id or '-'} post_id={post_id or '-'} request_id={request_id}"
    trace = dict(request_id=request_id, run_id=run_id or None, post_id=post_id or None,
                 crawl4ai_attempted=False, crawl4ai_ok=False, crawl4ai_http_status=None,
                 crawl4ai_error=None, fallback_used=False, final_fetch_method=None)
    _fetch_log(trace_tag, f"[mcp-bridge][fetch] start: {request.url}")
    try:
        result = _fetch_page(request, trace_tag, trace)
    except HTTPException as exc:
        _fetch_log(trace_tag, f"[mcp-bridge][fetch] failed: status={exc.status_code}")
        if http_request is None:
            raise
        return JSONResponse(status_code=exc.status_code, headers=exc.headers,
                            content={"detail": exc.detail, "fetch_trace": trace})
    method = result["structured_info"].get("fetch_method") if not result.get("fallback") else "searxng"
    trace["final_fetch_method"] = method
    _fetch_log(trace_tag, f"[mcp-bridge][fetch] success: final_fetch_method={method}")
    return {**result, "fetch_trace": trace}


def _fetch_page(request: FetchRequest, trace_tag: str, trace: Dict[str, Any]) -> Dict[str, Any]:
    """URL의 웹 페이지를 가져와서 텍스트를 추출하여 반환한다.

    크롤링 우선 순위:
      1) Crawl4AI (Playwright 기반 심층 크롤링 + 마크다운 변환)
      2) httpx 직접 fetch + regex 텍스트 추출  (Crawl4AI 다운 시)
      3) SearXNG site: 검색 fallback       (위 모두 실패 시)

    웹소설 관련 공식/커뮤니티 도메인만 허용하여 악용 방지.
    나무위키, 노벨피아, 문피아 등의 페이지에서 작품 정보를 구조적으로 추출.
    """
    url = request.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="url is required")

    # 도메인 허용 체크
    domain = _extract_domain(url)
    is_allowed = any(domain == d or domain.endswith("." + d) for d in _ALLOWED_FETCH_DOMAINS)
    # tistory 서브도메인 허용 (xxx.tistory.com)
    if not is_allowed and domain and domain.endswith(".tistory.com"):
        is_allowed = True
    if not is_allowed:
        # 허용 도메인이 아니어도 SearXNG 캐시 기반 fallback은 시도한다.
        trace["fallback_used"] = True
        _fetch_log(trace_tag, "[mcp-bridge][fetch] searxng_fallback: restricted_domain")
        fallback_result = _searxng_site_fallback(url, domain, request.max_length, trace_tag=trace_tag)
        if fallback_result is not None:
            fallback_result["restricted_domain"] = True
            fallback_result["direct_fetch_error"] = "domain_not_allowed"
            _fetch_log(trace_tag, f"[mcp-bridge] restricted domain fallback success: {url}")
            return fallback_result
        raise HTTPException(
            status_code=403,
            detail=f"Domain '{domain}' is not in the allowed list for fetching",
        )

    # ── 1단계: Crawl4AI 심층 크롤링 시도 ──
    trace["crawl4ai_attempted"] = True
    crawl4ai_result = _crawl4ai_fetch(url, trace_tag=trace_tag, trace=trace)
    trace["crawl4ai_ok"] = crawl4ai_result is not None
    crawl4ai_shell_result: Optional[Dict[str, Any]] = None
    if crawl4ai_result is not None:
        markdown_text = crawl4ai_result["markdown"]
        raw_html = crawl4ai_result.get("html")

        # 구조적 정보 추출 — Crawl4AI가 반환한 HTML이 있으면 기존 추출기를 재활용
        structured_info: Dict[str, Any] = {}
        if raw_html:
            if "namu.wiki" in domain:
                structured_info = _extract_namu_wiki_info(raw_html)
            elif any(p in domain for p in ("novelpia", "munpia", "kakaopage", "series.naver", "joara")):
                structured_info = _extract_novel_platform_info(raw_html, url, trace_tag=trace_tag)
            elif domain == "page.kakao.com":
                structured_info["page_type"] = "unknown"  # 제목은 아래에서 지정한 head 영역만 읽어 결정한다.
            else:
                title_match = re.search(r'<title>([^<]+)</title>', raw_html, re.IGNORECASE)
                if title_match:
                    structured_info["title"] = title_match.group(1).strip()
                # 커뮤니티 도메인이면 page_type 설정
                _community_domains = ("dcinside", "fmkorea", "ruliweb", "arca.live", "teamblind")
                if any(cd in domain for cd in _community_domains):
                    structured_info["page_type"] = "community_post"
                    # 커뮤니티 본문에서 소설 제목 마이닝
                    _comm_text = _html_to_text(raw_html)  # 전문 추출
                    _mined = _mine_novel_title_from_community(_comm_text)
                    if _mined:
                        structured_info["mined_novel_title"] = _mined
                elif any(bd in domain for bd in ("tistory", "blog.naver", "brunch")):
                    structured_info["page_type"] = "blog"
                else:
                    structured_info["page_type"] = "unknown"
            # Wave 39A: 위 분기에 들지 않는 공식 상세(카카오페이지·리디)도 최초 연재일만은 같은 규칙으로 읽는다.
            structured_info.update(_first_published_fields(raw_html, url, structured_info))
            structured_info.update(_series_first_volume_fields(raw_html, url, structured_info))
            if domain == "www.munpia.com" and crawl4ai_result.get("status_code") in (None, 200):
                structured_info.update(_munpia_first_episode_fields(
                    raw_html, url, crawl4ai_result.get("final_url"), structured_info))
            if (domain == "novelpia.com" and structured_info.get("content_status") == "active"
                    and crawl4ai_result.get("status_code") in (None, 200)
                    and not structured_info.get("first_episode_published_at")):
                ep1 = _novelpia_first_episode_fields(raw_html, url, crawl4ai_result.get("final_url"))
                if structured_info.get("first_published_at"):
                    ep1 = {k: v for k, v in ep1.items() if k.startswith("first_episode_")}
                structured_info.update(ep1)
        else:
            # HTML 없으면 마크다운 첫 줄에서 제목 추출 시도
            first_line = (markdown_text.split("\n", 1)[0] or "").strip().lstrip("# ").strip()
            if first_line:
                structured_info["title"] = first_line

        structured_info["fetch_method"] = "crawl4ai"

        # 최종 텍스트 — 마크다운 클리닝 후 반환 (URL/이미지 노이즈 제거)
        final_text = _clean_markdown_for_llm(markdown_text)
        final_text, structured_info = _sanitize_munpia_canvas_viewer_text(
            url, raw_html or "", final_text, structured_info,
        )
        transport_receipt = _munpia_official_detail_transport_receipt(
            url, crawl4ai_result.get("final_url"), "crawl4ai",
            crawl4ai_result.get("status_code"),
        )
        if not structured_info.get("author"):
            rendered_author = _munpia_rendered_header_author(
                url, structured_info, final_text, raw_html or "", transport_receipt,
            )
            if rendered_author:
                structured_info["author"] = rendered_author
                structured_info["author_source"] = "official_card"

        crawl_result = {
            "url": url,
            "domain": domain,
            "text": final_text,
            "structured_info": structured_info,
            **_fetch_transport_provenance(
                url, crawl4ai_result.get("final_url"), "crawl4ai",
                crawl4ai_result.get("status_code"),
            ),
            **_fanart_raw_html_receipt(
                url, crawl4ai_result.get("original_html"),
                crawl4ai_result.get("final_url"), "crawl4ai",
                crawl4ai_result.get("status_code"),
            ),
            **transport_receipt,
        }
        if _is_munpia_official_detail_shell(url, structured_info):
            crawl4ai_shell_result = crawl_result
        else:
            return crawl_result

    # ── 2단계: httpx 직접 fetch (기존 경량 경로) ──
    trace["fallback_used"] = True
    _fetch_log(trace_tag, f"[mcp-bridge][fetch] direct_httpx_fallback: {url}")
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
    }

    fetch_error: Optional[str] = None
    html: Optional[str] = None
    direct_response: Optional[httpx.Response] = None

    try:
        response = httpx.get(url, headers=headers, timeout=15.0, follow_redirects=True)
        response.raise_for_status()
        content_type = response.headers.get("content-type", "")
        if "text/html" in content_type or "application/xhtml" in content_type:
            html = response.text
            direct_response = response
        else:
            fetch_error = f"Not HTML content: {content_type}"
    except httpx.HTTPError as exc:
        fetch_error = str(exc)
        _fetch_log(trace_tag, f"[mcp-bridge] direct fetch failed, trying searxng fallback: {url} → {exc!r}")

    # ── 3단계: 직접 fetch 실패 → SearXNG site: 검색 fallback ──
    if html is None:
        if crawl4ai_shell_result is not None:
            return crawl4ai_shell_result
        _fetch_log(trace_tag, f"[mcp-bridge][fetch] searxng_fallback: {url}")
        fallback_result = _searxng_site_fallback(url, domain, request.max_length, trace_tag=trace_tag)
        if fallback_result is not None:
            fallback_result["direct_fetch_error"] = fetch_error
            return fallback_result
        raise HTTPException(
            status_code=502,
            detail=f"Fetch failed (crawl4ai + direct + searxng fallback): {fetch_error}",
        )

    # ── httpx 성공 → 기존 텍스트 추출 로직 ──
    structured_info_httpx: Dict[str, Any] = {}
    if "namu.wiki" in domain:
        structured_info_httpx = _extract_namu_wiki_info(html)
    elif any(p in domain for p in ("novelpia", "munpia", "kakaopage", "series.naver", "joara")):
        structured_info_httpx = _extract_novel_platform_info(html, url, trace_tag=trace_tag)
    elif domain != "page.kakao.com":
        title_match = re.search(r'<title>([^<]+)</title>', html, re.IGNORECASE)
        if title_match:
            structured_info_httpx["title"] = title_match.group(1).strip()
    structured_info_httpx.update(_first_published_fields(html, url, structured_info_httpx))
    structured_info_httpx.update(_series_first_volume_fields(html, url, structured_info_httpx))

    if _is_munpia_official_detail_shell(url, structured_info_httpx):
        # 문피아에서 Chrome 사용자 에이전트로 요청하면 HTTP 200이어도 빈 틀이 올 수 있다.
        # 같은 작품 주소에 httpx 기본 사용자 에이전트로 한 번만 다시 요청한다.
        retry_headers = {k: v for k, v in headers.items() if k.lower() != "user-agent"}
        try:
            retry_response = httpx.get(
                url, headers=retry_headers, timeout=15.0, follow_redirects=True,
            )
            retry_response.raise_for_status()
            retry_content_type = retry_response.headers.get("content-type", "").lower()
            if (
                str(retry_response.url) == url
                and 200 <= retry_response.status_code < 300
                and ("text/html" in retry_content_type or "application/xhtml" in retry_content_type)
            ):
                retry_info = _extract_novel_platform_info(retry_response.text, url, trace_tag=trace_tag)
                if _has_munpia_official_detail_content(retry_info):
                    html = retry_response.text
                    direct_response = retry_response
                    structured_info_httpx = retry_info
                    structured_info_httpx.update(_first_published_fields(html, url, structured_info_httpx))
        except httpx.HTTPError:
            pass

    if crawl4ai_shell_result is not None and not (
        direct_response is not None
        and str(direct_response.url) == url
        and 200 <= direct_response.status_code < 300
        and _has_munpia_official_detail_content(structured_info_httpx)
    ):
        return crawl4ai_shell_result

    if domain == "www.munpia.com" and direct_response is not None and direct_response.status_code == 200:
        structured_info_httpx.update(_munpia_first_episode_fields(
            html, url, str(direct_response.url), structured_info_httpx))
    structured_info_httpx["fetch_method"] = "httpx"

    text = _html_to_text(html)  # 전문 추출 (길이 제한 없음)
    text, structured_info_httpx = _sanitize_munpia_canvas_viewer_text(
        url, html, text, structured_info_httpx,
    )

    return {
        "url": url,
        "domain": domain,
        "text": text,
        "structured_info": structured_info_httpx,
        **_fetch_transport_provenance(
            url, str(direct_response.url) if direct_response is not None else None,
            "httpx", direct_response.status_code if direct_response is not None else None,
        ),
        **_fanart_raw_html_receipt(
            url, html, str(direct_response.url) if direct_response is not None else None,
            "httpx", direct_response.status_code if direct_response is not None else None,
        ),
        **_munpia_official_detail_transport_receipt(
            url, str(direct_response.url) if direct_response is not None else None,
            "httpx", direct_response.status_code if direct_response is not None else None,
        ),
    }


@app.get("/health")
@app.get("/healthz")
def health_check() -> Dict[str, Any]:
    """서비스가 응답하는지 빠르게 확인한다.

    expert_main은 시작할 때 샤드 40개 이상을 동시에 확인한다.
    여기서는 검색 엔진이나 크롤러를 호출하지 않는다. 연결을 포함한 준비 상태는
    /readyz 또는 /healthz/deep에서 확인한다.
    """
    return {
        "status": "ok",
        "bridge": True,
        "audit_v2": _audit_snapshot(),
        "searchxng_url": SEARCHXNG_URL,
        "headless_search_enabled": HEADLESS_SEARCH_ENABLED,
    }


def main() -> None:
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("MCP_PORT", "3333")), proxy_headers=False)


if __name__ == "__main__":
    main()
