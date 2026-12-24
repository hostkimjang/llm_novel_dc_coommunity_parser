from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import random
import re
import sys
import tempfile
import threading
import time
import traceback
import uuid
from time import monotonic_ns, time_ns
from collections import Counter
from collections.abc import Callable
from contextlib import asynccontextmanager
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, quote_plus, unquote, urlparse

from fastapi import FastAPI
from pydantic import BaseModel, Field, field_validator, model_validator

from llm_batch.browser_search import solver_bridge


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    try:
        yield
    finally:
        _cleanup_driver()


app = FastAPI(title="Browser Search Fallback", lifespan=_lifespan)

_DRIVER = None
_DRIVER_CREATED_AT: Optional[float] = None
_DRIVER_USE_COUNT = 0
_PROVIDER_BLOCKED_UNTIL: Dict[str, float] = {}
_CACHE: Dict[tuple[Any, ...], Dict[str, Any]] = {}
_GOOGLE_SEARCH_LOCK = threading.Lock()
_GOOGLE_LAST_REQUEST_AT: Optional[float] = None
_GOOGLE_LAST_DISPATCH_AT: Optional[float] = None
_GOOGLE_IN_FLIGHT_TOKEN: Optional[object] = None
_GOOGLE_IN_FLIGHT_TARGET_AT: Optional[float] = None
_GOOGLE_SLOT_JITTER_CACHE: tuple[Optional[float], float, float] = (None, -1.0, 0.0)
_REQUEST_DEADLINE_LOCAL = threading.local()
_DIAGNOSTIC_LOCK = threading.Lock()
_DIAGNOSTIC_COUNTS: Counter = Counter()
_LAST_DIAGNOSTIC: Dict[str, Any] = {}

MAX_CACHE_ITEMS = 256
DRIVER_MAX_AGE_SEC = 900
DRIVER_MAX_USES = 80
PAGE_LOAD_TIMEOUT_SEC = 25
DEFAULT_REQUEST_MAX_SEC = 14.0
_DEADLINE_EPSILON_SEC = 1e-9
GOOGLE_DIRECT_PROVIDERS = ("cloak", "playwright", "ucd")


class _DeadlineExceededSignal(Exception):
    """내부 드라이버 초기화 도중 요청 기한이 만료됐을 때 외부 브라우저 기동을 중단하는 신호."""

    def __init__(self, stage: str = "pre_launch") -> None:
        super().__init__(stage)
        self.stage = stage


def _env_bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name, "1" if default else "0").strip().lower()
    return val in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float, *, min_value: float = 0.0, max_value: float = 3600.0) -> float:
    raw = os.getenv(name, str(default)).strip()
    try:
        value = float(raw)
    except Exception:
        value = default
    return max(min_value, min(max_value, value))


def _block_cooldown_sec() -> float:
    return _env_float("BROWSER_SEARCH_BLOCK_COOLDOWN_SEC", 7200.0, min_value=60.0, max_value=86400.0)


def _google_min_interval_sec() -> float:
    return _env_float("BROWSER_SEARCH_GOOGLE_MIN_INTERVAL_SEC", 45.0, min_value=0.0, max_value=600.0)


def _google_jitter_sec() -> float:
    return _env_float("BROWSER_SEARCH_GOOGLE_JITTER_SEC", 15.0, min_value=0.0, max_value=120.0)


def _google_max_slot_wait_sec() -> float:
    raw = os.getenv("BROWSER_SEARCH_GOOGLE_MAX_SLOT_WAIT_SEC", "").strip()
    if not raw:
        return 2.0
    try:
        value = float(raw)
    except Exception:
        return 2.0
    if not math.isfinite(value) or value < 0.0:
        return 2.0
    return min(value, 300.0)


def _request_max_sec() -> float:
    raw = os.getenv("BROWSER_SEARCH_REQUEST_MAX_SEC", "").strip()
    if not raw:
        return DEFAULT_REQUEST_MAX_SEC
    try:
        value = float(raw)
    except Exception:
        return DEFAULT_REQUEST_MAX_SEC
    if not math.isfinite(value) or value <= 0.0:
        return DEFAULT_REQUEST_MAX_SEC
    return min(value, 300.0)


def _min_launch_budget_sec() -> float:
    raw = os.getenv("BROWSER_SEARCH_MIN_LAUNCH_BUDGET_SEC", "").strip()
    if not raw:
        return 0.05
    try:
        value = float(raw)
    except Exception:
        return 0.05
    if not math.isfinite(value) or value < 0.0:
        return 0.05
    return min(value, 5.0)


def _min_nav_budget_sec() -> float:
    raw = os.getenv("BROWSER_SEARCH_MIN_NAV_BUDGET_SEC", "").strip()
    if not raw:
        return _min_launch_budget_sec()
    try:
        value = float(raw)
    except Exception:
        return _min_launch_budget_sec()
    if not math.isfinite(value) or value < 0.0:
        return _min_launch_budget_sec()
    return min(value, 5.0)


def _provider_order() -> tuple[str, ...]:
    raw = os.getenv("BROWSER_SEARCH_PROVIDER_ORDER", "cloak,naver")
    providers: list[str] = []
    for token in raw.split(","):
        provider = token.strip().lower()
        if provider in {"cloak", "playwright", "ucd", "naver"} and provider not in providers:
            providers.append(provider)
    return tuple(providers or ["cloak", "naver"])


def _page_wait_ms() -> int:
    raw = os.getenv("BROWSER_SEARCH_WAIT_MS", "3000").strip()
    try:
        return max(0, min(int(raw), 10000))
    except Exception:
        return 3000


PROVIDER_ORDER = _provider_order()

# Google 차단 판정은 최종 URL, 응답 상태, 화면에 보이는 요소만 본다.
# 정상 검색 페이지의 인라인 스크립트에도 "/sorry/index"와 "hasCaptchaSupport"가 들어 있고,
# <noscript>에는 JavaScript 요구 안내가 들어 있다. HTML 전체에서 글자를 찾으면 정상 결과도
# 차단으로 판정된다(2026-11-26 WARP shard 15에서 정상 결과 4건이 모두 차단으로 판정됨).
_SCRIPT_STYLE_RE = re.compile(r"(?is)<(script|style)\b.*?</\1\s*>")
_TAG_RE = re.compile(r"(?s)<[^>]+>")
_TITLE_RE = re.compile(r"(?is)<title[^>]*>(.*?)</title>")
_GOOGLE_BLOCK_TEXT_MARKERS = (
    "unusual traffic from your computer network",
    "our systems have detected unusual traffic",
    "비정상적인 트래픽",
)
_GOOGLE_BLOCK_SIGNALS = {"sorry_url", "http_429", "captcha_form", "recaptcha_widget", "unusual_traffic_text"}
_NAVER_BLOCK_TEXT_MARKERS = ("자동입력 방지", "보안 확인", "비정상적인 접근")
_NAVER_RESULT_CARD_RE = re.compile(
    r'class="[^"]*\b(?:fds-web-normal-doc-root|link_tit|total_tit|title_link|link_name|name_link)\b'
)


class BrowserSearchRequest(BaseModel):
    query: str
    num_results: int = 10
    purpose: str = ""
    budget_sec: float | None = Field(default=None, ge=0, le=300, allow_inf_nan=False)

    bridge_deadline_unix_ns: int | None = Field(default=None, strict=True, gt=0, le=2**63 - 1)
    attempt_id: str | None = Field(default=None, strict=True)
    search_request_id: str | None = Field(default=None, strict=True)
    run_id: str | None = Field(default=None, strict=True)
    origin: str | None = Field(default=None, strict=True)
    shard: str | None = Field(default=None, strict=True)
    canary_bypass_cache: bool = Field(default=False, strict=True)

    @model_validator(mode="before")
    @classmethod
    def _strict_canary_count(cls, values):
        if isinstance(values, dict) and values.get("canary_bypass_cache") is True:
            if type(values.get("num_results")) is not int:
                raise ValueError("canary requires an integer count")
        return values

    @field_validator("budget_sec", mode="before")
    @classmethod
    def _reject_bool_budget_sec(cls, value: Any) -> Any:
        if type(value) is bool or isinstance(value, bool):
            raise ValueError("budget_sec must not be a boolean")
        return value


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
        row = dict(context, schema="v2", service="sidecar", event=event,
                   instance_id=_AUDIT_INSTANCE, seq=_AUDIT_SEQ,
                   utc_ns=time_ns(), mono_ns=monotonic_ns(), **fields)
        line = json.dumps(row, separators=(",", ":"))
        # -u 모드에서는 다른 스레드가 본문만 쓰고 아직 줄을 바꾸지 않았을 수 있다.
        if sys.stderr is sys.__stderr__ and sys.stderr.write_through:
            line = "\n" + line
        sys.stderr.write(line + "\n")
        sys.stderr.flush()


def _observe(event, **fields):
    state = getattr(_REQUEST_DEADLINE_LOCAL, "audit", None)
    if state is None:
        return
    if event == "diagnostic":
        state["evidence_ids"].append(fields["evidence_id"])
        state["error_type"] = fields["error_type"]
        state["stage"] = fields["stage"]
    if event == "nav_dispatch":
        state["provider"] = fields["provider"]
        state["nav_http_status"] = None
        state["stage"] = "goto"
    _audit_event(state["context"], event, **fields)


def _navigation_status(response):
    state = getattr(_REQUEST_DEADLINE_LOCAL, "audit", None)
    if state is not None:
        status = getattr(response, "status", None)
        state["nav_http_status"] = status if type(status) is int else None


def _close_browser(browser):
    try:
        browser.close()
    except BaseException:
        state = getattr(_REQUEST_DEADLINE_LOCAL, "audit", None)
        if state is not None:
            state["cleanup_ok"] = False
        raise


def _is_solver_enabled() -> bool:
    try:
        return bool(solver_bridge.health_snapshot().get("enabled"))
    except Exception:
        return False


def _cache_key(
    query: str,
    num_results: int,
    purpose: str = "",
    *,
    solver_enabled: bool | None = None,
    provider_order: tuple[str, ...] | None = None,
) -> tuple[Any, ...]:
    active_solver = _is_solver_enabled() if solver_enabled is None else bool(solver_enabled)
    active_order = tuple(PROVIDER_ORDER if provider_order is None else provider_order)
    if active_solver:
        return (query, num_results, active_order, str(purpose or ""))
    return (query, num_results, active_order)


def _cache_get(key: tuple[Any, ...]) -> Optional[Dict[str, Any]]:
    item = _CACHE.get(key)
    if item is None:
        return None
    return dict(item)


def _cache_put(key: tuple[Any, ...], value: Dict[str, Any]) -> None:
    if len(_CACHE) >= MAX_CACHE_ITEMS:
        for old_key in list(_CACHE.keys())[: max(1, MAX_CACHE_ITEMS // 8)]:
            _CACHE.pop(old_key, None)
    _CACHE[key] = dict(value)


def _cleanup_driver() -> None:
    global _DRIVER, _DRIVER_CREATED_AT, _DRIVER_USE_COUNT
    if _DRIVER is not None:
        try:
            _DRIVER.quit()
        except Exception:
            pass
    _DRIVER = None
    _DRIVER_CREATED_AT = None
    _DRIVER_USE_COUNT = 0


def _new_driver():
    import undetected_chromedriver as uc

    active_deadline = getattr(_REQUEST_DEADLINE_LOCAL, "deadline", None)
    if active_deadline is not None and _is_deadline_exceeded(active_deadline):
        raise _DeadlineExceededSignal("pre_launch")

    options = uc.ChromeOptions()
    if active_deadline is not None and _is_deadline_exceeded(active_deadline):
        raise _DeadlineExceededSignal("post_driver_init")

    options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument("--lang=ko-KR")
    options.add_argument("--window-size=1365,1800")
    options.add_argument("--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

    user_data_dir = tempfile.mkdtemp(prefix="browser-search-profile-")
    options.add_argument(f"--user-data-dir={user_data_dir}")

    chrome_binary = os.getenv("BROWSER_SEARCH_CHROME_BINARY", "/usr/bin/chromium")
    if chrome_binary:
        options.binary_location = chrome_binary

    if active_deadline is not None and _is_deadline_exceeded(active_deadline):
        try:
            os.rmdir(user_data_dir)
        except OSError:
            pass
        raise _DeadlineExceededSignal("pre_chrome_launch")

    driver = uc.Chrome(options=options, browser_executable_path=chrome_binary or None, use_subprocess=True)
    if active_deadline is not None and _is_deadline_exceeded(active_deadline, min_budget_sec=_min_nav_budget_sec()):
        try:
            driver.quit()
        except Exception:
            pass
        try:
            os.rmdir(user_data_dir)
        except OSError:
            pass
        raise _DeadlineExceededSignal("post_launch")
    return driver


def _get_driver():
    global _DRIVER, _DRIVER_CREATED_AT, _DRIVER_USE_COUNT
    now = time.monotonic()
    if (
        _DRIVER is None
        or _DRIVER_CREATED_AT is None
        or (now - _DRIVER_CREATED_AT) > DRIVER_MAX_AGE_SEC
        or _DRIVER_USE_COUNT >= DRIVER_MAX_USES
    ):
        _cleanup_driver()
        _DRIVER = _new_driver()
        _DRIVER_CREATED_AT = time.monotonic()
        _DRIVER_USE_COUNT = 0
    _DRIVER_USE_COUNT += 1
    return _DRIVER


class _ResultLinkCounter(HTMLParser):
    """검색 결과 화면에서 <a> 안에 <h3>가 있는 결과 링크와 차단 화면 요소를 센다."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._href: Optional[str] = None
        self._has_h3 = False
        self.result_links = 0
        self.redirect_links = 0
        self.captcha_form = False
        self.recaptcha_widget = False

    def handle_starttag(self, tag: str, attrs: List[tuple]) -> None:
        attr = {str(key).lower(): str(value or "") for key, value in attrs}
        if tag == "a":
            self._href = attr.get("href", "")
            self._has_h3 = False
        elif tag == "h3" and self._href is not None:
            self._has_h3 = True
        elif tag == "form" and attr.get("id") == "captcha-form":
            self.captcha_form = True
        elif "g-recaptcha" in attr.get("class", "") or (tag == "iframe" and "recaptcha" in attr.get("src", "")):
            self.recaptcha_widget = True

    def handle_endtag(self, tag: str) -> None:
        if tag != "a" or self._href is None:
            return
        if self._has_h3:
            self.result_links += 1
            href = self._href
            if href.startswith(("/goto?", "/url?")) or "google.com/goto?" in href or "google.com/url?" in href:
                self.redirect_links += 1
        self._href = None


def _visible_markup(html: str) -> str:
    return _SCRIPT_STYLE_RE.sub(" ", html or "")


def _visible_text(markup: str) -> str:
    return " ".join(_TAG_RE.sub(" ", markup).split())


def _page_title(html: str) -> str:
    match = _TITLE_RE.search(html or "")
    return " ".join(match.group(1).split())[:200] if match else ""


def _diagnose_google_page(url: str, html: str, status: Optional[int] = None) -> Dict[str, Any]:
    """Google 응답 화면을 판정하고 근거를 돌려준다.

    verdict는 ok, blocked, consent, js_required 중 하나다. 화면 글자로 판정하는 신호는
    결과 링크가 하나도 없을 때만 쓴다. 정상 결과 화면에도 같은 글자가 스크립트 밖에 나올 수 있기 때문이다.
    """
    parsed = urlparse(str(url or ""))
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    markup = _visible_markup(html)
    counter = _ResultLinkCounter()
    try:
        counter.feed(markup)
        counter.close()
    except Exception:
        pass
    text = _visible_text(markup)
    lowered = text.lower()
    no_results = counter.result_links == 0
    signals: List[str] = []
    if "google." in host and path.startswith("/sorry"):
        signals.append("sorry_url")
    if status == 429:
        signals.append("http_429")
    if counter.captcha_form:
        signals.append("captcha_form")
    if counter.recaptcha_widget:
        signals.append("recaptcha_widget")
    if no_results and any(marker in lowered for marker in _GOOGLE_BLOCK_TEXT_MARKERS):
        signals.append("unusual_traffic_text")
    if host.startswith("consent.") or (no_results and "before you continue" in lowered):
        signals.append("consent_page")
    if "/httpservice/retry/enablejs" in path or (no_results and "/httpservice/retry/enablejs" in markup):
        signals.append("js_required")
    if any(signal in _GOOGLE_BLOCK_SIGNALS for signal in signals):
        verdict = "blocked"
    elif "consent_page" in signals:
        verdict = "consent"
    elif "js_required" in signals:
        verdict = "js_required"
    else:
        verdict = "ok"
    return {
        "verdict": verdict,
        "signals": signals,
        "http_status": status,
        "final_url": str(url or "")[:500],
        "title": _page_title(html),
        "result_links": counter.result_links,
        "redirect_links": counter.redirect_links,
        "text_head": text[:300],
    }


def _is_blocked_html(url: str, html: str) -> bool:
    """차단 화면이나 동의 화면이면 True다. 판정 근거가 필요하면 _diagnose_google_page를 쓴다."""
    return _diagnose_google_page(url, html)["verdict"] in {"blocked", "consent"}


def _diagnose_naver_page(url: str, html: str, status: Optional[int] = None) -> Dict[str, Any]:
    """네이버 검색 화면을 판정한다. verdict는 ok 또는 blocked다."""
    raw_url = str(url or "")
    host = (urlparse(raw_url).hostname or "").lower()
    markup = _visible_markup(html)
    text = _visible_text(markup)
    result_cards = len(_NAVER_RESULT_CARD_RE.findall(markup))
    no_results = result_cards == 0
    signals: List[str] = []
    if host == "nid.naver.com" or "nid.naver.com/login" in raw_url.lower():
        signals.append("login_redirect")
    if status == 429:
        signals.append("http_429")
    if "captcha" in host or (no_results and "captcha.naver.com" in markup.lower()):
        signals.append("captcha")
    if no_results and any(marker in text for marker in _NAVER_BLOCK_TEXT_MARKERS):
        signals.append("block_text")
    return {
        "verdict": "blocked" if signals else "ok",
        "signals": signals,
        "http_status": status,
        "final_url": raw_url[:500],
        "title": _page_title(html),
        "result_links": result_cards,
        "redirect_links": 0,
        "text_head": text[:300],
    }


def _evidence_dir() -> str:
    """실패 근거 파일을 남길 디렉터리. 기본은 컨테이너 안 /tmp이고, 0·off·none이면 파일을 남기지 않는다."""
    default = "/tmp/browser-search-evidence" if os.name == "posix" else ""
    raw = os.getenv("BROWSER_SEARCH_EVIDENCE_DIR", default).strip()
    return "" if raw.lower() in {"", "0", "off", "none", "false"} else raw


def _evidence_max_items() -> int:
    try:
        return max(10, min(int(os.getenv("BROWSER_SEARCH_EVIDENCE_MAX_ITEMS", "200")), 5000))
    except Exception:
        return 200


def _evidence_html_max_bytes() -> int:
    try:
        return max(0, min(int(os.getenv("BROWSER_SEARCH_EVIDENCE_HTML_MAX_BYTES", "3000000")), 20_000_000))
    except Exception:
        return 3_000_000


def _prune_evidence(directory: str, keep: int) -> None:
    try:
        records = sorted(
            (entry for entry in os.scandir(directory) if entry.is_file() and entry.name.endswith(".json")),
            key=lambda entry: entry.stat().st_mtime,
        )
    except OSError:
        return
    for entry in records[: max(0, len(records) - keep)]:
        stem = entry.path[: -len(".json")]
        for suffix in (".json", ".html.gz", ".png"):
            try:
                os.remove(stem + suffix)
            except OSError:
                pass


def _record_diagnostic(
    provider: str,
    query: str,
    outcome: str,
    *,
    stage: str = "",
    diagnosis: Optional[Dict[str, Any]] = None,
    html: Optional[str] = None,
    page: Any = None,
    driver: Any = None,
    exc: Optional[BaseException] = None,
    parsed_results: Optional[int] = None,
) -> Dict[str, Any]:
    """차단·0건·오류로 판정한 근거를 남기고, 응답에 넣을 요약을 돌려준다.

    stderr에는 항상 JSON 한 줄을 남긴다. 근거 디렉터리가 있으면 같은 이름으로 JSON, HTML(gzip), 화면을 저장한다.
    """
    now = time.time()
    digest = hashlib.sha1(f"{provider}|{query}|{now}".encode("utf-8")).hexdigest()[:8]
    evidence_id = f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(now))}_{provider}_{outcome}_{digest}"
    _observe("diagnostic", provider=provider, outcome=outcome, stage=stage, evidence_id=evidence_id,
             error_type=type(exc).__name__ if exc else None)
    diagnosis = dict(diagnosis or {})
    record: Dict[str, Any] = {
        "evidence_id": evidence_id,
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "provider": provider,
        "query": query,
        "outcome": outcome,
        "stage": stage,
        "verdict": diagnosis.get("verdict"),
        "signals": diagnosis.get("signals") or [],
        "http_status": diagnosis.get("http_status"),
        "final_url": diagnosis.get("final_url"),
        "title": diagnosis.get("title"),
        "result_links": diagnosis.get("result_links"),
        "redirect_links": diagnosis.get("redirect_links"),
        "parsed_results": parsed_results,
        "text_head": diagnosis.get("text_head"),
    }
    if exc is not None:
        record["error"] = f"{type(exc).__name__}: {exc}"[:500]
    directory = _evidence_dir()
    if directory:
        files: List[str] = []
        try:
            os.makedirs(directory, exist_ok=True)
            stem = os.path.join(directory, evidence_id)
            html_limit = _evidence_html_max_bytes()
            if html and html_limit:
                data = html.encode("utf-8", "replace")
                if len(data) > html_limit:
                    # 상한에서 자른 끝이 멀티바이트 문자 중간이면 UTF-8로 다시 읽을 수 없으므로 완성된 문자까지만 남긴다.
                    data = data[:html_limit].decode("utf-8", "ignore").encode("utf-8")
                with gzip.open(stem + ".html.gz", "wb") as handle:
                    handle.write(data)
                files.append(evidence_id + ".html.gz")
            try:
                active_deadline = getattr(_REQUEST_DEADLINE_LOCAL, "deadline", None)
                if active_deadline is not None and _is_deadline_exceeded(active_deadline):
                    record["screenshot_skipped"] = "deadline_exceeded"
                elif page is not None:
                    shot_timeout_ms = (
                        _clamped_timeout_ms(active_deadline, cap_ms=10000)
                        if active_deadline is not None
                        else 10000
                    )
                    page.screenshot(path=stem + ".png", full_page=False, timeout=shot_timeout_ms)
                    files.append(evidence_id + ".png")
                elif driver is not None and driver.save_screenshot(stem + ".png"):
                    files.append(evidence_id + ".png")
            except Exception as shot_exc:
                record["screenshot_error"] = f"{type(shot_exc).__name__}: {shot_exc}"[:200]
            record["files"] = files
            detail = dict(record)
            if exc is not None:
                detail["traceback_tail"] = "".join(
                    traceback.format_exception(type(exc), exc, exc.__traceback__)
                )[-2000:]
            with open(stem + ".json", "w", encoding="utf-8") as handle:
                json.dump(detail, handle, ensure_ascii=False, indent=1)
            with _DIAGNOSTIC_LOCK:
                _prune_evidence(directory, _evidence_max_items())
        except Exception as write_exc:
            record["evidence_write_error"] = f"{type(write_exc).__name__}: {write_exc}"[:200]
    with _DIAGNOSTIC_LOCK:
        _DIAGNOSTIC_COUNTS[f"{provider}:{outcome}"] += 1
        _LAST_DIAGNOSTIC.clear()
        _LAST_DIAGNOSTIC.update(
            {"evidence_id": evidence_id, "at": record["at"], "provider": provider, "outcome": outcome}
        )
    try:
        print("[browser-search] diagnostic " + json.dumps(record, ensure_ascii=False), file=sys.stderr, flush=True)
    except Exception:
        pass
    summary: Dict[str, Any] = {
        "provider": provider,
        "outcome": outcome,
        "stage": stage,
        "evidence_id": evidence_id,
        "signals": record["signals"],
        "verdict": record["verdict"],
        "http_status": record["http_status"],
        "result_links": record["result_links"],
        "parsed_results": parsed_results,
    }
    if "error" in record:
        summary["error"] = record["error"][:200]
    return summary


def _provider_cooldown(provider: str) -> Dict[str, Any]:
    until = float(_PROVIDER_BLOCKED_UNTIL.get(provider, 0.0))
    return {
        "results": [],
        "blocked": True,
        "raw_total": 0,
        "provider": provider,
        "diagnostic": {
            "provider": provider,
            "outcome": "cooldown",
            "blocked_until": until,
            "retry_after_sec": max(0.0, round(until - time.time(), 1)),
        },
    }


def _provider_failure(
    provider: str, query: str, stage: str, exc: BaseException, *, page: Any = None, driver: Any = None,
) -> Dict[str, Any]:
    """브라우저 실행·이동·읽기 중 예외를 단계와 함께 남긴다."""
    html: Optional[str] = None
    diagnosis: Dict[str, Any] = {}
    try:
        deadline = getattr(_REQUEST_DEADLINE_LOCAL, "deadline", None)
        if deadline is not None and _remaining_budget_sec(deadline) <= 0:
            page = driver = None
        if page is not None:
            diagnosis["final_url"] = page.url
            html = page.content()
        elif driver is not None:
            diagnosis["final_url"] = driver.current_url
            html = driver.page_source or ""
    except Exception:
        pass
    diagnostic = _record_diagnostic(
        provider, query, "error", stage=stage, diagnosis=diagnosis, html=html, page=page, driver=driver, exc=exc,
    )
    return {
        "results": [],
        "blocked": False,
        "raw_total": 0,
        "provider": provider,
        "error": f"{stage}:{type(exc).__name__}: {exc}"[:300],
        "diagnostic": diagnostic,
    }


def _empty_page_result(
    provider: str, query: str, diagnosis: Dict[str, Any], html: str, *, page: Any = None, driver: Any = None,
) -> Dict[str, Any]:
    """정상 화면에서 결과를 하나도 읽지 못한 경우다. 화면에 결과 링크가 있었으면 파싱 실패로 본다."""
    outcome = "parse_zero" if diagnosis.get("result_links") else "no_result_links"
    diagnostic = _record_diagnostic(
        provider, query, outcome, stage="parse", diagnosis=diagnosis, html=html, page=page, driver=driver,
        parsed_results=0,
    )
    payload: Dict[str, Any] = {
        "results": [], "blocked": False, "raw_total": 0, "provider": provider, "diagnostic": diagnostic,
    }
    if outcome == "parse_zero":
        payload["error"] = f"parse_zero:{diagnosis.get('result_links')}_links"
    return payload


def _clean_empty_page(diagnostic):
    if not isinstance(diagnostic, dict) or diagnostic.get("outcome") != "no_result_links":
        return False
    # 과거의 간략한 파싱 요약에는 verdict와 status가 없다. 현재 요약에는 둘 다 들어간다.
    if "verdict" not in diagnostic and "http_status" not in diagnostic:
        return diagnostic.get("stage") == "parse"
    return diagnostic.get("verdict") == "ok" and diagnostic.get("http_status", 200) == 200


def _finish_blocked_page(
    provider: str, query: str, page: Any, diagnostic: Dict[str, Any], *,
    purpose: str, deadline: float | None, parse: Callable[[], list[dict[str, str]]],
) -> dict[str, Any]:
    """최초 판정 근거를 보존하고 같은 페이지에서 확인한 결과만 돌려준다."""
    naver = provider == "naver"
    solver: dict[str, Any] = {}
    rows: list[dict[str, str]] = []

    def count_results() -> int:
        nonlocal rows
        rows = parse()
        return len(rows)

    # 로그인 화면과 명시적인 요청 제한은 기존 쿨다운을 따른다.
    if "login_redirect" not in diagnostic["signals"] and diagnostic["http_status"] != 429:
        solver = solver_bridge.try_solve_blocked_page(
            page, engine="naver" if naver else "google", route=provider, query=query, purpose=purpose,
            count_results=count_results, deadline=deadline,
        )
    cleared = bool(solver.get("cleared"))
    if cleared:
        rows = rows or parse()
    else:
        rows = []
    if solver.get("attempted"):
        diagnostic["solver_cleared"] = cleared
    # 키트는 명시적으로 검색 결과가 없다는 정상 화면도 통과로 판정한다.
    if not cleared:
        if naver:
            _mark_provider_blocked(provider, cooldown_sec=min(_block_cooldown_sec(), 1800))
        else:
            _mark_google_direct_blocked()
    return _response_with_solver({
        "results": rows, "blocked": not cleared, "raw_total": len(rows),
        "provider": provider, "diagnostic": diagnostic,
    }, solver)


def _finish_google_page(
    provider: str, query: str, page: Any, response: Any, limit: int, *, engine: str,
    purpose: str = "", deadline: float | None = None,
) -> Dict[str, Any]:
    """불러온 Google 화면을 판정하고 결과를 읽는다. 차단·동의·0건이면 근거를 남긴다."""
    def parse():
        rows = _parse_playwright_results(page, limit)
        for row in rows:
            row["engine"] = engine
        return rows

    html = page.content()
    status = getattr(response, "status", None) if response is not None else None
    diagnosis = _diagnose_google_page(page.url, html, status)
    if diagnosis["verdict"] != "ok":
        diagnostic = _record_diagnostic(
            provider, query, diagnosis["verdict"], stage="classify", diagnosis=diagnosis, html=html, page=page,
        )
        if diagnosis["verdict"] == "blocked":
            return _finish_blocked_page(
                provider, query, page, diagnostic, purpose=purpose, deadline=deadline, parse=parse,
            )
        return {
            "results": [],
            "blocked": False,
            "raw_total": 0,
            "provider": provider,
            "error": f"{diagnosis['verdict']}_page",
            "diagnostic": diagnostic,
        }
    results = parse()
    if not results:
        return _empty_page_result(provider, query, diagnosis, html, page=page)
    return {"results": results, "blocked": False, "raw_total": len(results), "provider": provider}


def _clean_google_url(raw_url: str) -> str:
    url = str(raw_url or "").strip()
    if not url:
        return ""
    if url.startswith("/url?"):
        parsed = urlparse(url)
        q = parse_qs(parsed.query).get("q") or parse_qs(parsed.query).get("url")
        if q:
            url = q[0]
    elif "google.com/url?" in url:
        parsed = urlparse(url)
        q = parse_qs(parsed.query).get("q") or parse_qs(parsed.query).get("url")
        if q:
            url = q[0]
    url = unquote(url)
    if url.startswith("/"):
        return ""
    return url


def _clean_naver_url(raw_url: str) -> str:
    url = str(raw_url or "").strip()
    if not url:
        return ""
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        query = parse_qs(parsed.query)
    except Exception:
        return url
    if host.endswith("naver.com"):
        for key in ("u", "url", "r"):
            vals = query.get(key)
            if vals:
                return unquote(vals[0])
    return unquote(url)


def _is_allowed_result_url(url: str) -> bool:
    if not url.startswith(("http://", "https://")):
        return False
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    if not host:
        return False
    if host == "google.com" or host.endswith(".google.com") or host.startswith("google."):
        return False
    # 네이버 검색 화면과 내부 링크는 제외하되 series.naver.com의 공식 작품 상세 주소처럼
    # 작품 확인에 쓸 수 있는 서비스 링크는 남긴다.
    if host == "naver.com":
        return False
    naver_blocked_hosts = (
        "www.naver.com",
        "search.naver.com",
        "m.search.naver.com",
        "adcr.naver.com",
        "help.naver.com",
        "nid.naver.com",
        "navercorp.com",
        "www.navercorp.com",
        "ssl.pstatic.net",
        "sstatic-g.rmcnmv.naver.net",
    )
    if any(host == h or host.endswith("." + h) for h in naver_blocked_hosts):
        return False
    blocked_hosts = (
        "webcache.googleusercontent.com",
        "policies.google.com",
        "support.google.com",
        "accounts.google.com",
        "translate.google.com",
    )
    if any(host == h.rstrip(".") or host.startswith(h) or host.endswith("." + h.rstrip(".")) for h in blocked_hosts):
        return False
    if "/aclk?" in url or "adurl=" in url:
        return False
    return True


def _is_detail_like_result_url(url: str) -> bool:
    try:
        parsed = urlparse(str(url or ""))
        host = (parsed.hostname or "").lower()
        path = parsed.path or ""
        query = parsed.query or ""
    except Exception:
        return False
    if not host:
        return False
    if host in {"novelpia.com", "www.novelpia.com", "m.novelpia.com"}:
        return bool(re.search(r"/novel/\d+", path))
    if host.endswith("munpia.com"):
        return bool(re.search(r"/novel(?:/detail)?/\d+|/novel/\d+", path))
    if host == "series.naver.com":
        return "productNo=" in query or "/novel/detail" in path
    if host == "page.kakao.com":
        return bool(re.search(r"/content/\d+", path))
    if host in {"ridibooks.com", "www.ridibooks.com"}:
        return bool(re.search(r"/books/\d+", path))
    if host in {"joara.com", "www.joara.com"}:
        return "bookCode=" in query or bool(re.search(r"/book/\d+", path))
    return False


def _is_noise_result_row(url: str, title: str, snippet: str, *, engine: str) -> bool:
    title_clean = " ".join(str(title or "").split()).strip()
    snippet_clean = " ".join(str(snippet or "").split()).strip()
    if not title_clean:
        return True

    title_norm = re.sub(r"[\s\W_]+", "", title_clean.lower())
    try:
        parsed = urlparse(str(url or ""))
        host = (parsed.hostname or "").lower()
        path = parsed.path or ""
    except Exception:
        host = ""
        path = ""

    generic_exact_titles = {
        "naver",
        "네이버",
        "네이버검색",
        "통합검색",
        "더보기",
        "이미지",
        "동영상",
        "뉴스",
        "쇼핑",
        "지도",
        "지식in",
        "지식iN",
        "블로그",
        "카페",
        "노벨피아",
        "문피아",
        "카카오페이지",
        "리디",
        "리디북스",
        "조아라",
    }
    generic_norms = {re.sub(r"[\s\W_]+", "", item.lower()) for item in generic_exact_titles}
    if title_norm in generic_norms and not _is_detail_like_result_url(url):
        return True

    if "naver" in engine:
        nav_noise = {
            "검색결과",
            "연관검색어",
            "인기글",
            "파워링크",
            "플레이스",
            "네이버페이",
            "네이버플러스",
            "로그인",
            "도움말",
            "전체서비스",
        }
        if any(token in title_clean or token in snippet_clean[:120] for token in nav_noise):
            return True
        if host.endswith("pstatic.net") or host.endswith("rmcnmv.naver.net"):
            return True
        if host in {"novelpia.com", "www.novelpia.com"} and path in {"", "/"}:
            return True
        if host.endswith("munpia.com") and path in {"", "/"}:
            return True
        if host == "page.kakao.com" and path in {"", "/"}:
            return True
    return False


def _provider_blocked(provider: str) -> bool:
    return time.time() < float(_PROVIDER_BLOCKED_UNTIL.get(provider, 0.0))


def _mark_provider_blocked(provider: str, cooldown_sec: Optional[float] = None) -> None:
    _PROVIDER_BLOCKED_UNTIL[provider] = time.time() + float(cooldown_sec or _block_cooldown_sec())


def _mark_google_direct_blocked() -> None:
    cooldown = _block_cooldown_sec()
    for provider in GOOGLE_DIRECT_PROVIDERS:
        _mark_provider_blocked(provider, cooldown)


def _remaining_budget_sec(deadline: float | None) -> float:
    if deadline is None:
        return float("inf")
    return deadline - time.monotonic()


def _is_deadline_exceeded(deadline: float | None, *, min_budget_sec: float | None = None) -> bool:
    if deadline is None:
        return False
    threshold = _min_launch_budget_sec() if min_budget_sec is None else float(min_budget_sec)
    return _remaining_budget_sec(deadline) <= threshold + _DEADLINE_EPSILON_SEC


def _clamped_timeout_ms(deadline: float | None, *, cap_ms: int | None = None) -> int:
    default_cap = PAGE_LOAD_TIMEOUT_SEC * 1000 if cap_ms is None else max(1, int(cap_ms))
    if deadline is None:
        return default_cap
    remaining = _remaining_budget_sec(deadline)
    return max(1, min(default_cap, int(remaining * 1000)))


def _bounded_post_goto_wait_ms(deadline: float | None) -> int:
    configured_ms = _page_wait_ms()
    if configured_ms <= 0:
        return 0
    if deadline is None:
        return configured_ms
    usable_sec = _remaining_budget_sec(deadline) - _min_nav_budget_sec()
    if usable_sec <= _DEADLINE_EPSILON_SEC:
        return 0
    return max(0, min(configured_ms, int(usable_sec * 1000)))


def _deadline_exceeded_provider_result(
    provider: str, *, stage: str = "pre_launch", deadline: float | None = None,
) -> Dict[str, Any]:
    remaining = _remaining_budget_sec(deadline) if deadline is not None else 0.0
    with _DIAGNOSTIC_LOCK:
        _DIAGNOSTIC_COUNTS[f"{provider}:deadline_exceeded"] += 1
    return {
        "results": [],
        "blocked": False,
        "raw_total": 0,
        "provider": provider,
        "skipped": True,
        "deadline_exceeded": True,
        "error": "deadline_exceeded",
        "diagnostic": {
            "provider": provider,
            "outcome": "deadline_exceeded",
            "stage": stage,
            "remaining_sec": round(remaining, 3),
        },
    }


def _pacing_skip_provider_result(
    provider: str,
    *,
    retry_after_sec: float,
    allowed_wait_sec: float,
    stage: str = "pacing",
) -> Dict[str, Any]:
    retry_after = round(max(0.0, float(retry_after_sec)), 3)
    with _DIAGNOSTIC_LOCK:
        _DIAGNOSTIC_COUNTS[f"{provider}:pacing_skip"] += 1
    return {
        "results": [],
        "blocked": False,
        "raw_total": 0,
        "provider": provider,
        "skipped": True,
        "retry_after_sec": retry_after,
        "diagnostic": {
            "provider": provider,
            "outcome": "pacing_skip",
            "stage": stage,
            "retry_after_sec": retry_after,
            "allowed_wait_sec": round(max(0.0, float(allowed_wait_sec)), 3),
        },
    }


def _effective_google_last_dispatch_at() -> Optional[float]:
    if _GOOGLE_LAST_DISPATCH_AT is not None and _GOOGLE_LAST_REQUEST_AT is not None:
        return max(float(_GOOGLE_LAST_DISPATCH_AT), float(_GOOGLE_LAST_REQUEST_AT))
    if _GOOGLE_LAST_DISPATCH_AT is not None:
        return float(_GOOGLE_LAST_DISPATCH_AT)
    if _GOOGLE_LAST_REQUEST_AT is not None:
        return float(_GOOGLE_LAST_REQUEST_AT)
    return None


def _sampled_slot_jitter(last_at: float, jitter: float) -> float:
    global _GOOGLE_SLOT_JITTER_CACHE
    if jitter <= 0.0:
        return 0.0
    if _GOOGLE_SLOT_JITTER_CACHE[:2] != (last_at, jitter):
        sampled_jitter = random.uniform(0.0, jitter)
        _GOOGLE_SLOT_JITTER_CACHE = (last_at, jitter, sampled_jitter)
    return _GOOGLE_SLOT_JITTER_CACHE[2]


def _usable_wait_budget_sec(
    deadline: float | None,
    *,
    min_budget_sec: float,
    max_wait_cap: float | None = None,
) -> float:
    max_slot_wait = _google_max_slot_wait_sec() if max_wait_cap is None else max(0.0, float(max_wait_cap))
    if deadline is None:
        return max_slot_wait
    usable_budget = max(0.0, _remaining_budget_sec(deadline) - min_budget_sec)
    return min(max_slot_wait, usable_budget)


def _try_acquire_google_lock(
    provider: str,
    deadline: float | None,
    *,
    stage: str,
    min_budget_sec: float,
    max_wait_cap: float | None = None,
) -> Optional[Dict[str, Any]]:
    if deadline is not None and _is_deadline_exceeded(deadline, min_budget_sec=min_budget_sec):
        return _deadline_exceeded_provider_result(provider, stage=stage, deadline=deadline)
    if _GOOGLE_SEARCH_LOCK.acquire(blocking=False):
        return None
    lock_timeout = _usable_wait_budget_sec(
        deadline, min_budget_sec=min_budget_sec, max_wait_cap=max_wait_cap,
    )
    acquired = lock_timeout > _DEADLINE_EPSILON_SEC and _GOOGLE_SEARCH_LOCK.acquire(timeout=lock_timeout)
    if acquired:
        return None
    if deadline is not None and _is_deadline_exceeded(deadline, min_budget_sec=min_budget_sec):
        return _deadline_exceeded_provider_result(provider, stage=stage, deadline=deadline)
    retry_after = max(_google_max_slot_wait_sec(), _google_min_interval_sec())
    return _pacing_skip_provider_result(
        provider,
        retry_after_sec=retry_after,
        allowed_wait_sec=lock_timeout,
        stage="lock_timeout",
    )


def _release_google_slot(token: object | None) -> None:
    global _GOOGLE_IN_FLIGHT_TOKEN, _GOOGLE_IN_FLIGHT_TARGET_AT
    if token is None or _GOOGLE_IN_FLIGHT_TOKEN is not token:
        return
    if _GOOGLE_SEARCH_LOCK.acquire(timeout=0.05):
        try:
            if _GOOGLE_IN_FLIGHT_TOKEN is token:
                _GOOGLE_IN_FLIGHT_TOKEN = None
                _GOOGLE_IN_FLIGHT_TARGET_AT = None
        finally:
            _GOOGLE_SEARCH_LOCK.release()
    elif _GOOGLE_IN_FLIGHT_TOKEN is token:
        _GOOGLE_IN_FLIGHT_TOKEN = None
        _GOOGLE_IN_FLIGHT_TARGET_AT = None


def _complete_google_dispatch(token: object | None) -> None:
    """goto/get이 끝나거나 예외가 나면 그 시각을 발신 시각으로 기록하고 예약을 해제한다."""
    global _GOOGLE_LAST_DISPATCH_AT, _GOOGLE_LAST_REQUEST_AT
    global _GOOGLE_IN_FLIGHT_TOKEN, _GOOGLE_IN_FLIGHT_TARGET_AT
    if token is None or _GOOGLE_IN_FLIGHT_TOKEN is not token:
        return
    if _GOOGLE_SEARCH_LOCK.acquire(timeout=0.05):
        try:
            end_mono = time.monotonic()
            prev_dispatch = _GOOGLE_LAST_DISPATCH_AT
            updated_at = end_mono if prev_dispatch is None else max(float(prev_dispatch), end_mono)
            _GOOGLE_LAST_DISPATCH_AT = updated_at
            prev_req = _GOOGLE_LAST_REQUEST_AT
            _GOOGLE_LAST_REQUEST_AT = updated_at if prev_req is None else max(float(prev_req), updated_at)
            if _GOOGLE_IN_FLIGHT_TOKEN is token:
                _GOOGLE_IN_FLIGHT_TOKEN = None
                _GOOGLE_IN_FLIGHT_TARGET_AT = None
        finally:
            _GOOGLE_SEARCH_LOCK.release()
    else:
        end_mono = time.monotonic()
        prev_dispatch = _GOOGLE_LAST_DISPATCH_AT
        updated_at = end_mono if prev_dispatch is None else max(float(prev_dispatch), end_mono)
        _GOOGLE_LAST_DISPATCH_AT = updated_at
        prev_req = _GOOGLE_LAST_REQUEST_AT
        _GOOGLE_LAST_REQUEST_AT = updated_at if prev_req is None else max(float(prev_req), updated_at)
        if _GOOGLE_IN_FLIGHT_TOKEN is token:
            _GOOGLE_IN_FLIGHT_TOKEN = None
            _GOOGLE_IN_FLIGHT_TARGET_AT = None


def _wait_for_google_direct_slot(
    *,
    provider: str = "cloak",
    deadline: float | None = None,
    phase: str = "dispatch",
    token: object | None = None,
) -> Optional[Dict[str, Any]]:
    global _GOOGLE_LAST_REQUEST_AT, _GOOGLE_LAST_DISPATCH_AT
    global _GOOGLE_IN_FLIGHT_TOKEN, _GOOGLE_IN_FLIGHT_TARGET_AT
    min_budget = _min_launch_budget_sec() if phase == "pre_launch" else _min_nav_budget_sec()
    effective_token = token if token is not None else object()
    keep_reservation_on_return = token is not None
    slept_once = False
    slot_wait_started_at = time.monotonic()
    max_slot_wait_total = _google_max_slot_wait_sec()

    try:
        while True:
            min_interval = _google_min_interval_sec()
            jitter = _google_jitter_sec()
            stage_label = (
                ("post_slot_wait" if slept_once else "pre_slot")
                if phase == "pre_launch"
                else ("post_dispatch_wait" if slept_once else "pre_goto")
            )
            remaining_slot_wait = max(0.0, max_slot_wait_total - max(0.0, time.monotonic() - slot_wait_started_at))
            lock_err = _try_acquire_google_lock(
                provider,
                deadline,
                stage=stage_label,
                min_budget_sec=min_budget,
                max_wait_cap=remaining_slot_wait,
            )
            if lock_err is not None:
                _release_google_slot(effective_token)
                return lock_err

            sleep_sec = 0.0
            try:
                now_mono = time.monotonic()
                if deadline is not None and (deadline - now_mono) <= min_budget + _DEADLINE_EPSILON_SEC:
                    if _GOOGLE_IN_FLIGHT_TOKEN is effective_token:
                        _GOOGLE_IN_FLIGHT_TOKEN = None
                        _GOOGLE_IN_FLIGHT_TARGET_AT = None
                    return _deadline_exceeded_provider_result(provider, stage=stage_label, deadline=deadline)

                remaining_slot_wait = max(0.0, max_slot_wait_total - max(0.0, now_mono - slot_wait_started_at))
                allowed_wait = (
                    remaining_slot_wait
                    if deadline is None
                    else min(remaining_slot_wait, max(0.0, (deadline - now_mono) - min_budget))
                )

                if (
                    _GOOGLE_IN_FLIGHT_TOKEN is not None
                    and _GOOGLE_IN_FLIGHT_TOKEN is not effective_token
                ):
                    in_flight_at = max(now_mono, float(_GOOGLE_IN_FLIGHT_TARGET_AT or now_mono))
                    projected_wait = (in_flight_at + min_interval) - now_mono
                    if projected_wait > allowed_wait + _DEADLINE_EPSILON_SEC or allowed_wait <= _DEADLINE_EPSILON_SEC:
                        return _pacing_skip_provider_result(
                            provider,
                            retry_after_sec=max(0.001, projected_wait),
                            allowed_wait_sec=allowed_wait,
                            stage="pacing" if phase == "pre_launch" else "dispatch_pacing",
                        )
                    sleep_sec = min(0.02, max(0.001, allowed_wait))
                else:
                    last_at = _effective_google_last_dispatch_at()
                    if (min_interval <= 0.0 and jitter <= 0.0) or last_at is None:
                        wait_sec = 0.0
                    else:
                        sampled_jitter = _sampled_slot_jitter(last_at, jitter)
                        target = last_at + min_interval + sampled_jitter
                        wait_sec = target - now_mono

                    if wait_sec <= _DEADLINE_EPSILON_SEC:
                        if phase == "pre_launch":
                            if keep_reservation_on_return:
                                _GOOGLE_IN_FLIGHT_TOKEN = effective_token
                                _GOOGLE_IN_FLIGHT_TARGET_AT = now_mono
                            elif _GOOGLE_IN_FLIGHT_TOKEN is effective_token:
                                _GOOGLE_IN_FLIGHT_TOKEN = None
                                _GOOGLE_IN_FLIGHT_TARGET_AT = None
                            return None
                        _GOOGLE_LAST_DISPATCH_AT = now_mono
                        _GOOGLE_LAST_REQUEST_AT = now_mono
                        if keep_reservation_on_return:
                            _GOOGLE_IN_FLIGHT_TOKEN = effective_token
                            _GOOGLE_IN_FLIGHT_TARGET_AT = now_mono
                        elif _GOOGLE_IN_FLIGHT_TOKEN is effective_token:
                            _GOOGLE_IN_FLIGHT_TOKEN = None
                            _GOOGLE_IN_FLIGHT_TARGET_AT = None
                        if deadline is not None:
                            _REQUEST_DEADLINE_LOCAL.committed_nav_timeout_ms = max(
                                1, min(PAGE_LOAD_TIMEOUT_SEC * 1000, int((deadline - now_mono) * 1000)),
                            )
                        else:
                            _REQUEST_DEADLINE_LOCAL.committed_nav_timeout_ms = PAGE_LOAD_TIMEOUT_SEC * 1000
                        return None

                    if wait_sec > allowed_wait + _DEADLINE_EPSILON_SEC:
                        if _GOOGLE_IN_FLIGHT_TOKEN is effective_token:
                            _GOOGLE_IN_FLIGHT_TOKEN = None
                            _GOOGLE_IN_FLIGHT_TARGET_AT = None
                        return _pacing_skip_provider_result(
                            provider,
                            retry_after_sec=wait_sec,
                            allowed_wait_sec=allowed_wait,
                            stage="pacing" if phase == "pre_launch" else "dispatch_pacing",
                        )

                    _GOOGLE_IN_FLIGHT_TOKEN = effective_token
                    _GOOGLE_IN_FLIGHT_TARGET_AT = now_mono + wait_sec
                    sleep_sec = wait_sec
            finally:
                _GOOGLE_SEARCH_LOCK.release()

            time.sleep(sleep_sec)
            slept_once = True
    except BaseException:
        _release_google_slot(effective_token)
        raise


def _reserve_or_check_google_slot(
    *,
    provider: str = "cloak",
    deadline: float | None = None,
    token: object | None = None,
) -> Optional[Dict[str, Any]]:
    res = _wait_for_google_direct_slot(
        provider=provider, deadline=deadline, phase="pre_launch", token=token,
    )
    return res if isinstance(res, dict) else None


def _acquire_google_dispatch_gate(
    *,
    provider: str = "cloak",
    deadline: float | None = None,
    token: object | None = None,
) -> Optional[Dict[str, Any]]:
    res = _wait_for_google_direct_slot(
        provider=provider, deadline=deadline, phase="dispatch", token=token,
    )
    return res if isinstance(res, dict) else None


def _commit_google_dispatch_gate(
    *,
    provider: str = "cloak",
    deadline: float | None = None,
    token: object | None = None,
) -> tuple[Optional[Dict[str, Any]], int]:
    """페이지와 드라이버를 설정한 뒤 goto/get 호출 직전에 기한과 발신 슬롯을 한 번에 확정한다."""
    min_nav_budget = _min_nav_budget_sec()
    if deadline is not None and (deadline - time.monotonic()) <= min_nav_budget + _DEADLINE_EPSILON_SEC:
        _release_google_slot(token)
        return _deadline_exceeded_provider_result(provider, stage="pre_goto", deadline=deadline), 1
    _REQUEST_DEADLINE_LOCAL.committed_nav_timeout_ms = None
    gate_skip = _acquire_google_dispatch_gate(provider=provider, deadline=deadline, token=token)
    if isinstance(gate_skip, dict) and gate_skip.get("skipped") is True:
        _release_google_slot(token)
        return gate_skip, 1
    committed_ms = getattr(_REQUEST_DEADLINE_LOCAL, "committed_nav_timeout_ms", None)
    _REQUEST_DEADLINE_LOCAL.committed_nav_timeout_ms = None
    if isinstance(committed_ms, int) and committed_ms >= 1:
        return None, committed_ms
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= min_nav_budget + _DEADLINE_EPSILON_SEC:
            _release_google_slot(token)
            return _deadline_exceeded_provider_result(provider, stage="pre_goto", deadline=deadline), 1
        return None, max(1, min(PAGE_LOAD_TIMEOUT_SEC * 1000, int(remaining * 1000)))
    return None, PAGE_LOAD_TIMEOUT_SEC * 1000


def _blocked_until() -> float:
    active = [until for until in _PROVIDER_BLOCKED_UNTIL.values() if until > time.time()]
    return max(active) if active else 0.0


def _all_providers_blocked() -> bool:
    return all(_provider_blocked(provider) for provider in PROVIDER_ORDER)


def _normalize_link_rows(rows: List[Dict[str, Any]], limit: int, *, engine: str) -> List[Dict[str, str]]:
    results: List[Dict[str, str]] = []
    seen_urls: set[str] = set()
    for row in rows or []:
        if len(results) >= limit:
            break
        if not isinstance(row, dict):
            continue
        raw_href = str(row.get("url") or "")
        href = _clean_naver_url(raw_href) if "naver" in engine else _clean_google_url(raw_href)
        title = str(row.get("title") or "").strip()
        snippet = str(row.get("content") or "").strip()
        if not title or len(title) < 2:
            continue
        if not _is_allowed_result_url(href):
            continue
        if _is_noise_result_row(href, title, snippet, engine=engine):
            continue
        if href in seen_urls:
            continue
        if not snippet and re.search(r"^(http|www\.|https)", title, re.IGNORECASE):
            continue
        seen_urls.add(href)
        results.append(
            {
                "title": title.splitlines()[0].strip(),
                "url": href,
                "content": snippet[:500],
                "engine": engine,
            }
        )
    return results


def _parse_naver_results(page: Any, limit: int) -> List[Dict[str, str]]:
    try:
        rows = page.evaluate(
            """(limit) => {
                const rows = [];
                const seen = new Set();
                const pushRow = (title, url, content) => {
                    const key = url.split('?')[0] + '|' + title.slice(0, 40);
                    if (seen.has(key)) return;
                    seen.add(key);
                    rows.push({title, url, content: (content || '').slice(0, 500)});
                };
                // 2026-11 네이버 새 마크업(sds-comps/fds-web) 카드 경로.
                // SearXNG 쪽 docker/search-core/searxng/engines/naver.py(_general_title_url)와 같은 방식으로
                // headline1 span을 감싼 링크를 결과 URL로 쓰고, 카드 앞의 사이트 프로필 링크는 쓰지 않는다.
                for (const card of document.querySelectorAll('div.fds-web-normal-doc-root')) {
                    if (rows.length >= limit) break;
                    const headline = card.querySelector("span[class*='sds-comps-text-type-headline1']");
                    if (!headline) continue;
                    const title = (headline.innerText || headline.textContent || '').trim().split('\\n')[0].trim();
                    if (!title || title.length < 2) continue;
                    let url = '';
                    for (let node = headline; node && node !== card; node = node.parentElement) {
                        if (node.tagName === 'A') {
                            const h = node.href || '';
                            if (h.startsWith('http') && !h.includes('keep.naver.com')) { url = h; break; }
                        }
                    }
                    if (!url) {
                        const a = card.querySelector("a[href^='http']:not([href*='keep.naver.com'])");
                        url = a ? a.href : '';
                    }
                    if (!url) continue;
                    const body = card.querySelector("span[class*='sds-comps-text-type-body1']");
                    pushRow(title, url, body ? (body.innerText || body.textContent || '').trim() : '');
                }
                const selectors = [
                    'a.link_tit',
                    'a.total_tit',
                    'a.title_link',
                    'a.api_txt_lines.total_tit',
                    'a.link_name',
                    'a.name_link'
                ];
                for (const selector of selectors) {
                    const anchors = Array.from(document.querySelectorAll(selector));
                    for (const a of anchors) {
                        if (rows.length >= limit * 80) break;
                        const href = a.href || '';
                        const title = (a.innerText || a.textContent || '').trim();
                        if (!href || !title || title.length < 2) continue;
                        const key = href + '|' + title;
                        if (seen.has(key)) continue;
                        seen.add(key);
                        let node = a;
                        let snippet = '';
                        for (let i = 0; i < 6 && node; i++) {
                            const text = (node.innerText || node.textContent || '').trim();
                            if (text && text.length > title.length + 10) {
                                snippet = text
                                    .split('\\n')
                                    .map((line) => line.trim())
                                    .filter((line) => {
                                        if (!line || line === title) return false;
                                        if (line.includes('http://') || line.includes('https://')) return false;
                                        if (line.length <= 1) return false;
                                        return true;
                                    })
                                    .join(' ')
                                    .trim();
                                break;
                            }
                            node = node.parentElement;
                        }
                        rows.push({title, url: href, content: snippet});
                    }
                    if (rows.length >= limit) break;
                }
                if (rows.length < limit) {
                    const fallbackAnchors = Array.from(document.querySelectorAll('a[href]'));
                    for (const a of fallbackAnchors) {
                        if (rows.length >= limit * 20) break;
                        if (!a.closest('li.bx, div.total_wrap, div.view_wrap, div.web_wrap, div.api_subject_bx, div.api_txt_lines')) continue;
                        if (a.closest('header, footer, nav, aside, .lnb, .gnb, .api_more_wrap')) continue;
                        const href = a.href || '';
                        const title = (a.innerText || a.textContent || '').trim();
                        if (!href || !title || title.length < 2) continue;
                        const key = href + '|' + title;
                        if (seen.has(key)) continue;
                        seen.add(key);
                        let node = a;
                        let snippet = '';
                        for (let i = 0; i < 6 && node; i++) {
                            const text = (node.innerText || node.textContent || '').trim();
                            if (text && text.length > title.length + 10) {
                                snippet = text
                                    .split('\\n')
                                    .map((line) => line.trim())
                                    .filter((line) => {
                                        if (!line || line === title) return false;
                                        if (line.includes('http://') || line.includes('https://')) return false;
                                        if (line.length <= 1) return false;
                                        return true;
                                    })
                                    .join(' ')
                                    .trim();
                                break;
                            }
                            node = node.parentElement;
                        }
                        rows.push({title, url: href, content: snippet});
                    }
                }
                return rows;
            }""",
            limit,
        )
    except Exception:
        rows = []
    return _normalize_link_rows(rows, limit, engine="headless_naver_playwright")


def _snippet_from_container(container: Any) -> str:
    selectors = [
        "div.VwiC3b",
        "div.IsZvec",
        "span.aCOpRe",
        "div[data-sncf]",
    ]
    for selector in selectors:
        try:
            elems = container.find_elements("css selector", selector)
        except Exception:
            elems = []
        texts = [str(e.text or "").strip() for e in elems if str(e.text or "").strip()]
        if texts:
            return " ".join(texts)[:500]
    try:
        text = str(container.text or "").strip()
    except Exception:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) > 1:
        return " ".join(lines[1:])[:500]
    return ""


def _parse_results(driver: Any, limit: int) -> List[Dict[str, str]]:
    try:
        anchors = driver.find_elements("css selector", "a")
    except Exception:
        anchors = []

    rows: List[Dict[str, Any]] = []
    for anchor in anchors:
        if len(rows) >= limit * 4:
            break
        try:
            href = _clean_google_url(anchor.get_attribute("href") or "")
            title = str(anchor.text or "").strip()
        except Exception:
            continue
        if not title or not href:
            continue

        container = anchor
        for _ in range(4):
            try:
                parent = container.find_element("xpath", "..")
            except Exception:
                break
            container = parent
            try:
                if container.find_elements("css selector", "h3"):
                    break
            except Exception:
                pass

        snippet = _snippet_from_container(container)
        rows.append({"title": title, "url": href, "content": snippet})
    return _normalize_link_rows(rows, limit, engine="headless_google_ucd")


def _parse_playwright_results(page: Any, limit: int) -> List[Dict[str, str]]:
    try:
        rows = page.evaluate(
            """(limit) => {
                const rows = [];
                const anchors = Array.from(document.querySelectorAll('a'));
                for (const a of anchors) {
                    const href = a.href || '';
                    const h3 = a.querySelector('h3');
                    if (!h3) continue;
                    if (rows.length >= limit * 4) break;
                    const title = ((h3 && h3.innerText) || a.innerText || a.textContent || '').trim();
                    if (!href || !title) continue;
                    let node = a;
                    let snippet = '';
                    for (let i = 0; i < 5 && node; i++) {
                        const text = (node.innerText || node.textContent || '').trim();
                        if (text && text.length > title.length + 10) {
                            snippet = text
                                .split('\\n')
                                .map((line) => line.trim())
                                .filter((line) => {
                                    if (!line || line === title) return false;
                                    const lowered = line.toLowerCase();
                                    if (lowered.startsWith('http://') || lowered.startsWith('https://')) return false;
                                    if (line.includes(' › ') || line.includes('://')) return false;
                                    return true;
                                })
                                .join(' ')
                                .trim();
                            break;
                        }
                        node = node.parentElement;
                    }
                    rows.push({title, url: href, content: snippet});
                }
                return rows;
            }""",
            limit,
        )
    except Exception:
        rows = []
    return _normalize_link_rows(rows, limit, engine="headless_google_playwright")


def _response_with_solver(response: dict[str, Any], solver: dict[str, Any]) -> dict[str, Any]:
    """솔버에 개입했을 때만 응답에 요약을 싣는다 — 기본(off)에서는 응답 모양이 그대로다."""
    if solver.get("attempted"):
        response["solver"] = solver
    return response


def _perform_search_cloak(query: str, num_results: int, purpose: str = "", *,
                          deadline: float | None = None) -> dict[str, Any]:
    provider = "cloak"
    if _provider_blocked(provider):
        return _provider_cooldown(provider)
    if deadline is not None and _is_deadline_exceeded(deadline):
        return _deadline_exceeded_provider_result(provider, stage="pre_launch", deadline=deadline)

    slot_token = object()
    slot_skip = _reserve_or_check_google_slot(provider=provider, deadline=deadline, token=slot_token)
    if isinstance(slot_skip, dict) and slot_skip.get("skipped") is True:
        return slot_skip

    prev_deadline = getattr(_REQUEST_DEADLINE_LOCAL, "deadline", None)
    _REQUEST_DEADLINE_LOCAL.deadline = deadline
    try:
        if deadline is not None and _is_deadline_exceeded(deadline):
            return _deadline_exceeded_provider_result(provider, stage="pre_launch", deadline=deadline)

        q = quote_plus(query)
        n = max(1, min(int(num_results or 10), 10))
        url = f"https://www.google.com/search?q={q}&hl=ko&gl=kr&pws=0&num={n}&udm=14"
        launch_args = [
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--lang=ko-KR",
            "--window-size=1365,1800",
        ]
        extra_args = os.getenv("BROWSER_SEARCH_CLOAK_ARGS", "").strip()
        if extra_args:
            launch_args.extend(arg.strip() for arg in extra_args.split() if arg.strip())

        stage = "launch"
        try:
            from cloakbrowser import launch

            if deadline is not None and _is_deadline_exceeded(deadline):
                return _deadline_exceeded_provider_result(provider, stage="post_cloak_init", deadline=deadline)

            browser = launch(
                headless=_env_bool("BROWSER_SEARCH_HEADLESS", True),
                humanize=_env_bool("BROWSER_SEARCH_HUMANIZE", True),
                human_preset=os.getenv("BROWSER_SEARCH_HUMAN_PRESET", "default").strip() or "default",
                timezone="Asia/Seoul",
                locale="ko-KR",
                args=launch_args,
            )
        except Exception as exc:
            return _provider_failure(provider, query, stage, exc)
        page = None
        try:
            if deadline is not None and _is_deadline_exceeded(deadline, min_budget_sec=_min_nav_budget_sec()):
                return _deadline_exceeded_provider_result(provider, stage="post_launch", deadline=deadline)
            stage = "page"
            context = browser.new_context(
                locale="ko-KR",
                timezone_id="Asia/Seoul",
                viewport={"width": 1365, "height": 1800},
                extra_http_headers={
                    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
                },
            )
            if deadline is not None and _is_deadline_exceeded(deadline, min_budget_sec=_min_nav_budget_sec()):
                return _deadline_exceeded_provider_result(provider, stage="pre_goto", deadline=deadline)
            page = context.new_page()
            if deadline is not None and _is_deadline_exceeded(deadline, min_budget_sec=_min_nav_budget_sec()):
                return _deadline_exceeded_provider_result(provider, stage="pre_goto", deadline=deadline)

            initial_ms = _clamped_timeout_ms(deadline)
            page.set_default_timeout(initial_ms)

            gate_skip, nav_timeout_ms = _commit_google_dispatch_gate(
                provider=provider, deadline=deadline, token=slot_token,
            )
            if gate_skip is not None:
                return gate_skip

            stage = "goto"
            try:
                _observe("nav_dispatch", provider=provider)
                response = page.goto(url, wait_until="domcontentloaded", timeout=nav_timeout_ms)
                _navigation_status(response)
            finally:
                _complete_google_dispatch(slot_token)
            wait_ms = _bounded_post_goto_wait_ms(deadline)
            if wait_ms > 0:
                page.wait_for_timeout(wait_ms)
            stage = "read"
            return _finish_google_page(provider, query, page, response, n, engine="headless_google_cloak",
                                       purpose=purpose, deadline=deadline)
        except Exception as exc:
            return _provider_failure(provider, query, stage, exc, page=page)
        finally:
            try:
                _close_browser(browser)
            except Exception:
                pass
    finally:
        _REQUEST_DEADLINE_LOCAL.deadline = prev_deadline
        _release_google_slot(slot_token)


def _perform_search_playwright(query: str, num_results: int, purpose: str = "", *,
                               deadline: float | None = None) -> dict[str, Any]:
    provider = "playwright"
    if _provider_blocked(provider):
        return _provider_cooldown(provider)
    if deadline is not None and _is_deadline_exceeded(deadline):
        return _deadline_exceeded_provider_result(provider, stage="pre_launch", deadline=deadline)

    slot_token = object()
    slot_skip = _reserve_or_check_google_slot(provider=provider, deadline=deadline, token=slot_token)
    if isinstance(slot_skip, dict) and slot_skip.get("skipped") is True:
        return slot_skip

    prev_deadline = getattr(_REQUEST_DEADLINE_LOCAL, "deadline", None)
    _REQUEST_DEADLINE_LOCAL.deadline = deadline
    try:
        if deadline is not None and _is_deadline_exceeded(deadline):
            return _deadline_exceeded_provider_result(provider, stage="pre_launch", deadline=deadline)

        q = quote_plus(query)
        n = max(1, min(int(num_results or 10), 10))
        url = f"https://www.google.com/search?q={q}&hl=ko&gl=kr&pws=0&num={n}&udm=14"
        chrome_binary = os.getenv("BROWSER_SEARCH_CHROME_BINARY", "/usr/bin/chromium")

        stage = "launch"
        try:
            from playwright.sync_api import sync_playwright

            if deadline is not None and _is_deadline_exceeded(deadline):
                return _deadline_exceeded_provider_result(provider, stage="pre_launch", deadline=deadline)

            with sync_playwright() as p:
                if deadline is not None and _is_deadline_exceeded(deadline):
                    return _deadline_exceeded_provider_result(
                        provider, stage="post_playwright_init", deadline=deadline,
                    )
                browser = p.chromium.launch(
                    headless=True,
                    executable_path=chrome_binary or None,
                    args=[
                        "--no-sandbox",
                        "--disable-dev-shm-usage",
                        "--disable-gpu",
                        "--lang=ko-KR",
                        "--window-size=1365,1800",
                    ],
                )
                page = None
                try:
                    if deadline is not None and _is_deadline_exceeded(deadline, min_budget_sec=_min_nav_budget_sec()):
                        return _deadline_exceeded_provider_result(provider, stage="post_launch", deadline=deadline)
                    stage = "page"
                    context = browser.new_context(
                        locale="ko-KR",
                        timezone_id="Asia/Seoul",
                        viewport={"width": 1365, "height": 1800},
                        user_agent=(
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/131.0.0.0 Safari/537.36"
                        ),
                    )
                    if deadline is not None and _is_deadline_exceeded(deadline, min_budget_sec=_min_nav_budget_sec()):
                        return _deadline_exceeded_provider_result(provider, stage="pre_goto", deadline=deadline)
                    page = context.new_page()
                    if deadline is not None and _is_deadline_exceeded(deadline, min_budget_sec=_min_nav_budget_sec()):
                        return _deadline_exceeded_provider_result(provider, stage="pre_goto", deadline=deadline)

                    initial_ms = _clamped_timeout_ms(deadline)
                    page.set_default_timeout(initial_ms)

                    gate_skip, nav_timeout_ms = _commit_google_dispatch_gate(
                        provider=provider, deadline=deadline, token=slot_token,
                    )
                    if gate_skip is not None:
                        return gate_skip

                    stage = "goto"
                    try:
                        _observe("nav_dispatch", provider=provider)
                        response = page.goto(url, wait_until="domcontentloaded", timeout=nav_timeout_ms)
                        _navigation_status(response)
                    finally:
                        _complete_google_dispatch(slot_token)
                    wait_ms = _bounded_post_goto_wait_ms(deadline)
                    if wait_ms > 0:
                        page.wait_for_timeout(wait_ms)
                    stage = "read"
                    return _finish_google_page(
                        provider, query, page, response, n, engine="headless_google_playwright",
                        purpose=purpose, deadline=deadline,
                    )
                except Exception as exc:
                    return _provider_failure(provider, query, stage, exc, page=page)
                finally:
                    _close_browser(browser)
        except Exception as exc:
            return _provider_failure(provider, query, stage, exc)
    finally:
        _REQUEST_DEADLINE_LOCAL.deadline = prev_deadline
        _release_google_slot(slot_token)


def _perform_search_ucd(query: str, num_results: int, *,
                        deadline: float | None = None) -> Dict[str, Any]:
    provider = "ucd"
    if _provider_blocked(provider):
        return _provider_cooldown(provider)
    if deadline is not None and _is_deadline_exceeded(deadline):
        return _deadline_exceeded_provider_result(provider, stage="pre_launch", deadline=deadline)

    slot_token = object()
    slot_skip = _reserve_or_check_google_slot(provider=provider, deadline=deadline, token=slot_token)
    if isinstance(slot_skip, dict) and slot_skip.get("skipped") is True:
        return slot_skip

    prev_deadline = getattr(_REQUEST_DEADLINE_LOCAL, "deadline", None)
    _REQUEST_DEADLINE_LOCAL.deadline = deadline
    try:
        if deadline is not None and _is_deadline_exceeded(deadline):
            return _deadline_exceeded_provider_result(provider, stage="pre_launch", deadline=deadline)

        q = quote_plus(query)
        n = max(1, min(int(num_results or 10), 10))
        url = f"https://www.google.com/search?q={q}&hl=ko&gl=kr&pws=0&num={n}&udm=14"

        stage = "driver"
        driver = None
        try:
            driver = _get_driver()
            if deadline is not None and _is_deadline_exceeded(deadline, min_budget_sec=_min_nav_budget_sec()):
                return _deadline_exceeded_provider_result(provider, stage="post_launch", deadline=deadline)

            if hasattr(driver, "set_page_load_timeout"):
                driver.set_page_load_timeout(max(0.001, _clamped_timeout_ms(deadline) / 1000.0))

            gate_skip, _ = _commit_google_dispatch_gate(
                provider=provider, deadline=deadline, token=slot_token,
            )
            if gate_skip is not None:
                return gate_skip

            stage = "goto"
            try:
                _observe("nav_dispatch", provider=provider)
                driver.get(url)
            finally:
                _complete_google_dispatch(slot_token)
            wait_ms = _bounded_post_goto_wait_ms(deadline)
            if wait_ms > 0:
                time.sleep(wait_ms / 1000.0)
            stage = "read"
            html = driver.page_source or ""
            diagnosis = _diagnose_google_page(driver.current_url or url, html)
            if diagnosis["verdict"] != "ok":
                diagnostic = _record_diagnostic(
                    provider, query, diagnosis["verdict"], stage="classify", diagnosis=diagnosis, html=html, driver=driver,
                )
                if diagnosis["verdict"] == "blocked":
                    _mark_google_direct_blocked()
                    _cleanup_driver()
                    return {"results": [], "blocked": True, "raw_total": 0, "provider": provider, "diagnostic": diagnostic}
                return {
                    "results": [],
                    "blocked": False,
                    "raw_total": 0,
                    "provider": provider,
                    "error": f"{diagnosis['verdict']}_page",
                    "diagnostic": diagnostic,
                }
            stage = "parse"
            results = _parse_results(driver, n)
            if not results:
                return _empty_page_result(provider, query, diagnosis, html, driver=driver)
            return {"results": results, "blocked": False, "raw_total": len(results), "provider": provider}
        except _DeadlineExceededSignal as sig:
            return _deadline_exceeded_provider_result(provider, stage=sig.stage, deadline=deadline)
        except Exception as exc:
            failure = _provider_failure(provider, query, stage, exc, driver=driver)
            _cleanup_driver()
            return failure
    finally:
        _REQUEST_DEADLINE_LOCAL.deadline = prev_deadline
        _release_google_slot(slot_token)


def _filter_naver_static(route):
    if route.request.resource_type in {"stylesheet", "image", "font", "media"}:
        route.abort("blockedbyclient")
    else:
        route.continue_()


def _perform_search_naver(query: str, num_results: int, purpose: str = "", *,
                          deadline: float | None = None) -> dict[str, Any]:
    provider = "naver"
    if _provider_blocked(provider):
        return _provider_cooldown(provider)
    if deadline is not None and _is_deadline_exceeded(deadline):
        return _deadline_exceeded_provider_result(provider, stage="pre_launch", deadline=deadline)

    q = quote_plus(query)
    n = max(1, min(int(num_results or 10), 10))
    url = f"https://search.naver.com/search.naver?where=web&query={q}"
    chrome_binary = os.getenv("BROWSER_SEARCH_CHROME_BINARY", "/usr/bin/chromium")

    prev_deadline = getattr(_REQUEST_DEADLINE_LOCAL, "deadline", None)
    _REQUEST_DEADLINE_LOCAL.deadline = deadline
    stage = "launch"
    try:
        from playwright.sync_api import sync_playwright

        if deadline is not None and _is_deadline_exceeded(deadline):
            return _deadline_exceeded_provider_result(provider, stage="pre_launch", deadline=deadline)

        with sync_playwright() as p:
            if deadline is not None and _is_deadline_exceeded(deadline):
                return _deadline_exceeded_provider_result(
                    provider, stage="post_playwright_init", deadline=deadline,
                )
            browser = p.chromium.launch(
                headless=True, timeout=_clamped_timeout_ms(deadline),
                executable_path=chrome_binary or None,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--lang=ko-KR",
                    "--window-size=1365,1800",
                ],
            )
            page = None
            try:
                if deadline is not None and _is_deadline_exceeded(deadline, min_budget_sec=_min_nav_budget_sec()):
                    return _deadline_exceeded_provider_result(provider, stage="post_launch", deadline=deadline)
                stage = "page"
                context = browser.new_context(
                    locale="ko-KR",
                    timezone_id="Asia/Seoul",
                    viewport={"width": 1365, "height": 1800},
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/147.0.0.0 Safari/537.36"
                    ),
                    extra_http_headers={
                        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
                    },
                )
                try:
                    block_static = solver_bridge.health_snapshot().get("enabled") is False
                except Exception:
                    block_static = False
                if block_static:
                    context.route("**/*", _filter_naver_static)
                if deadline is not None and _is_deadline_exceeded(deadline, min_budget_sec=_min_nav_budget_sec()):
                    return _deadline_exceeded_provider_result(provider, stage="pre_goto", deadline=deadline)
                page = context.new_page()
                if deadline is not None and _is_deadline_exceeded(deadline, min_budget_sec=_min_nav_budget_sec()):
                    return _deadline_exceeded_provider_result(provider, stage="pre_goto", deadline=deadline)

                initial_ms = _clamped_timeout_ms(deadline)
                page.set_default_timeout(initial_ms)
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= _min_nav_budget_sec() + _DEADLINE_EPSILON_SEC:
                        return _deadline_exceeded_provider_result(provider, stage="pre_goto", deadline=deadline)
                    nav_timeout_ms = max(1, min(PAGE_LOAD_TIMEOUT_SEC * 1000, int(remaining * 1000)))
                else:
                    nav_timeout_ms = PAGE_LOAD_TIMEOUT_SEC * 1000
                stage = "goto"
                _observe("nav_dispatch", provider=provider)
                response = page.goto(url, wait_until="domcontentloaded", timeout=nav_timeout_ms)
                _navigation_status(response)
                wait_ms = _bounded_post_goto_wait_ms(deadline)
                if wait_ms > 0:
                    page.wait_for_timeout(wait_ms)
                stage = "read"
                if deadline is not None and _is_deadline_exceeded(deadline, min_budget_sec=0):
                    return _deadline_exceeded_provider_result(provider, stage=stage, deadline=deadline)
                html = page.content()
                if deadline is not None and _is_deadline_exceeded(deadline, min_budget_sec=0):
                    return _deadline_exceeded_provider_result(provider, stage="parse", deadline=deadline)
                diagnosis = _diagnose_naver_page(page.url, html, getattr(response, "status", None))
                if diagnosis["verdict"] == "blocked":
                    diagnostic = _record_diagnostic(
                        provider, query, "blocked", stage="classify", diagnosis=diagnosis, html=html, page=page,
                    )
                    return _finish_blocked_page(
                        provider, query, page, diagnostic, purpose=purpose, deadline=deadline,
                        parse=lambda: _parse_naver_results(page, n),
                    )
                stage = "parse"
                if deadline is not None and _is_deadline_exceeded(deadline, min_budget_sec=0):
                    return _deadline_exceeded_provider_result(provider, stage=stage, deadline=deadline)
                results = _parse_naver_results(page, n)
                if not results:
                    return _empty_page_result(provider, query, diagnosis, html, page=page)
                return {
                    "results": results,
                    "blocked": False,
                    "raw_total": len(results),
                    "provider": provider,
                }
            except Exception as exc:
                return _provider_failure(provider, query, stage, exc, page=page)
            finally:
                _close_browser(browser)
    except Exception as exc:
        return _provider_failure(provider, query, stage, exc)
    finally:
        _REQUEST_DEADLINE_LOCAL.deadline = prev_deadline


def _resolve_request_deadline(budget_sec: float | None, *, solver_enabled: bool = False,
                              bridge_deadline_unix_ns: int | None = None) -> float:
    if type(budget_sec) is bool or isinstance(budget_sec, bool):
        raise TypeError("budget_sec must not be a boolean")
    max_sec = _request_max_sec()
    if budget_sec is None:
        effective_sec = max_sec
    elif solver_enabled:
        effective_sec = float(budget_sec)
    else:
        effective_sec = min(float(budget_sec), max_sec)
    now = time.monotonic()
    if bridge_deadline_unix_ns is not None:
        if type(bridge_deadline_unix_ns) is not int or bridge_deadline_unix_ns <= 0:
            raise ValueError("expected a positive integer bridge deadline")
        effective_sec = min(effective_sec, (bridge_deadline_unix_ns - time.time_ns()) / 1e9 - 0.5)
    return now + max(0.0, effective_sec)


def _perform_search(query: str, num_results: int, purpose: str = "", *,
                    deadline: float | None = None) -> dict[str, Any]:
    if deadline is None:
        deadline = time.monotonic() + _request_max_sec()
    prev_deadline = getattr(_REQUEST_DEADLINE_LOCAL, "deadline", None)
    _REQUEST_DEADLINE_LOCAL.deadline = deadline
    try:
        return _perform_search_inner(query, num_results, purpose=purpose, deadline=deadline)
    finally:
        _REQUEST_DEADLINE_LOCAL.deadline = prev_deadline


def _perform_search_inner(query: str, num_results: int, purpose: str = "", *,
                          deadline: float | None = None) -> dict[str, Any]:
    if deadline is not None and _is_deadline_exceeded(deadline) and PROVIDER_ORDER:
        first_provider = PROVIDER_ORDER[0]
        exceeded = _deadline_exceeded_provider_result(first_provider, stage="pre_launch", deadline=deadline)
        diag = exceeded.pop("diagnostic", None)
        return {
            "results": [],
            "blocked": False,
            "blocked_providers": [],
            "raw_total": 0,
            "errors": [f"{first_provider}:deadline_exceeded"],
            "diagnostics": [diag] if isinstance(diag, dict) else [],
            "cached": False,
            "skipped": True,
            "deadline_exceeded": True,
            "error": f"{first_provider}:deadline_exceeded",
        }
    if _all_providers_blocked():
        return {
            "results": [],
            "blocked": True,
            "raw_total": 0,
            "cached": False,
            "error": "all_providers_cooldown",
            "diagnostics": [
                {"outcome": "cooldown", "providers": list(PROVIDER_ORDER), "blocked_until": _blocked_until()}
            ],
        }

    errors: List[str] = []
    blocked_providers: List[str] = []
    diagnostics: List[Dict[str, Any]] = []
    last_solver: dict[str, Any] = {}
    skipped_providers: List[str] = []
    deadline_hit = False
    for idx, provider in enumerate(PROVIDER_ORDER):
        if deadline is not None and _is_deadline_exceeded(deadline):
            stage = "pre_launch" if idx == 0 else "provider_transition"
            exceeded = _deadline_exceeded_provider_result(provider, stage=stage, deadline=deadline)
            diag = exceeded.pop("diagnostic", None)
            if isinstance(diag, dict):
                diagnostics.append(diag)
            errors.append(f"{provider}:deadline_exceeded")
            deadline_hit = True
            break
        if provider == "cloak":
            result = _perform_search_cloak(query, num_results, purpose, deadline=deadline)
        elif provider == "playwright":
            result = _perform_search_playwright(query, num_results, purpose, deadline=deadline)
        elif provider == "ucd":
            result = _perform_search_ucd(query, num_results, deadline=deadline)
        elif provider == "naver":
            result = _perform_search_naver(query, num_results, purpose, deadline=deadline)
        else:
            continue
        if result.get("solver"):
            last_solver = result["solver"]
        diagnostic = result.pop("diagnostic", None)
        if isinstance(diagnostic, dict):
            diagnostics.append(diagnostic)
        if result.get("deadline_exceeded"):
            errors.append(f"{result.get('provider') or provider}:deadline_exceeded")
            deadline_hit = True
            break
        if result.get("skipped"):
            skipped_providers.append(provider)
            continue
        if result.get("blocked"):
            blocked_providers.append(str(result.get("provider") or provider))
            has_later_non_google = any(
                later not in GOOGLE_DIRECT_PROVIDERS
                for later in PROVIDER_ORDER[PROVIDER_ORDER.index(provider) + 1 :]
            )
            if provider in GOOGLE_DIRECT_PROVIDERS and not has_later_non_google:
                break
            continue
        if result.get("timeout"):
            errors.append(f"{provider}:timeout")
            continue
        if result.get("error"):
            errors.append(f"{result.get('provider') or provider}:{result.get('error')}")
            continue
        if result.get("results"):
            result["cached"] = False
            if skipped_providers:
                result["skipped_providers"] = skipped_providers
            result["blocked_providers"] = blocked_providers
            result["errors"] = errors
            result["diagnostics"] = diagnostics
            return _response_with_solver(result, last_solver)
        # 앞선 제공자에서 실패했다면 그 내역도 모두 남긴다.
        if errors or not _clean_empty_page(diagnostic):
            errors.append(f"{result.get('provider') or provider}:empty")
    active_provider_count = len(PROVIDER_ORDER)
    direct_google_blocked = any(provider in GOOGLE_DIRECT_PROVIDERS for provider in blocked_providers)

    payload: Dict[str, Any] = {
        "results": [],
        "blocked": bool(blocked_providers) and (direct_google_blocked or len(blocked_providers) >= active_provider_count),
        "blocked_providers": blocked_providers,
        "raw_total": 0,
        "errors": errors,
        "diagnostics": diagnostics,
        "cached": False,
    }
    if skipped_providers or deadline_hit:
        payload["skipped"] = True
    if deadline_hit:
        payload["deadline_exceeded"] = True
    if errors:
        # 브리지는 단수 error를 headless_error로 옮기고, search()는 error가 있으면 캐시하지 않는다.
        payload["error"] = "; ".join(errors)[:500]
    return _response_with_solver(payload, last_solver)


def _search_result(request, state):
    query = request.query.strip()
    if not query:
        return {"results": [], "blocked": False, "raw_total": 0, "skipped": True}
    n = max(1, min(int(request.num_results or 10), 10))
    purpose = request.purpose
    solver_enabled = _is_solver_enabled()
    deadline = _resolve_request_deadline(request.budget_sec, solver_enabled=solver_enabled,
                                         bridge_deadline_unix_ns=request.bridge_deadline_unix_ns)
    bypass = (request.canary_bypass_cache and request.query == "전지적 독자 시점"
              and request.num_results == 5 and purpose == "official_title_verify"
              and re.fullmatch(r"w50-canary-[A-Za-z0-9_-]+", request.run_id or ""))
    key = _cache_key(query, n, purpose, solver_enabled=solver_enabled)
    if not bypass and not _is_deadline_exceeded(deadline):
        cached = _cache_get(key)
        if cached is not None:
            cached["cached"] = True
            cached.pop("solver", None)
            return cached
    result = dict(_perform_search(query, n, purpose=purpose, deadline=deadline))
    result["nav_http_status"] = state.get("nav_http_status", result.get("nav_http_status"))
    if (not bypass and state["cleanup_ok"] and result.get("results")
            and not any(result.get(k) for k in ("blocked", "error", "skipped", "deadline_exceeded", "timeout"))):
        _cache_put(key, {k: v for k, v in result.items() if k not in {"attempt_id", "search_request_id", "run_id"}})
    return result


@app.post("/search")
def search(request: BrowserSearchRequest) -> Dict[str, Any]:
    started = monotonic_ns()
    budget = request.budget_sec if request.budget_sec is not None else _request_max_sec()
    context = dict(origin=request.origin or "direct", shard=request.shard or "local", run_id=request.run_id,
                   attempt_id=request.attempt_id or uuid.uuid4().hex,
                   search_request_id=request.search_request_id or uuid.uuid4().hex,
                   deadline_unix_ns=request.bridge_deadline_unix_ns or time_ns() + int(budget * 1e9),
                   budget_ms=round(budget * 1000))
    state = dict(context=context, cleanup_ok=True, evidence_ids=[], stage="start", error_type=None)
    previous = getattr(_REQUEST_DEADLINE_LOCAL, "audit", None)
    _REQUEST_DEADLINE_LOCAL.audit = state
    outcome = "error"
    result = {}
    try:
        _observe("start")
        result = dict(_search_result(request, state))
        rows = result.get("results") or []
        diagnostics = result.get("diagnostics") or []
        last = diagnostics[-1] if diagnostics else {}
        provider = result.get("provider") or last.get("provider") or state.get("provider") or next(iter(PROVIDER_ORDER), None)
        timeout = bool(result.get("timeout") or re.search(r"timeout|timed out", str(
            result.get("errors") or result.get("error") or ""), re.I))
        degraded = (not state["cleanup_ok"] or timeout
                    or (not rows and not _clean_empty_page(last))
                    or any(result.get(key) for key in (
                        "blocked", "blocked_providers", "skipped", "skipped_providers",
                        "error", "errors", "deadline_exceeded")))
        engine = result.get("engine") or (rows[0].get("engine") if rows else None)
        result.update(provider=provider, engine=engine,
                      cached=bool(result.get("cached")), degraded=degraded, timeout=timeout,
                      cleanup_ok=state["cleanup_ok"], deadline_exceeded=bool(result.get("deadline_exceeded")),
                      nav_http_status=result.get("nav_http_status"), attempt_id=context["attempt_id"],
                      search_request_id=context["search_request_id"], run_id=context["run_id"])
        if degraded:
            outcome = next((key for key in ("deadline_exceeded", "timeout", "blocked", "skipped")
                            if result.get(key)), "error")
        else:
            outcome = "cached" if result["cached"] else "success" if rows else "empty"
        state["stage"] = last.get("stage") or ("complete" if rows else state["stage"])
        if outcome == "deadline_exceeded":
            state["error_type"] = "deadline_exceeded"
        return result
    except BaseException as exc:
        state["error_type"] = type(exc).__name__
        outcome = "cancel" if type(exc).__name__ == "CancelledError" else "error"
        raise
    finally:
        _REQUEST_DEADLINE_LOCAL.audit = previous
        _audit_event(context, "terminal", outcome=outcome, provider=result.get("provider"),
                     cached=bool(result.get("cached")), results_count=len(result.get("results") or []),
                     stage=state["stage"], error_type=state["error_type"], evidence_ids=state["evidence_ids"],
                     elapsed_ms=(monotonic_ns() - started) / 1e6, cleanup_ok=state["cleanup_ok"],
                     degraded=result.get("degraded", True), deadline_exceeded=bool(result.get("deadline_exceeded")),
                     timeout=bool(result.get("timeout")))


@app.get("/healthz")
def healthz() -> Dict[str, Any]:
    blocked_until = _blocked_until()
    with _DIAGNOSTIC_LOCK:
        diagnostic_counts = dict(_DIAGNOSTIC_COUNTS)
        last_diagnostic = dict(_LAST_DIAGNOSTIC)
    return {
        "status": "blocked" if blocked_until else "ok",
        "blocked_until": blocked_until,
        "provider_blocked_until": dict(_PROVIDER_BLOCKED_UNTIL),
        "providers": list(PROVIDER_ORDER),
        "google_direct_min_interval_sec": _google_min_interval_sec(),
        "google_direct_jitter_sec": _google_jitter_sec(),
        "google_direct_max_slot_wait_sec": _google_max_slot_wait_sec(),
        "request_max_sec": _request_max_sec(),
        "min_launch_budget_sec": _min_launch_budget_sec(),
        "block_cooldown_sec": _block_cooldown_sec(),
        "cache_size": len(_CACHE),
        "audit_v2": _audit_snapshot(),
        "driver_alive": _DRIVER is not None,
        "evidence_dir": _evidence_dir() or None,
        "diagnostic_counts": diagnostic_counts,
        "last_diagnostic": last_diagnostic,
        "solver": solver_bridge.health_snapshot(),
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8765)
