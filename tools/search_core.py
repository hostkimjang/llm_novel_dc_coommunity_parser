#!/usr/bin/env python3
"""검색 코어(SearXNG) 버전을 점검하고, 새 버전을 옆 포트에서 운영 버전과 비교한 뒤 통과할 때만 올린다.

사용법과 판정 기준은 docs/search_stack.md의 "검색 코어 업그레이드" 절에 있다.

    python tools/search_core.py status
    python tools/search_core.py upgrade                 # 새 버전 확인, 비교, 통과하면 승격
    python tools/search_core.py upgrade --no-promote    # 비교까지만
    python tools/search_core.py canary --url http://127.0.0.1:19000
    python tools/search_core.py rollback                # compose에 기록된 직전 버전으로 되돌림
    python tools/search_core.py sync-shards             # 실행 중인 WARP shard SearXNG를 고정 버전으로 다시 만듦

표준 라이브러리만 쓴다. 저장소 가상환경이 없어도 실행할 수 있게 하려는 것이다.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import secrets
import statistics
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
CORE_DIR = REPO_ROOT / "docker" / "search-core"
COMPOSE_PATH = CORE_DIR / "compose.yml"
SETTINGS_PATH = CORE_DIR / "searxng" / "settings.yml"
ENV_PATH = CORE_DIR / ".env"
CANARY_PATH = CORE_DIR / "canary_queries.json"
NAVER_PATCH_PATH = CORE_DIR / "searxng" / "engines" / "naver.py"
REPORT_ROOT = REPO_ROOT / "out" / "search_core_upgrades"

IMAGE_REPO = "searxng/searxng"
SERVICE_NAME = "searchxng"
PROD_CONTAINER = os.getenv("SEARCH_CORE_PROD_CONTAINER", "novel-research-233b-20260906-searchxng-1")
PROD_URL = os.getenv("SEARCH_CORE_PROD_URL", "http://127.0.0.1:19000")
BRIDGE_CONTAINER = os.getenv("SEARCH_CORE_BRIDGE_CONTAINER", "novel-current-followup-20261013-bridge-1")
BRIDGE_URL = os.getenv("SEARCH_CORE_BRIDGE_URL", "http://127.0.0.1:3354")
DEFAULT_TRIAL_PORT = 19090
# WARP shard(tools/warp_shards.py)의 SearXNG도 같은 고정 이미지·설정을 쓴다. 승격·되돌리기 뒤 함께 다시 만든다.
SHARD_PROJECT = os.getenv("SEARCH_CORE_SHARD_PROJECT", "warp-shards")
SHARD_COMPOSE_PATH = REPO_ROOT / "docker-compose.warp-shards.generated.yml"
SHARD_SEARXNG_SERVICE_RE = re.compile(r"^searchxng-(\d+)$")
SHARD_CANARY_QUERIES = 3
# 2026-11-17 이전 운영 이미지. 이 버전은 다른 worktree의 naver.py 패치와 함께 쓰였다.
LEGACY_DIGEST = "sha256:37c616a774b90fb5df9239eb143f1b11866ddf7b830cd1ebcca6ba11b38cc2bf"

ENGINES: Tuple[str, ...] = ("google", "bing", "naver", "google cse")
# 판정에는 운영에서 결과를 내는 엔진만 쓴다. google은 운영 설정에서 비활성이라 시험 컨테이너에서만 관찰한다.
GATED_ENGINES: Tuple[str, ...] = ("bing", "naver")
PROBE_ENGINES: Tuple[str, ...] = ("google",)
# google cse는 2026-11-18부터 shard bridge의 보조 엔진(MCP_SEARCH_OPTIONAL_ENGINES)이다.
# WARP 출구가 몰리면 429로 정지되므로 판정에는 쓰지 않고 적중·오류만 보고서에 남긴다.
OBSERVED_ENGINES: Tuple[str, ...] = ("google cse",)
ENGINE_PATH_IN_IMAGE = "/usr/local/searxng/searx/engines"
LANGUAGE = "ko-KR"
OFFICIAL_HOSTS = (
    "novelpia.com",
    "munpia.com",
    "series.naver.com",
    "novel.naver.com",
    "page.kakao.com",
    "ridibooks.com",
    "joara.com",
)
HUB_TAGS_URL = "https://hub.docker.com/v2/repositories/searxng/searxng/tags?page_size=50&ordering=last_updated"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)
BRIDGE_SMOKE_QUERIES: Tuple[Tuple[str, str], ...] = (
    ("죽었다 깨어도 수선 노벨피아", "platform_title_search"),
    ("망겜의 성기사", "official_title_verify"),
)
PIPELINE_MARKERS = ("expert_main.py",)

DATED_TAG_RE = re.compile(r"^(\d{4})\.(\d{1,2})\.(\d{1,2})-([0-9a-f]{7,40})$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
PIN_RE = re.compile(r"^(?P<indent>[ \t]*)image:[ \t]*(?P<ref>searxng/searxng\S*)[ \t]*$", re.M)
PREV_RE = re.compile(r"^(?P<indent>[ \t]*)# previous-image:[ \t]*(?P<ref>\S*)[ \t]*$", re.M)
_FRACTION_RE = re.compile(r"\.\d+")
_NORM_DROP_RE = re.compile(r"[^0-9a-z\uac00-\ud7a3]+")
_GOOGLE_INACTIVE_RE = re.compile(r"(- name: google[ \t]*\n[ \t]+inactive:[ \t]*)true")
_UPSTREAM_SHA_RE = re.compile(r"^# 업스트림 SHA256: ([0-9a-f]{64})", re.M)

VERDICT_TEXT = {
    "SKIP": "새 버전이 없어 비교하지 않았습니다.",
    "DEFER": "파이프라인 실행 중이라 비교와 교체를 미뤘습니다.",
    "HOLD": "후보 버전이 기준을 넘지 못해 운영 버전을 유지했습니다.",
    "PASS_NO_PROMOTE": "후보 버전이 기준을 넘었지만 요청에 따라 승격하지 않았습니다.",
    "PROMOTED": "후보 버전을 운영에 올렸습니다.",
    "ROLLED_BACK": "승격 뒤 확인이 실패해 이전 버전으로 되돌렸습니다.",
    "ERROR": "도구 실행 중 오류가 났습니다.",
}


# ---------------------------------------------------------------------------
# 이미지 고정값
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ImageRef:
    repo: str
    tag: str
    digest: str

    @property
    def ref(self) -> str:
        if self.tag:
            return f"{self.repo}:{self.tag}@{self.digest}"
        return f"{self.repo}@{self.digest}"

    @property
    def short(self) -> str:
        return f"{self.tag or '(태그 없음)'} ({self.digest[7:19]})"

    @classmethod
    def parse(cls, text: str) -> "ImageRef":
        raw = (text or "").strip()
        if "@" not in raw:
            raise ValueError(f"digest가 없는 이미지 참조는 쓰지 않습니다: {raw!r}")
        name, digest = raw.split("@", 1)
        if not DIGEST_RE.match(digest):
            raise ValueError(f"digest 형식이 맞지 않습니다: {digest!r}")
        repo, tag = name, ""
        if ":" in name.rsplit("/", 1)[-1]:
            repo, tag = name.rsplit(":", 1)
        if not repo:
            raise ValueError(f"이미지 이름이 없습니다: {raw!r}")
        return cls(repo=repo, tag=tag, digest=digest)


def read_pins(text: str) -> Tuple[ImageRef, Optional[ImageRef]]:
    """compose 본문에서 운영 이미지와 직전 이미지를 읽는다."""
    pins = list(PIN_RE.finditer(text))
    if len(pins) != 1:
        raise ValueError(f"searxng/searxng image 줄이 하나여야 하는데 {len(pins)}개입니다.")
    previous_lines = list(PREV_RE.finditer(text))
    if len(previous_lines) != 1:
        raise ValueError(f"'# previous-image:' 줄이 하나여야 하는데 {len(previous_lines)}개입니다.")
    current = ImageRef.parse(pins[0].group("ref"))
    previous_raw = previous_lines[0].group("ref").strip()
    previous = ImageRef.parse(previous_raw) if previous_raw else None
    return current, previous


def write_pins(text: str, current: ImageRef, previous: Optional[ImageRef]) -> str:
    """image 줄과 previous-image 줄만 바꾼 compose 본문을 돌려준다."""
    read_pins(text)
    updated = PIN_RE.sub(lambda m: f"{m.group('indent')}image: {current.ref}", text, count=1)
    previous_value = previous.ref if previous else ""
    return PREV_RE.sub(
        lambda m: f"{m.group('indent')}# previous-image: {previous_value}".rstrip(),
        updated,
        count=1,
    )


def read_text_keep_newlines(path: Path) -> Tuple[str, str]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        raw = handle.read()
    newline = "\r\n" if "\r\n" in raw else "\n"
    return raw.replace("\r\n", "\n"), newline


def write_text_with_newlines(path: Path, text: str, newline: str) -> None:
    data = text.replace("\n", newline) if newline != "\n" else text
    temp_path = path.with_name(path.name + ".tmp")
    with temp_path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(data)
    os.replace(temp_path, path)


def ensure_env_file(path: Path = ENV_PATH) -> bool:
    """SEARXNG_SECRET이 든 로컬 .env를 준비한다. 새로 썼으면 True를 돌려준다."""
    line = f"SEARXNG_SECRET={secrets.token_hex(32)}\n"
    if path.exists():
        current = path.read_text(encoding="utf-8")
        if re.search(r"^SEARXNG_SECRET=\S+", current, re.M):
            return False
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            if current and not current.endswith("\n"):
                handle.write("\n")
            handle.write(line)
        return True
    path.parent.mkdir(parents=True, exist_ok=True)
    header = "# tools/search_core.py가 만든 로컬 비밀값입니다. Git에 올리지 않습니다.\n"
    path.write_text(header + line, encoding="utf-8", newline="\n")
    return True


# ---------------------------------------------------------------------------
# Docker Hub 태그
# ---------------------------------------------------------------------------


def fetch_hub_tags(url: str = HUB_TAGS_URL, timeout: float = 20.0) -> List[Dict[str, Any]]:
    request = urllib.request.Request(url, headers={"User-Agent": "search-core-tool/1"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return list(payload.get("results") or [])


def parse_hub_time(value: str) -> Optional[dt.datetime]:
    text = (value or "").strip()
    if not text:
        return None
    text = text.replace("Z", "+00:00")
    for candidate in (text, _FRACTION_RE.sub("", text, count=1)):
        try:
            parsed = dt.datetime.fromisoformat(candidate)
        except ValueError:
            continue
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)
    return None


def select_latest_dated_tag(
    tags: Sequence[Mapping[str, Any]],
    *,
    now: dt.datetime,
    min_age_hours: float,
    repo: str = IMAGE_REPO,
) -> Optional[ImageRef]:
    """날짜형 태그(예: 2026.11.17-cf3c20177) 가운데 min_age_hours보다 오래된 최신 태그를 고른다.

    latest 같은 움직이는 태그는 고르지 않는다. 같은 날짜에 태그가 여러 개면 Docker Hub의
    last_updated가 늦은 쪽을 고른다.
    """
    best: Optional[Tuple[Tuple[int, int, int, dt.datetime], ImageRef]] = None
    for item in tags:
        name = str(item.get("name") or "")
        digest = str(item.get("digest") or "")
        match = DATED_TAG_RE.match(name)
        if not match or not DIGEST_RE.match(digest):
            continue
        updated = parse_hub_time(str(item.get("last_updated") or ""))
        if updated is None:
            continue
        if (now - updated).total_seconds() < min_age_hours * 3600:
            continue
        key = (int(match.group(1)), int(match.group(2)), int(match.group(3)), updated)
        if best is None or key > best[0]:
            best = (key, ImageRef(repo=repo, tag=name, digest=digest))
    return best[1] if best else None


# ---------------------------------------------------------------------------
# Docker와 프로세스
# ---------------------------------------------------------------------------


def run_cmd(args: Sequence[str], *, timeout: float = 600.0, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        list(args),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"명령 실패(exit {proc.returncode}): {' '.join(args)}\n{detail[-2000:]}")
    return proc


def inspect_object(kind: str, name: str) -> Optional[Dict[str, Any]]:
    proc = run_cmd(["docker", kind, "inspect", name], check=False, timeout=60)
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        return None
    return data[0] if isinstance(data, list) and data else None


def image_digests(image: str) -> List[str]:
    info = inspect_object("image", image)
    if not info:
        return []
    found: List[str] = []
    image_id = str(info.get("Id") or "")
    if DIGEST_RE.match(image_id):
        found.append(image_id)
    for entry in info.get("RepoDigests") or []:
        digest = str(entry).split("@", 1)[-1]
        if DIGEST_RE.match(digest) and digest not in found:
            found.append(digest)
    return found


def container_summary(name: str) -> Dict[str, Any]:
    info = inspect_object("container", name)
    if not info:
        return {"name": name, "exists": False, "running": False}
    state = info.get("State") or {}
    config = info.get("Config") or {}
    labels = config.get("Labels") or {}
    env = config.get("Env") or []
    version = next((item.split("=", 1)[1] for item in env if item.startswith("__SEARXNG_VERSION=")), "")
    image_id = str(info.get("Image") or "")
    return {
        "name": name,
        "exists": True,
        "running": bool(state.get("Running")),
        "status": state.get("Status"),
        "id": str(info.get("Id") or "")[:12],
        "image": config.get("Image"),
        "image_id": image_id,
        "image_digests": image_digests(image_id) if image_id else [],
        "version": version,
        "compose_project": labels.get("com.docker.compose.project", ""),
        "compose_config_files": labels.get("com.docker.compose.project.config_files", ""),
        "compose_working_dir": labels.get("com.docker.compose.project.working_dir", ""),
    }


def compose(
    *args: str,
    files: Optional[Sequence[Path]] = None,
    project: Optional[str] = None,
    project_dir: Optional[str] = None,
    timeout: float = 600.0,
) -> subprocess.CompletedProcess:
    command = ["docker", "compose", "--ansi", "never"]
    if project:
        command += ["-p", project]
    if project_dir:
        command += ["--project-directory", project_dir]
    for path in files or [COMPOSE_PATH]:
        command += ["-f", str(path)]
    command += list(args)
    return run_cmd(command, timeout=timeout)


def _uses_tracked_compose(summary: Mapping[str, Any]) -> bool:
    files = str(summary.get("compose_config_files") or "").lower().replace("\\", "/")
    return str(COMPOSE_PATH).lower().replace("\\", "/") in files


def restore_from_compose_labels(summary: Mapping[str, Any]) -> bool:
    """컨테이너를 만든 원래 compose 파일로 서비스를 다시 만든다. 파일이 없으면 False."""
    files = [item.strip() for item in str(summary.get("compose_config_files") or "").split(",") if item.strip()]
    project = str(summary.get("compose_project") or "")
    if not files or not project or not all(Path(item).exists() for item in files):
        return False
    compose(
        "up",
        "-d",
        "--no-deps",
        SERVICE_NAME,
        files=[Path(item) for item in files],
        project=project,
        project_dir=str(summary.get("compose_working_dir") or "") or None,
    )
    return True


_PS_SCRIPT = (
    "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
    "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine } | "
    "Select-Object ProcessId, CommandLine | ConvertTo-Json -Compress"
)


def list_processes() -> Optional[List[Tuple[int, str]]]:
    try:
        if os.name == "nt":
            proc = run_cmd(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _PS_SCRIPT], timeout=90)
            payload = json.loads((proc.stdout or "").lstrip("\ufeff").strip() or "[]")
            if isinstance(payload, dict):
                payload = [payload]
            return [(int(item.get("ProcessId") or 0), str(item.get("CommandLine") or "")) for item in payload]
        proc = run_cmd(["ps", "-eo", "pid=,args="], timeout=30)
        rows: List[Tuple[int, str]] = []
        for line in (proc.stdout or "").splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2 and parts[0].isdigit():
                rows.append((int(parts[0]), parts[1]))
        return rows
    except Exception:
        return None


def find_pipeline_processes(rows: Sequence[Tuple[int, str]], own_pid: Optional[int] = None) -> List[Dict[str, Any]]:
    own = os.getpid() if own_pid is None else own_pid
    found: List[Dict[str, Any]] = []
    for pid, command in rows:
        if pid == own:
            continue
        lowered = command.lower().replace("\\", "/")
        if any(marker in lowered for marker in PIPELINE_MARKERS):
            found.append({"pid": pid, "command": command[:300]})
    return found


def pipeline_guard() -> Dict[str, Any]:
    """검색 스택을 쓰는 파이프라인 실행이 있는지 본다. 확인하지 못하면 실행 중으로 본다."""
    rows = list_processes()
    if rows is None:
        return {"ok": False, "reason": "프로세스 목록을 읽지 못해 실행 중인 파이프라인이 없는지 확인하지 못했습니다.", "processes": []}
    found = find_pipeline_processes(rows)
    if found:
        return {"ok": False, "reason": f"expert_main 프로세스 {len(found)}개가 실행 중입니다.", "processes": found}
    return {"ok": True, "reason": "", "processes": []}


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _local_request(
    url: str,
    *,
    data: Optional[bytes] = None,
    headers: Optional[Mapping[str, str]] = None,
    timeout: float = 20.0,
) -> Tuple[int, bytes]:
    request = urllib.request.Request(
        url,
        data=data,
        headers=dict(headers or {}),
        method="POST" if data is not None else "GET",
    )
    with _LOCAL_OPENER.open(request, timeout=timeout) as response:
        return response.status, response.read()


def wait_http_ok(url: str, timeout_sec: float) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            status, _ = _local_request(url, timeout=5.0)
            if status == 200:
                return True
        except Exception:
            pass
        time.sleep(1.0)
    return False


def wait_healthy(base_url: str, timeout_sec: float = 90.0) -> bool:
    return wait_http_ok(f"{base_url.rstrip('/')}/healthz", timeout_sec)


def searx_search(
    base_url: str,
    query: str,
    *,
    engines: Sequence[str] = ENGINES,
    timeout: float = 20.0,
) -> Dict[str, Any]:
    """bridge와 같은 파라미터로 SearXNG JSON 검색을 한 번 보낸다."""
    params = {
        "q": query,
        "format": "json",
        "safesearch": "0",
        "pageno": "1",
        "language": LANGUAGE,
        "engines": ",".join(engines),
    }
    url = f"{base_url.rstrip('/')}/search?{urllib.parse.urlencode(params)}"
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "application/json",
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
        "X-Forwarded-For": "127.0.0.1",
        "X-Real-IP": "127.0.0.1",
    }
    started = time.monotonic()
    try:
        status, body = _local_request(url, headers=headers, timeout=timeout)
        data = json.loads(body.decode("utf-8", "replace"))
        return {"ok": True, "status": status, "elapsed_ms": _elapsed_ms(started), "data": data}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "status": exc.code, "elapsed_ms": _elapsed_ms(started), "error": f"HTTP {exc.code}"}
    except Exception as exc:  # 연결 실패, 타임아웃, JSON 오류
        return {"ok": False, "status": None, "elapsed_ms": _elapsed_ms(started), "error": f"{type(exc).__name__}: {exc}"[:300]}


def _elapsed_ms(started: float) -> int:
    return int(round((time.monotonic() - started) * 1000))


# ---------------------------------------------------------------------------
# 카나리아 평가
# ---------------------------------------------------------------------------


def normalize_text(value: str) -> str:
    return _NORM_DROP_RE.sub("", unicodedata.normalize("NFKC", value or "").lower())


def result_engines(item: Mapping[str, Any]) -> List[str]:
    engines = item.get("engines")
    if isinstance(engines, list) and engines:
        return [str(engine) for engine in engines]
    engine = item.get("engine")
    return [str(engine)] if engine else []


def unresponsive_engines(data: Mapping[str, Any]) -> Dict[str, str]:
    found: Dict[str, str] = {}
    for entry in data.get("unresponsive_engines") or []:
        if isinstance(entry, (list, tuple)) and entry:
            found[str(entry[0])] = str(entry[1]) if len(entry) > 1 else ""
        elif isinstance(entry, str):
            found[entry] = ""
    return found


def is_official_url(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return any(host == item or host.endswith("." + item) for item in OFFICIAL_HOSTS)


def is_root_url(url: str) -> bool:
    """사이트 첫 페이지 URL인지 본다. 파서가 상세 URL 대신 사이트 링크를 집으면 이 수가 늘어난다."""
    parts = urllib.parse.urlsplit(url)
    return bool(parts.hostname) and not parts.path.strip("/") and not parts.query


def match_expectation(item: Mapping[str, Any], expect: Mapping[str, Any]) -> Tuple[bool, bool]:
    """(적중, 공식 상세 적중)을 돌려준다.

    적중은 정식 제목이 결과 제목이나 요약에 있거나 URL이 기대값을 포함하는 경우다.
    공식 상세 적중은 기대 URL이 있으면 결과 URL이 그 값을 포함하는 플랫폼 URL이어야 한다.
    기대 URL이 없으면 사이트 첫 페이지가 아닌 플랫폼 URL이면서 결과 제목에 정식 제목이 있어야 한다.
    """
    titles = [normalize_text(str(title)) for title in expect.get("titles") or []]
    titles = [title for title in titles if title]
    urls = [str(url).lower() for url in expect.get("urls") or [] if str(url).strip()]
    title_only = normalize_text(str(item.get("title") or ""))
    title_and_content = normalize_text(f"{item.get('title') or ''} {item.get('content') or ''}")
    url = str(item.get("url") or "").lower()
    url_hit = any(expected in url for expected in urls)
    hit = url_hit or any(title in title_and_content for title in titles)
    if urls:
        official = url_hit and is_official_url(url)
    else:
        official = hit and is_official_url(url) and not is_root_url(url) and any(title in title_only for title in titles)
    return hit, official


def evaluate_response(
    response: Mapping[str, Any],
    expect: Mapping[str, Any],
    engines: Sequence[str] = ENGINES,
) -> Dict[str, Any]:
    per_engine = {
        engine: {"count": 0, "error": "", "hit": False, "official_hit": False, "root_urls": 0} for engine in engines
    }
    record: Dict[str, Any] = {
        "ok": bool(response.get("ok")),
        "status": response.get("status"),
        "elapsed_ms": response.get("elapsed_ms"),
        "error": response.get("error") or "",
        "total": 0,
        "hit": False,
        "official_hit": False,
        "engines": per_engine,
    }
    if not response.get("ok"):
        for engine in engines:
            per_engine[engine]["error"] = "request_failed"
        return record
    data = response.get("data") or {}
    results = data.get("results") or []
    record["total"] = len(results)
    for engine, message in unresponsive_engines(data).items():
        if engine in per_engine:
            per_engine[engine]["error"] = message or "unresponsive"
    for item in results:
        hit, official = match_expectation(item, expect)
        root = is_root_url(str(item.get("url") or ""))
        record["hit"] = record["hit"] or hit
        record["official_hit"] = record["official_hit"] or official
        for engine in result_engines(item):
            stats = per_engine.get(engine)
            if stats is None:
                continue
            stats["count"] += 1
            if root:
                stats["root_urls"] += 1
            stats["hit"] = stats["hit"] or hit
            stats["official_hit"] = stats["official_hit"] or official
    return record


def summarize(
    records: Sequence[Mapping[str, Any]],
    engines: Sequence[str] = ENGINES,
    gated: Sequence[str] = GATED_ENGINES,
) -> Dict[str, Any]:
    total = len(records)
    latencies = [int(r["elapsed_ms"]) for r in records if r.get("ok") and r.get("elapsed_ms") is not None]
    per_engine: Dict[str, Dict[str, Any]] = {}
    for engine in engines:
        rows = [r["engines"][engine] for r in records]
        errors = sum(1 for row in rows if row["error"])
        nonempty = sum(1 for row in rows if row["count"] > 0)
        per_engine[engine] = {
            "queries": total,
            "errors": errors,
            "nonempty": nonempty,
            "results": sum(row["count"] for row in rows),
            "hits": sum(1 for row in rows if row["hit"]),
            "official_hits": sum(1 for row in rows if row["official_hit"]),
            "root_urls": sum(int(row.get("root_urls") or 0) for row in rows),
            # 오류 없이 모든 질의가 0건이면 조용한 실패로 본다(2026-11 google 증상).
            "silent_empty": total > 0 and nonempty == 0 and errors == 0,
        }
    return {
        "queries": total,
        "request_failures": sum(1 for r in records if not r.get("ok")),
        "union_hits": sum(1 for r in records if r.get("hit")),
        "union_official_hits": sum(1 for r in records if r.get("official_hit")),
        "gated_union_hits": sum(
            1 for r in records if any((r["engines"].get(engine) or {}).get("hit") for engine in gated)
        ),
        "median_latency_ms": int(statistics.median(latencies)) if latencies else None,
        "engines": per_engine,
    }


def compare_summaries(
    baseline: Optional[Mapping[str, Any]],
    candidate: Mapping[str, Any],
    *,
    tolerance: int = 1,
    gated: Sequence[str] = GATED_ENGINES,
    probes: Sequence[str] = PROBE_ENGINES,
) -> Tuple[str, List[str], List[str]]:
    """후보가 운영 버전보다 나빠지지 않았는지 판정한다. (판정, 보류 사유, 참고 사항)

    판정에는 운영에서 쓰는 엔진(gated)만 쓴다. 관찰용 엔진(probes)은 참고 사항으로만 남긴다.
    요청한 엔진 하나의 오류도 파이프라인에서는 그 검색 전체의 실패가 되므로 오류 증가는 보류 사유다.
    """
    reasons: List[str] = []
    notes: List[str] = []
    total = int(candidate.get("queries") or 0)
    if total == 0:
        return "HOLD", ["비교한 질의가 없습니다."], notes
    failures = int(candidate.get("request_failures") or 0)
    if failures > max(1, total // 5):
        reasons.append(f"후보 요청 실패 {failures}/{total}건")
    cand_engines = candidate["engines"]
    if not any(cand_engines[engine]["hits"] > 0 for engine in gated):
        reasons.append("후보 버전에서 적중을 낸 운영 엔진이 없습니다.")
    if baseline is None:
        if int(candidate.get("gated_union_hits") or 0) < (total + 1) // 2:
            reasons.append(
                f"기준 버전 없이 비교했고 운영 엔진 합산 적중이 {candidate.get('gated_union_hits')}/{total}건으로 절반에 못 미칩니다."
            )
    else:
        base_engines = baseline["engines"]
        base_union = int(baseline.get("gated_union_hits") or 0)
        cand_union = int(candidate.get("gated_union_hits") or 0)
        if cand_union < base_union - tolerance:
            reasons.append(f"운영 엔진 합산 적중 감소 {base_union} → {cand_union}")
        elif cand_union > base_union:
            notes.append(f"운영 엔진 합산 적중 증가 {base_union} → {cand_union}")
        for engine in gated:
            base, cand = base_engines[engine], cand_engines[engine]
            if cand["hits"] < base["hits"] - tolerance:
                reasons.append(f"{engine} 적중 감소 {base['hits']} → {cand['hits']}")
            elif cand["hits"] > base["hits"]:
                notes.append(f"{engine} 적중 증가 {base['hits']} → {cand['hits']}")
            if cand["official_hits"] < base["official_hits"] - tolerance:
                reasons.append(f"{engine} 공식 상세 적중 감소 {base['official_hits']} → {cand['official_hits']}")
            if cand["errors"] > base["errors"] + tolerance:
                reasons.append(f"{engine} 오류 증가 {base['errors']} → {cand['errors']}")
            base_root, cand_root = int(base.get("root_urls") or 0), int(cand.get("root_urls") or 0)
            if cand_root > base_root + 3:
                reasons.append(f"{engine} 사이트 첫 페이지 URL 증가 {base_root} → {cand_root}(파서가 상세 URL을 놓쳤을 수 있음)")
            if base["silent_empty"] and cand["nonempty"] > 0:
                notes.append(f"{engine}: 기준 버전은 오류 없이 0건이었고 후보 버전은 결과를 냅니다.")
    for engine in gated:
        if cand_engines[engine]["silent_empty"]:
            notes.append(f"{engine}: 후보 버전에서 오류 없이 모든 질의가 0건입니다.")
    for engine in probes:
        stats = cand_engines.get(engine)
        if not stats:
            continue
        if stats["hits"] > 0 and stats["errors"] == 0:
            notes.append(f"{engine}(관찰용): 후보 시험에서 적중 {stats['hits']}/{total}, 오류 없음. 운영 설정에서 다시 켤지 검토하세요.")
        elif stats["errors"]:
            notes.append(f"{engine}(관찰용): 후보 시험에서 오류 {stats['errors']}/{total}건, 적중 {stats['hits']}건입니다.")
        elif stats["silent_empty"]:
            notes.append(f"{engine}(관찰용): 후보 시험에서 오류 없이 모든 질의가 0건입니다.")
    return ("PROMOTE" if not reasons else "HOLD"), reasons, notes


def load_queries(path: Path = CANARY_PATH, limit: Optional[int] = None) -> List[Dict[str, Any]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    queries = [item for item in payload.get("queries") or [] if str(item.get("query") or "").strip()]
    return queries[:limit] if limit else queries


def run_canary(
    targets: Sequence[Tuple[str, str]],
    queries: Sequence[Mapping[str, Any]],
    *,
    engines: Sequence[str] = ENGINES,
    delay_sec: float = 1.5,
    timeout: float = 20.0,
    search_fn: Callable[..., Dict[str, Any]] = searx_search,
    sleep_fn: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = print,
) -> Dict[str, List[Dict[str, Any]]]:
    """같은 질의를 대상마다 번갈아 보낸다. 짝수 번째 질의는 앞 대상부터, 홀수 번째는 뒤 대상부터 보낸다."""
    records: Dict[str, List[Dict[str, Any]]] = {label: [] for label, _ in targets}
    for index, query in enumerate(queries):
        order = list(targets) if index % 2 == 0 else list(reversed(targets))
        for label, url in order:
            response = search_fn(url, str(query["query"]), engines=engines, timeout=timeout)
            record = evaluate_response(response, query.get("expect") or {}, engines)
            record.update({"id": query.get("id"), "query": query.get("query"), "kind": query.get("kind")})
            records[label].append(record)
            marks = " ".join(
                f"{engine}:{'O' if stats['hit'] else ('E' if stats['error'] else '-')}{stats['count']}"
                for engine, stats in record["engines"].items()
            )
            log(f"[{label}] {query.get('id')}: hit={'O' if record['hit'] else '-'} {marks} {record.get('elapsed_ms')}ms")
            sleep_fn(delay_sec)
    return records


# ---------------------------------------------------------------------------
# 시험 컨테이너, 승격, 되돌리기
# ---------------------------------------------------------------------------


def trial_settings_text(text: str) -> Tuple[str, bool]:
    """운영 설정에서 google만 다시 켠 시험용 설정을 만든다. (본문, google을 켰는지)"""
    updated, count = _GOOGLE_INACTIVE_RE.subn(r"\1false", text, count=1)
    return updated, bool(count)


def image_file_sha256(image_ref: str, path: str) -> Optional[str]:
    proc = run_cmd(["docker", "run", "--rm", "--entrypoint", "sha256sum", image_ref, path], check=False, timeout=300)
    if proc.returncode != 0:
        return None
    parts = (proc.stdout or "").split()
    return parts[0] if parts and re.fullmatch(r"[0-9a-f]{64}", parts[0]) else None


def naver_patch_base_sha() -> Optional[str]:
    if not NAVER_PATCH_PATH.exists():
        return None
    match = _UPSTREAM_SHA_RE.search(NAVER_PATCH_PATH.read_text(encoding="utf-8"))
    return match.group(1) if match else None


def loaded_engines(base_url: str, engines: Sequence[str] = ENGINES) -> Optional[List[str]]:
    """SearXNG /config에 올라온 엔진 가운데 ENGINES에 든 것만 돌려준다. inactive 엔진은 빠진다."""
    try:
        _, body = _local_request(f"{base_url.rstrip('/')}/config", timeout=15.0)
        data = json.loads(body.decode("utf-8", "replace"))
    except Exception:
        return None
    names = {str(item.get("name")) for item in data.get("engines") or []}
    return [engine for engine in engines if engine in names]


def start_trial(image: ImageRef, port: int, settings_path: Path = SETTINGS_PATH) -> str:
    name = f"search-core-trial-{dt.datetime.now().strftime('%Y%m%d%H%M%S')}"
    run_cmd(
        [
            "docker", "run", "-d", "--rm",
            "--name", name,
            "--label", "search-core.role=trial",
            "-p", f"127.0.0.1:{port}:8080",
            "--env-file", str(ENV_PATH),
            "-e", "PYTHONPYCACHEPREFIX=/tmp/searxng-pycache",
            "--mount", f"type=bind,source={settings_path},target=/etc/searxng/settings.yml,readonly",
            "--mount", f"type=bind,source={NAVER_PATCH_PATH},target={ENGINE_PATH_IN_IMAGE}/naver.py,readonly",
            image.ref,
        ],
        timeout=180,
    )
    return name


def stop_container(name: str) -> None:
    run_cmd(["docker", "stop", name], check=False, timeout=120)


def ensure_production_running() -> bool:
    """운영 SearXNG가 꺼져 있으면 켠다. 이 함수가 켰으면 True."""
    summary = container_summary(PROD_CONTAINER)
    if summary.get("running"):
        return False
    if summary.get("exists"):
        run_cmd(["docker", "start", PROD_CONTAINER], timeout=180)
    else:
        compose("up", "-d", "--no-deps", SERVICE_NAME)
    return True


def bridge_smoke(*, wait_sec: float = 45.0) -> Dict[str, Any]:
    """bridge가 새 SearXNG로 검색하는지 확인한다. 꺼져 있던 bridge는 확인 뒤 다시 끈다."""
    before = container_summary(BRIDGE_CONTAINER)
    result: Dict[str, Any] = {"container": BRIDGE_CONTAINER, "url": BRIDGE_URL, "was_running": before.get("running"), "queries": []}
    if not before.get("exists"):
        result.update(ok=None, skipped=f"{BRIDGE_CONTAINER} 컨테이너가 없습니다.")
        return result
    started_here = False
    try:
        if not before.get("running"):
            run_cmd(["docker", "start", BRIDGE_CONTAINER], timeout=180)
            started_here = True
        if not wait_http_ok(f"{BRIDGE_URL}/health", wait_sec):
            result.update(ok=False, error="bridge /health가 응답하지 않습니다.")
            return result
        try:
            _, body = _local_request(f"{BRIDGE_URL}/readyz", timeout=15.0)
            result["readyz"] = json.loads(body.decode("utf-8", "replace"))
        except Exception as exc:
            result["readyz_error"] = f"{type(exc).__name__}: {exc}"[:300]
        for query, purpose in BRIDGE_SMOKE_QUERIES:
            payload = json.dumps({"query": query, "num_results": 10, "purpose": purpose}).encode("utf-8")
            started = time.monotonic()
            entry: Dict[str, Any] = {"query": query, "purpose": purpose}
            try:
                status, body = _local_request(
                    f"{BRIDGE_URL}/mcp/search",
                    data=payload,
                    headers={"Content-Type": "application/json"},
                    timeout=45.0,
                )
                data = json.loads(body.decode("utf-8", "replace"))
                entry.update(
                    status=status,
                    elapsed_ms=_elapsed_ms(started),
                    results=len(data.get("results") or []),
                    raw_total=data.get("raw_total"),
                    degraded=data.get("degraded"),
                    unresponsive_engines=data.get("unresponsive_engines"),
                    provider_url=data.get("provider_url"),
                )
            except urllib.error.HTTPError as exc:
                entry.update(status=exc.code, elapsed_ms=_elapsed_ms(started), error=f"HTTP {exc.code}")
            except Exception as exc:
                entry.update(status=None, elapsed_ms=_elapsed_ms(started), error=f"{type(exc).__name__}: {exc}"[:300])
            result["queries"].append(entry)
        result["ok"] = all(q.get("status") == 200 for q in result["queries"]) and any(
            int(q.get("results") or 0) > 0 for q in result["queries"]
        )
        return result
    finally:
        if started_here:
            stop_container(BRIDGE_CONTAINER)
            result["stopped_after_check"] = True


def promote(
    target: ImageRef,
    *,
    production_before: Mapping[str, Any],
    queries: Sequence[Mapping[str, Any]],
    delay_sec: float,
    bridge_check: bool,
    log: Callable[[str], None] = print,
) -> Dict[str, Any]:
    """compose 고정값을 바꾸고 운영 컨테이너를 다시 만든다. 확인이 실패하면 원래 정의로 되돌린다."""
    text, newline = read_text_keep_newlines(COMPOSE_PATH)
    current, _previous = read_pins(text)
    outcome: Dict[str, Any] = {"from": current.ref, "to": target.ref}
    write_text_with_newlines(COMPOSE_PATH, write_pins(text, target, current), newline)
    checks: Dict[str, Any] = {}
    ok = False
    try:
        compose("up", "-d", "--no-deps", SERVICE_NAME)
        checks["healthz"] = wait_healthy(PROD_URL, 120.0)
        after = container_summary(PROD_CONTAINER)
        checks["digest_matches"] = target.digest in (after.get("image_digests") or [])
        records = run_canary([("production", PROD_URL)], queries, delay_sec=delay_sec, log=log)["production"]
        quick = summarize(records)
        checks["quick_canary"] = quick
        checks["quick_canary_ok"] = quick["request_failures"] == 0 and quick["gated_union_hits"] >= max(
            1, (quick["queries"] + 1) // 2
        )
        if bridge_check:
            checks["bridge"] = bridge_smoke()
        else:
            checks["bridge"] = {"ok": None, "skipped": "요청에 따라 건너뜀"}
        bridge_ok = checks["bridge"].get("ok") is not False
        ok = bool(checks["healthz"] and checks["digest_matches"] and checks["quick_canary_ok"] and bridge_ok)
    except Exception as exc:
        checks["error"] = f"{type(exc).__name__}: {exc}"[:1500]
    outcome["checks"] = checks
    if ok:
        outcome["status"] = "promoted"
        return outcome
    log("승격 뒤 확인이 실패해 이전 정의로 되돌립니다.")
    write_text_with_newlines(COMPOSE_PATH, text, newline)
    restored_with = "tracked_compose"
    try:
        if production_before.get("exists") and not _uses_tracked_compose(production_before) and restore_from_compose_labels(production_before):
            restored_with = "original_compose_labels"
        else:
            compose("up", "-d", "--no-deps", SERVICE_NAME)
        outcome["rollback_healthz"] = wait_healthy(PROD_URL, 120.0)
    except Exception as exc:
        outcome["rollback_error"] = f"{type(exc).__name__}: {exc}"[:1500]
    outcome["restored_with"] = restored_with
    outcome["status"] = "rolled_back"
    return outcome


# ---------------------------------------------------------------------------
# WARP shard SearXNG 동기화
# ---------------------------------------------------------------------------


def parse_shard_searxng_services(lines: Sequence[str]) -> List[int]:
    """compose 서비스 이름 목록에서 searchxng-N의 N만 골라 정렬한다."""
    found = set()
    for line in lines:
        match = SHARD_SEARXNG_SERVICE_RE.match(str(line).strip())
        if match:
            found.add(int(match.group(1)))
    return sorted(found)


def running_shard_searxng(project: str = SHARD_PROJECT) -> List[int]:
    proc = run_cmd(
        [
            "docker", "ps",
            "--filter", f"label=com.docker.compose.project={project}",
            "--format", '{{.Label "com.docker.compose.service"}}',
        ],
        check=False,
        timeout=60,
    )
    if proc.returncode != 0:
        return []
    return parse_shard_searxng_services((proc.stdout or "").splitlines())


def _service_block(text: str, service: str) -> Optional[str]:
    match = re.search(rf"^  {re.escape(service)}:[ \t]*\n(.*?)(?=^  \S|\Z)", text, re.M | re.S)
    return match.group(1) if match else None


def shard_layout(text: str) -> Optional[Tuple[int, int, int]]:
    """생성된 shard compose에서 (shard 수, bridge 시작 포트, SearXNG UI 시작 포트)를 읽는다.

    다시 렌더할 때 기존 shard 수와 포트 배치를 그대로 쓰려는 것이다. UI 포트를 열지 않은 구성이면 UI 시작 포트는 0이다.
    """
    indices = [int(value) for value in re.findall(r"^  warp-(\d+):[ \t]*$", text, re.M)]
    bridge = _service_block(text, "mcp-bridge-1")
    if not indices or bridge is None:
        return None
    mcp = re.search(r'-\s*"(?:[\d.]+:)?(\d+):3333"', bridge)
    if not mcp:
        return None
    ui = re.search(r'-\s*"(?:[\d.]+:)?(\d+):8080"', _service_block(text, "warp-1") or "")
    return max(indices), int(mcp.group(1)), int(ui.group(1)) if ui else 0


def _load_warp_shards():
    """shard 정의는 tools/warp_shards.py 한 곳에서 렌더한다."""
    tools_dir = str(Path(__file__).resolve().parent)
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import warp_shards  # pylint: disable=import-outside-toplevel

    return warp_shards


def sync_shards(*, delay_sec: float = 1.0, log: Callable[[str], None] = print) -> Dict[str, Any]:
    """실행 중인 WARP shard SearXNG를 compose 고정 이미지와 검색 코어 설정으로 다시 만든다.

    shard compose를 기존 shard 수·포트 배치로 다시 렌더하고 searchxng-N 서비스만 다시 만든다.
    warp, mcp-bridge, Crawl4AI, browser-search 컨테이너는 건드리지 않는다.
    """
    result: Dict[str, Any] = {"project": SHARD_PROJECT, "compose": str(SHARD_COMPOSE_PATH)}
    indices = running_shard_searxng()
    result["running"] = indices
    if not indices:
        result.update(status="skipped", reason="실행 중인 shard SearXNG가 없습니다.")
        return result
    if not SHARD_COMPOSE_PATH.exists():
        result.update(status="failed", reason=f"{SHARD_COMPOSE_PATH.name}이 없어 shard 구성을 알 수 없습니다.")
        return result
    layout = shard_layout(SHARD_COMPOSE_PATH.read_text(encoding="utf-8"))
    if layout is None:
        result.update(status="failed", reason=f"{SHARD_COMPOSE_PATH.name}에서 shard 수와 포트를 읽지 못했습니다.")
        return result
    count, mcp_base, ui_base = layout
    result["layout"] = {"count": count, "mcp_base_port": mcp_base, "search_ui_base_port": ui_base}
    text, _ = read_text_keep_newlines(COMPOSE_PATH)
    current, _previous = read_pins(text)
    result["image"] = current.ref
    try:
        _load_warp_shards().write_compose(count, mcp_base, ui_base)
        compose(
            "up", "-d", "--no-deps", "--no-build", "--force-recreate",
            *[f"searchxng-{index}" for index in indices],
            files=[SHARD_COMPOSE_PATH],
            project=SHARD_PROJECT,
            project_dir=str(REPO_ROOT),
        )
    except Exception as exc:
        result.update(status="failed", reason=f"{type(exc).__name__}: {exc}"[:1500])
        return result
    checks: List[Dict[str, Any]] = []
    for index in indices:
        summary = container_summary(f"{SHARD_PROJECT}-searchxng-{index}-1")
        healthy = wait_healthy(f"http://127.0.0.1:{ui_base + index - 1}", 90.0) if ui_base > 0 else None
        checks.append(
            {
                "shard": index,
                "running": bool(summary.get("running")),
                "version": summary.get("version"),
                "digest_matches": current.digest in (summary.get("image_digests") or []),
                "healthz": healthy,
            }
        )
    result["checks"] = checks
    containers_ok = all(c["running"] and c["digest_matches"] and c["healthz"] is not False for c in checks)
    canary_ok = True
    if ui_base > 0:
        probe = sorted({indices[0], indices[-1]})
        records = run_canary(
            [(f"shard{index}", f"http://127.0.0.1:{ui_base + index - 1}") for index in probe],
            load_queries(limit=SHARD_CANARY_QUERIES),
            delay_sec=delay_sec,
            log=log,
        )
        summaries = {label: summarize(rows) for label, rows in records.items()}
        result["canary"] = summaries
        need = max(1, SHARD_CANARY_QUERIES - 1)
        canary_ok = all(s["request_failures"] == 0 and s["gated_union_hits"] >= need for s in summaries.values())
    else:
        result["canary"] = {"skipped": "SearXNG UI 포트를 열지 않은 shard라 호스트에서 검색을 확인하지 않았습니다."}
    result["status"] = "synced" if containers_ok and canary_ok else "failed"
    if result["status"] == "failed":
        result["reason"] = "다시 만든 shard SearXNG 확인이 실패했습니다. checks와 canary 항목을 보세요."
    return result


# ---------------------------------------------------------------------------
# 보고서
# ---------------------------------------------------------------------------


def _port_of(url: str) -> Optional[int]:
    try:
        return urllib.parse.urlsplit(url).port
    except ValueError:
        return None


def render_report_md(report: Mapping[str, Any]) -> str:
    verdict = str(report.get("verdict") or "")
    lines = [
        f"# 검색 코어 업그레이드 점검 ({report.get('started_at')})",
        "",
        f"- 판정: **{verdict}** - {VERDICT_TEXT.get(verdict, '')}",
        f"- 운영 고정값(점검 시작 시): {report.get('pinned') or '-'}",
        f"- 후보: {report.get('candidate') or '-'}",
    ]
    before = report.get("production_before") or {}
    if before:
        lines.append(f"- 점검 전 운영 컨테이너: {before.get('name')} / 버전 {before.get('version') or '?'} / 실행 중 {before.get('running')}")
    loaded = report.get("engines_loaded") or {}
    if loaded:
        lines.append(f"- 불러온 엔진: 기준 {loaded.get('baseline')}, 후보 {loaded.get('candidate')}(후보는 google을 관찰용으로 켬)")
    naver_patch = report.get("naver_patch") or {}
    if naver_patch:
        lines.append(
            f"- naver 패치 기준 SHA256 {str(naver_patch.get('patch_base_sha256'))[:12]}, "
            f"후보 이미지 업스트림 SHA256 {str(naver_patch.get('candidate_upstream_sha256'))[:12]}"
        )
    for title, key in (("보류·중단 사유", "reasons"), ("참고", "notes")):
        items = report.get(key) or []
        if items:
            lines += ["", f"## {title}", ""] + [f"- {item}" for item in items]
    base, cand = report.get("baseline_summary"), report.get("candidate_summary")
    if base and cand:
        lines += [
            "",
            "## 엔진별 비교",
            "",
            f"질의 {cand['queries']}개를 운영(기준)과 후보에 번갈아 보냈습니다. 적중은 정식 제목이나 기대 URL이 결과에 나온 질의 수입니다.",
            f"판정에는 {', '.join(GATED_ENGINES)}만 씁니다. {', '.join(PROBE_ENGINES)}는 후보 시험에서만 켜서 관찰하고, "
            f"{', '.join(OBSERVED_ENGINES)}는 bridge 보조 엔진이라 결과만 기록합니다.",
            "",
            "| 엔진 | 적중(기준→후보) | 공식 상세 적중 | 결과 있음 | 오류 | 결과 수 | 사이트 첫 페이지 URL |",
            "|---|---|---|---|---|---|---|",
        ]
        for engine in ENGINES:
            b, c = base["engines"][engine], cand["engines"][engine]
            lines.append(
                f"| {engine} | {b['hits']} → {c['hits']} | {b['official_hits']} → {c['official_hits']} | "
                f"{b['nonempty']} → {c['nonempty']} | {b['errors']} → {c['errors']} | {b['results']} → {c['results']} | "
                f"{b.get('root_urls', 0)} → {c.get('root_urls', 0)} |"
            )
        lines.append(
            f"| 운영 엔진 합산 | {base['gated_union_hits']} → {cand['gated_union_hits']} | "
            f"{base['union_official_hits']} → {cand['union_official_hits']} | | "
            f"요청 실패 {base['request_failures']} → {cand['request_failures']} | "
            f"중앙 지연 {base['median_latency_ms']} → {cand['median_latency_ms']}ms | |"
        )
        records = report.get("records") or {}
        base_rows, cand_rows = records.get("baseline") or [], records.get("candidate") or []
        if base_rows and len(base_rows) == len(cand_rows):
            lines += ["", "## 질의별 결과", "", "표기: O 적중, E 오류, - 적중 없음. 숫자는 그 엔진의 결과 수입니다.", "", "| 질의 | 기준 | 후보 |", "|---|---|---|"]
            for b_row, c_row in zip(base_rows, cand_rows):
                lines.append(f"| {b_row.get('query')} | {_marks(b_row)} | {_marks(c_row)} |")
    promotion = report.get("promotion") or {}
    if promotion:
        checks = promotion.get("checks") or {}
        lines += ["", "## 승격 뒤 확인", "", f"- 결과: {promotion.get('status')}"]
        lines.append(f"- /healthz: {checks.get('healthz')}, digest 일치: {checks.get('digest_matches')}, 빠른 카나리아 통과: {checks.get('quick_canary_ok')}")
        quick = checks.get("quick_canary") or {}
        if quick:
            lines.append(f"- 빠른 카나리아: 질의 {quick.get('queries')}개, 합산 적중 {quick.get('union_hits')}, 요청 실패 {quick.get('request_failures')}")
        bridge = checks.get("bridge") or {}
        if bridge:
            lines.append(f"- bridge 확인: ok={bridge.get('ok')} {bridge.get('skipped') or ''}".rstrip())
            for entry in bridge.get("queries") or []:
                lines.append(
                    f"  - {entry.get('query')} ({entry.get('purpose')}): HTTP {entry.get('status')}, 결과 {entry.get('results')}, "
                    f"원결과 {entry.get('raw_total')}, degraded {entry.get('degraded')}, 무응답 엔진 {entry.get('unresponsive_engines')}"
                )
        if promotion.get("restored_with"):
            lines.append(f"- 되돌린 방식: {promotion.get('restored_with')}, /healthz {promotion.get('rollback_healthz')}")
    shards = report.get("shards") or {}
    if shards:
        lines += ["", "## WARP shard SearXNG", "", f"- 결과: {shards.get('status')} {shards.get('reason') or ''}".rstrip()]
        if shards.get("running"):
            lines.append(f"- 다시 만든 shard: {', '.join(str(index) for index in shards['running'])}")
        shard_checks = shards.get("checks") or []
        if shard_checks:
            bad = [c for c in shard_checks if not (c.get("running") and c.get("digest_matches") and c.get("healthz") is not False)]
            line = f"- 컨테이너 확인: {len(shard_checks) - len(bad)}/{len(shard_checks)} 통과"
            if bad:
                line += f", 실패 shard {', '.join(str(c.get('shard')) for c in bad)}"
            lines.append(line)
        for label, summary in (shards.get("canary") or {}).items():
            if isinstance(summary, dict) and "gated_union_hits" in summary:
                lines.append(
                    f"- {label} 카나리아: 질의 {summary['queries']}개, 운영 엔진 적중 {summary['gated_union_hits']}, "
                    f"요청 실패 {summary['request_failures']}"
                )
    process = report.get("process") or {}
    if process:
        lines += ["", "## 실행 기록", ""]
        lines.append(f"- 도구 PID: {process.get('tool_pid')}")
        lines.append(f"- 포트: {json.dumps(process.get('ports'), ensure_ascii=False)}")
        lines.append(f"- 이 도구가 켠 컨테이너: {', '.join(process.get('started_by_tool') or []) or '-'}")
        lines.append(f"- 이 도구가 끈 컨테이너: {', '.join(process.get('stopped_by_tool') or []) or '-'}")
    lines.append("")
    return "\n".join(lines)


def _marks(row: Mapping[str, Any]) -> str:
    if not row.get("ok"):
        return f"요청 실패({row.get('error')})"
    parts = []
    for engine, stats in (row.get("engines") or {}).items():
        mark = "O" if stats.get("hit") else ("E" if stats.get("error") else "-")
        parts.append(f"{engine[0]}:{mark}{stats.get('count')}")
    return " ".join(parts)


def write_report(out_dir: Path, report: Dict[str, Any]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "report.md").write_text(render_report_md(report), encoding="utf-8")
    (out_dir / "PROCESS.json").write_text(json.dumps(report.get("process") or {}, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# 명령
# ---------------------------------------------------------------------------


def cmd_status(_args: argparse.Namespace) -> int:
    text, _ = read_text_keep_newlines(COMPOSE_PATH)
    current, previous = read_pins(text)
    production = container_summary(PROD_CONTAINER)
    status: Dict[str, Any] = {
        "pinned": current.ref,
        "previous": previous.ref if previous else None,
        "production": production,
        "production_matches_pin": current.digest in (production.get("image_digests") or []),
        "env_file_ready": ENV_PATH.exists(),
        "pipeline_guard": pipeline_guard(),
    }
    shard_versions: Dict[str, Any] = {}
    for index in running_shard_searxng():
        summary = container_summary(f"{SHARD_PROJECT}-searchxng-{index}-1")
        shard_versions[str(index)] = {
            "version": summary.get("version"),
            "matches_pin": current.digest in (summary.get("image_digests") or []),
        }
    status["shards"] = {
        "project": SHARD_PROJECT,
        "running": len(shard_versions),
        "all_match_pin": all(item["matches_pin"] for item in shard_versions.values()) if shard_versions else None,
        "versions": shard_versions,
    }
    try:
        latest = select_latest_dated_tag(fetch_hub_tags(), now=dt.datetime.now(dt.timezone.utc), min_age_hours=0)
        status["latest_dated_tag"] = latest.ref if latest else None
        status["update_available"] = bool(latest and latest.digest != current.digest)
    except Exception as exc:
        status["latest_dated_tag_error"] = f"{type(exc).__name__}: {exc}"[:300]
    print(json.dumps(status, ensure_ascii=False, indent=2))
    return 0


def cmd_env(_args: argparse.Namespace) -> int:
    created = ensure_env_file()
    print(f"{ENV_PATH}: {'만들었습니다' if created else '이미 있습니다'}")
    return 0


def cmd_canary(args: argparse.Namespace) -> int:
    queries = load_queries(limit=args.limit)
    targets = [(f"t{index + 1}", url) for index, url in enumerate(args.url)]
    engines = list(dict.fromkeys(name.strip() for name in str(args.engines).split(",") if name.strip()))
    if not engines:
        print("--engines에 엔진 이름이 없습니다.", file=sys.stderr)
        return 2
    records = run_canary(targets, queries, engines=engines, delay_sec=args.delay)
    summaries = {label: summarize(rows, engines=engines) for label, rows in records.items()}
    print(json.dumps({"targets": dict(targets), "engines": engines, "summaries": summaries}, ensure_ascii=False, indent=2))
    return 0


def cmd_upgrade(args: argparse.Namespace) -> int:
    started = dt.datetime.now()
    out_dir = REPORT_ROOT / started.strftime("%Y%m%d_%H%M%S")
    process: Dict[str, Any] = {
        "tool_pid": os.getpid(),
        "started_at": started.isoformat(timespec="seconds"),
        "ports": {
            "production_searxng": _port_of(PROD_URL),
            "trial_searxng": args.trial_port,
            "bridge": _port_of(BRIDGE_URL),
        },
        "containers": {},
        "started_by_tool": [],
        "stopped_by_tool": [],
    }
    report: Dict[str, Any] = {
        "schema_version": "search_core_upgrade_v1",
        "started_at": started.isoformat(timespec="seconds"),
        "verdict": None,
        "reasons": [],
        "notes": [],
        "process": process,
    }
    exit_code = 0
    trial_name: Optional[str] = None
    production_started_here = False
    production_was_running = True
    try:
        guard = pipeline_guard()
        report["pipeline_guard_before"] = guard
        if not guard["ok"]:
            report["verdict"] = "DEFER"
            report["reasons"].append(guard["reason"])
            return exit_code
        text, _ = read_text_keep_newlines(COMPOSE_PATH)
        current, previous = read_pins(text)
        report["pinned"] = current.ref
        report["previous"] = previous.ref if previous else None
        if args.image:
            candidate = ImageRef.parse(args.image)
        else:
            candidate = select_latest_dated_tag(
                fetch_hub_tags(),
                now=dt.datetime.now(dt.timezone.utc),
                min_age_hours=args.min_age_hours,
            )
        if candidate is None:
            report["verdict"] = "SKIP"
            report["reasons"].append(f"{args.min_age_hours}시간 이상 지난 날짜형 태그를 찾지 못했습니다.")
            return exit_code
        report["candidate"] = candidate.ref
        production_before = container_summary(PROD_CONTAINER)
        report["production_before"] = production_before
        process["containers"]["production_before"] = production_before
        production_was_running = bool(production_before.get("running"))
        if candidate.digest == current.digest and candidate.digest in (production_before.get("image_digests") or []):
            report["verdict"] = "SKIP"
            report["reasons"].append(f"운영 버전이 이미 {candidate.short}입니다.")
            return exit_code
        if candidate.digest == current.digest:
            report["notes"].append("compose 고정값은 후보와 같지만 운영 컨테이너가 다른 이미지를 씁니다.")
        if ensure_env_file():
            report["notes"].append(f"{ENV_PATH.name}에 SEARXNG_SECRET을 새로 만들었습니다.")
        run_cmd(["docker", "pull", candidate.ref], timeout=1800)
        upstream_sha = image_file_sha256(candidate.ref, f"{ENGINE_PATH_IN_IMAGE}/naver.py")
        patch_sha = naver_patch_base_sha()
        report["naver_patch"] = {"patch_base_sha256": patch_sha, "candidate_upstream_sha256": upstream_sha}
        if upstream_sha and patch_sha and upstream_sha != patch_sha:
            report["notes"].append(
                "후보 이미지의 업스트림 naver.py가 패치 기준과 다릅니다. "
                "docker/search-core/searxng/engines/naver.py를 새 원본 기준으로 다시 맞출지 확인하세요."
            )
        out_dir.mkdir(parents=True, exist_ok=True)
        trial_settings_path = out_dir / "trial-settings.yml"
        probe_text, google_on = trial_settings_text(SETTINGS_PATH.read_text(encoding="utf-8"))
        trial_settings_path.write_text(probe_text, encoding="utf-8")
        if not google_on:
            report["notes"].append("설정에서 google 비활성 줄을 찾지 못해 google 관찰 없이 비교합니다.")

        production_started_here = ensure_production_running()
        if production_started_here:
            process["started_by_tool"].append(PROD_CONTAINER)
        if not wait_healthy(PROD_URL, 90.0):
            raise RuntimeError(f"운영 SearXNG({PROD_URL})가 /healthz에 응답하지 않습니다.")
        trial_name = start_trial(candidate, args.trial_port, trial_settings_path)
        process["started_by_tool"].append(trial_name)
        trial_url = f"http://127.0.0.1:{args.trial_port}"
        if not wait_healthy(trial_url, 90.0):
            raise RuntimeError(f"후보 SearXNG({trial_url})가 /healthz에 응답하지 않습니다.")
        process["containers"]["trial"] = container_summary(trial_name)
        report["engines_loaded"] = {"baseline": loaded_engines(PROD_URL), "candidate": loaded_engines(trial_url)}

        queries = load_queries(limit=args.limit)
        records = run_canary([("baseline", PROD_URL), ("candidate", trial_url)], queries, delay_sec=args.delay)
        baseline_summary = summarize(records["baseline"])
        candidate_summary = summarize(records["candidate"])
        verdict, reasons, notes = compare_summaries(baseline_summary, candidate_summary)
        report.update(baseline_summary=baseline_summary, candidate_summary=candidate_summary, records=records)
        report["reasons"].extend(reasons)
        report["notes"].extend(notes)
        stop_container(trial_name)
        process["stopped_by_tool"].append(trial_name)
        trial_name = None

        if verdict != "PROMOTE":
            report["verdict"] = "HOLD"
        elif args.no_promote:
            report["verdict"] = "PASS_NO_PROMOTE"
        else:
            guard_again = pipeline_guard()
            report["pipeline_guard_before_promote"] = guard_again
            if not guard_again["ok"]:
                report["verdict"] = "DEFER"
                report["reasons"].append(guard_again["reason"])
            else:
                outcome = promote(
                    candidate,
                    production_before=production_before,
                    queries=queries[: args.quick_queries],
                    delay_sec=args.delay,
                    bridge_check=not args.skip_bridge_check,
                )
                report["promotion"] = outcome
                bridge = (outcome.get("checks") or {}).get("bridge") or {}
                if bridge.get("stopped_after_check"):
                    process["started_by_tool"].append(BRIDGE_CONTAINER)
                    process["stopped_by_tool"].append(BRIDGE_CONTAINER)
                if outcome.get("status") == "promoted":
                    report["verdict"] = "PROMOTED"
                    shards = sync_shards(delay_sec=args.delay)
                    report["shards"] = shards
                    if shards.get("status") == "synced":
                        process["shards_recreated"] = shards.get("running")
                    elif shards.get("status") == "failed":
                        report["reasons"].append(f"WARP shard SearXNG 동기화 실패: {shards.get('reason')}")
                        exit_code = 2
                else:
                    report["verdict"] = "ROLLED_BACK"
                    exit_code = 2
    except Exception as exc:
        report["verdict"] = "ERROR"
        report["reasons"].append(f"{type(exc).__name__}: {exc}"[:2000])
        exit_code = 1
    finally:
        if trial_name:
            stop_container(trial_name)
            process["stopped_by_tool"].append(trial_name)
        if not production_was_running and container_summary(PROD_CONTAINER).get("running"):
            stop_container(PROD_CONTAINER)
            process["stopped_by_tool"].append(PROD_CONTAINER)
        report["production_after"] = container_summary(PROD_CONTAINER)
        process["finished_at"] = dt.datetime.now().isoformat(timespec="seconds")
        write_report(out_dir, report)
        print(f"판정: {report['verdict']} - {VERDICT_TEXT.get(str(report['verdict']), '')}")
        for reason in report["reasons"]:
            print(f"  사유: {reason}")
        for note in report["notes"]:
            print(f"  참고: {note}")
        print(f"보고서: {out_dir / 'report.md'}")
    return exit_code


def cmd_rollback(_args: argparse.Namespace) -> int:
    guard = pipeline_guard()
    if not guard["ok"]:
        print(f"되돌리지 않았습니다: {guard['reason']}")
        return 3
    text, newline = read_text_keep_newlines(COMPOSE_PATH)
    current, previous = read_pins(text)
    if previous is None:
        print("compose에 기록된 직전 버전이 없습니다.")
        return 1
    before = container_summary(PROD_CONTAINER)
    write_text_with_newlines(COMPOSE_PATH, write_pins(text, previous, current), newline)
    compose("up", "-d", "--no-deps", SERVICE_NAME)
    healthy = wait_healthy(PROD_URL, 120.0)
    if not before.get("running"):
        stop_container(PROD_CONTAINER)
    print(f"{current.short} → {previous.short}, /healthz {'OK' if healthy else '실패'}")
    if previous.digest == LEGACY_DIGEST:
        print("참고: 이 버전은 예전에 naver.py 패치와 함께 쓰였습니다. 같은 구성으로 되돌리려면 docs/search_stack.md의 예전 정의 복원 절차를 따르세요.")
    shards = sync_shards()
    print(f"WARP shard SearXNG: {shards.get('status')} {shards.get('reason') or ''}".rstrip())
    return 0 if healthy and shards.get("status") != "failed" else 1


def cmd_sync_shards(args: argparse.Namespace) -> int:
    guard = pipeline_guard()
    if not guard["ok"]:
        print(f"shard를 다시 만들지 않았습니다: {guard['reason']}")
        return 3
    result = sync_shards(delay_sec=args.delay)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 2 if result.get("status") == "failed" else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="검색 코어(SearXNG) 버전 점검·비교·승격")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="고정 버전, 운영 컨테이너, 최신 태그, 실행 중인 파이프라인을 보여 줍니다.").set_defaults(func=cmd_status)
    sub.add_parser("env", help="docker/search-core/.env에 SEARXNG_SECRET을 준비합니다.").set_defaults(func=cmd_env)

    canary = sub.add_parser("canary", help="카나리아 질의를 SearXNG에 보내 엔진별 적중을 셉니다.")
    canary.add_argument("--url", action="append", required=True, help="SearXNG 주소. 여러 번 주면 번갈아 보냅니다.")
    canary.add_argument("--limit", type=int, default=None)
    canary.add_argument("--delay", type=float, default=1.5)
    canary.add_argument(
        "--engines",
        default=",".join(ENGINES),
        help='쉼표로 구분한 SearXNG 엔진 이름. 기본은 bridge와 같은 google,bing,naver입니다. 예: "brave,google cse,naver"',
    )
    canary.set_defaults(func=cmd_canary)

    upgrade = sub.add_parser("upgrade", help="새 버전을 옆 포트에서 비교하고 통과하면 운영에 올립니다.")
    upgrade.add_argument("--image", default=None, help="후보 이미지(태그@digest). 생략하면 Docker Hub의 최신 날짜형 태그를 씁니다.")
    upgrade.add_argument("--min-age-hours", type=float, default=24.0, help="게시된 지 이 시간이 지난 태그만 후보로 씁니다.")
    upgrade.add_argument("--no-promote", action="store_true", help="비교까지만 하고 운영 버전은 바꾸지 않습니다.")
    upgrade.add_argument("--trial-port", type=int, default=DEFAULT_TRIAL_PORT)
    upgrade.add_argument("--delay", type=float, default=1.5, help="요청 사이 대기 시간(초)")
    upgrade.add_argument("--limit", type=int, default=None, help="카나리아 질의 수 제한")
    upgrade.add_argument("--quick-queries", type=int, default=6, help="승격 뒤 운영 확인에 쓸 질의 수")
    upgrade.add_argument("--skip-bridge-check", action="store_true", help="승격 뒤 bridge 확인을 건너뜁니다.")
    upgrade.set_defaults(func=cmd_upgrade)

    sub.add_parser("rollback", help="compose에 기록된 직전 버전으로 되돌립니다.").set_defaults(func=cmd_rollback)
    sync = sub.add_parser("sync-shards", help="실행 중인 WARP shard SearXNG를 compose 고정 버전으로 다시 만듭니다.")
    sync.add_argument("--delay", type=float, default=1.0, help="확인 질의 사이 대기 시간(초)")
    sync.set_defaults(func=cmd_sync_shards)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    args = build_parser().parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())

