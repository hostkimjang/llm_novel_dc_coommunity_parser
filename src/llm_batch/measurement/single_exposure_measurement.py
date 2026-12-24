"""첫 기록만 인정하는 Hybrid M3 측정. v4 paired 장부에는 단일 arm 모드가 없다.

독립된 내구성 레지스트리가 실행 전에 계획을 고정하고, 추론 전에 각 글 ID를 소비한다(다른 계획과도
공유한다). 끝나면 최종 파일을 고정한다. 시작한 시도는 WAL이 비어 있어도 절대 자동으로 되돌리지 않는다.
검토할 실행을 고칠 수 있는 사람이 이 레지스트리와 승인된 계획 digest를 건드릴 수 없게 관리한다.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, closing, contextmanager
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from urllib.parse import urlsplit
import uuid

from llm_batch.runtime.paired_execution import prompt_fingerprint

ROOT = Path(__file__).resolve().parents[3]
CONTRACT = "single-exposure-measurement-runspec-v1"
MODE = "single_exposure_first_run"
MODEL = "nvidia/Gemma-4-26B-A4B-NVFP4"
DATABASES = ("catalog", "official_catalog_v2", "official_catalog_v3", "work_entity_graph")
TOKENS = ("prompt_tokens", "completion_tokens", "total_tokens")
STATUSES = ("published", "candidate_held", "rejected")
TRANSPORT_COUNTERS = ("limit", "peak", "acquire_count", "release_count", "dispatch_count", "in_flight_at_end")
OPERATING_11 = ("ordered_output", "terminal", "promotion_gate", "shadow_mode", "ledger", "wal_links",
                "parallel", "sixteen_shards", "transport", "final_snapshot", "release")
OPERATING_PARALLEL, OPERATING_HTTP_LIMIT, OPERATING_SHARDS = 12, 2, 16
# Stage 3 shard를 승인된 순서로 적은 목록. 표기, 순서, 개수가 다르면 다른 계획이다.
APPROVED_SIXTEEN_SHARDS = tuple(f"http://127.0.0.1:{p}" for p in range(3333, 3349))
_ENDPOINT = re.compile(r"(https?)://([a-z0-9.-]+|\[[0-9a-f:.]+\]):([1-9][0-9]{0,4})")
_LABEL = re.compile("[a-z0-9]([a-z0-9-]*[a-z0-9])?")


class Violation(ValueError):
    """글이나 provider 본문을 노출하지 않고 돌려줄 수 있는 고정 코드."""


def _require(condition, code):
    if not condition:
        raise Violation(code)


def _encode(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _hash(obj):
    return _sha(_encode(obj))


def _same(left, right, code):
    # Python 비교는 true 자리에 1이, 1 자리에 1.0이 와도 같다고 본다.
    _require(_encode(left) == _encode(right), code)


def _unique(pairs):
    obj = dict(pairs)
    _require(len(pairs) == len(obj), "DUPLICATE_JSON_KEY")
    return obj


def _reject_constant(_):
    raise Violation("NON_FINITE_JSON_NUMBER")


def _load(raw):
    return json.loads(raw, object_pairs_hook=_unique, parse_constant=_reject_constant)


def _write(path, value):
    with path.open("xb") as stream:
        stream.write(_encode(value) + b"\n")
        stream.flush()
        os.fsync(stream.fileno())


def _file_hash(path):
    before = path.stat()
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    after = path.stat()
    _require((before.st_ino, before.st_size, before.st_mtime_ns) ==
             (after.st_ino, after.st_size, after.st_mtime_ns), "SNAPSHOT_UNSTABLE")
    return digest


def _release():
    digest = hashlib.sha256()
    paths = [ROOT / "expert_main.py", *sorted((ROOT / "src/llm_batch").rglob("*.py"),
                                             key=lambda path: path.as_posix())]
    for path in paths:
        digest.update(path.relative_to(ROOT).as_posix().encode() + b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _prompts():
    from llm_batch.hybrid_m3 import uev_verifier as uev
    return {"prompts_sha256": prompt_fingerprint(ROOT),
            "judge_sha256": _file_hash(ROOT / "src/llm_batch/hybrid_m3/judge.py"),
            "uev_verifier_sha256": _file_hash(ROOT / "src/llm_batch/hybrid_m3/uev_verifier.py"),
            "SYSTEM_PREFIX_UEV": _sha(uev.SYSTEM_PREFIX_UEV.encode()),
            "UEV_PROMPT_VERSION": uev.UEV_PROMPT_VERSION, "UEV_VERSION": uev.UEV_VERSION}


def _db_hashes(paths):
    _require(set(paths) == set(DATABASES), "CATALOG_DB_SET")
    seen, hashes = set(), {}
    for key in DATABASES:
        path = Path(paths[key])
        _require(path.is_file() and str(path.resolve()) == paths[key], "CATALOG_DB_PATH")
        info = path.stat()
        identity = info.st_dev, info.st_ino
        _require(identity not in seen and info.st_size > 0, "CATALOG_DB_ALIAS_OR_EMPTY")
        seen.add(identity)
        _require(not any(os.path.lexists(str(path) + suffix) for suffix in ("-wal", "-journal", "-shm")),
                 "CATALOG_DB_SIDECAR")
        hashes[key] = _file_hash(path)
    return hashes


_IMAGE_REFERENCE = re.compile(
    r"data:image/|<\s*(?:img|picture)\b|"
    r"\.(?:png|jpe?g|gif|webp|bmp|avif|svg|heic)\b", re.I)
_IMAGE_TYPES = {"image", "img", "photo", "picture", "gif"}
_CASE_BREAK = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_OCR_SUFFIX = re.compile(r"(?i:ocr)(?=[vV]?[0-9]|[A-Z])")
_LIST_MARKER = r"(?:[-*+]|[0-9]{1,9}[.)])(?= )"
_REFERENCE_DEF = re.compile(rf"(?m)^(?: *(?:>|{_LIST_MARKER}))* *\[((?:\\.|[^\]\\\n])+)\]:")
_CODE_SPAN = re.compile(r"\\[\\`]|(`+)(?!`).*?(?<!`)\1(?!`)|`+", re.S)
_T1 = "m3_hybrid_t1_assessment"
PRODUCT_ALIGNMENT_SCHEMA_NAME = "m3_product_alignment"
PRODUCT_ALIGNMENT_TAG = "verifier_product_alignment"
PRODUCT_ALIGNMENT_THINKING_BUDGET = 1280
PRODUCT_ALIGNMENT_MAX_TOKENS = 1536


def _product_pins():
    from copy import deepcopy
    from llm_batch.hybrid_m3.product_alignment_verifier import ALIGNMENT_SCHEMA
    fmt = dict(type="json_schema", json_schema=dict(name=PRODUCT_ALIGNMENT_SCHEMA_NAME,
                                                    strict=True, schema=deepcopy(ALIGNMENT_SCHEMA)))
    primary = _hash(fmt)
    del fmt["json_schema"]["schema"]["properties"]["evidence_summary"]["maxLength"]
    return dict(product_alignment_mode="llm", product_alignment_schema_sha256=primary,
                product_alignment_fallback_schema_sha256=_hash(fmt),
                product_alignment_thinking_budget=PRODUCT_ALIGNMENT_THINKING_BUDGET,
                product_alignment_max_tokens=PRODUCT_ALIGNMENT_MAX_TOKENS)


def _product_dispatch(config, retry):
    key = "product_alignment_fallback_schema_sha256" if retry else "product_alignment_schema_sha256"
    return dict(product_alignment_schema_sha256=config[key], enable_thinking=True,
                thinking_token_budget=config["product_alignment_thinking_budget"],
                max_tokens=config["product_alignment_max_tokens"], length_limits=not retry)


def _tokens(name):
    # camel-case 분리가 OCRv2를 "OC"와 "Rv2"로 쪼개기 전에 약어를 보존한다.
    name = _OCR_SUFFIX.sub(r"\g<0> ", str(name))
    return re.findall(r"[a-z0-9]+", _CASE_BREAK.sub(" ", name).lower())


def _ocr_marker(tokens):
    return "ocr" in tokens or bool(re.fullmatch(r"(?:image)?ocr(?:v?\d+)?(?:text)?", "".join(tokens)))


def _reject_ocr(value):
    # PostInput이 모르는 키를 버리기 전에 원본 데이터를 검사한다. 앞쪽 이미지에서 일찍 끝내지 않는다.
    if isinstance(value, list):
        for item in value:
            _reject_ocr(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            tokens = _tokens(key)
            if tokens == ["type"]:
                _require(not _ocr_marker(_tokens(item)), "PRECOMPUTED_OCR_NOT_ALLOWED")
            if _ocr_marker(tokens):
                _require(item is None or not str(item).strip(), "PRECOMPUTED_OCR_NOT_ALLOWED")
            _reject_ocr(item)


def _markdown_image(text):
    """코드 예시를 첨부 이미지로 보지 않고, 이미지와 관련된 CommonMark 문법만 토큰화한다."""
    if not any(c in text for c in ("![", "`", "~~~", "    ", "\t")):
        return bool(_IMAGE_REFERENCE.search(text))
    prose, fence, in_list = [], None, False
    for line in text.expandtabs(4).splitlines():
        marker = re.match(r" {0,3}(`{3,}|~{3,})(.*)$", line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = None
        elif marker and (marker[1][0] == "~" or "`" not in marker[2]):
            fence = marker[1]
            prose.append("")
        elif line.startswith("    ") and not in_list and not (prose and prose[-1].strip()):
            # 들여쓴 코드는 문단을 끊을 수 없다. 모호한 목록 이어쓰기는 그대로 드러낸다.
            continue
        else:
            if re.match(rf" {{0,3}}{_LIST_MARKER}", line):
                in_list = True
            elif line and not line.startswith(" "):
                in_list = False
            prose.append(line)
    # 길이가 같은 구분자를 맞추기 전에 이스케이프된 backtick과 backslash 쌍을 먼저 소비한다.
    # 짝이 없는 연속 구분자는 보존한다. 짝이 맞은 code span만 그룹 1을 채운다.
    prose = "\n\n".join(_CODE_SPAN.sub(lambda m: " " if m[1] else m[0], p)
                        for p in re.split(r"\n[ \t]*\n", "\n".join(prose)))
    if _IMAGE_REFERENCE.search(prose):
        return True
    # 괄호 중첩과 이스케이프를 유지한다. 대상을 알 수 없는 명시적 참조도 이미지로 본다.
    # 단축 참조는 앞이든 뒤든 짝이 되는 정의가 있어야 한다.
    def label(value):
        return " ".join(value.split()).casefold()

    definitions = {label(m[1]) for m in _REFERENCE_DEF.finditer(prose)}
    stack = []
    for token in re.finditer(r"\\.|!\[|\[|\]", prose):
        if token[0] in ("![", "["):
            stack.append(token)
        elif token[0] == "]" and stack:
            opening = stack.pop()
            if opening[0] == "![" and (prose.startswith(("(", "["), token.end())
                                       or label(prose[opening.end():token.start()]) in definitions):
                return True
    return False


def _has_image(row):
    if isinstance(row, list):
        return any(_has_image(value) for value in row)
    if isinstance(row, dict):
        for key, value in row.items():
            name = "_".join(_tokens(key))
            if name == "type" and _IMAGE_TYPES.intersection(_tokens(value)):
                return True
            if name in {"mime_type", "content_type"} and str(value).strip().lower().startswith("image/"):
                return True
            if name in {"images", "image", "img", "image_url", "image_urls", "has_image", "picture",
                        "input_image", "file_id", "photo", "image_count", "attachments"} and value:
                return True
            if _has_image(value):
                return True
    return isinstance(row, str) and _markdown_image(row)


def _pipeline_post(row):
    from llm_batch.domain.models import PostInput
    _reject_ocr(row)
    post = PostInput.model_validate(row)
    for block in post.content_blocks:
        # M3는 블록에 URL이 있으면 has_image로 본다. 일반 텍스트는 그대로 두고 원래 URL은 입력 해시에 남긴다.
        if block.type.strip().lower() == "text" and block.url and not _has_image(block.url):
            block.url = None
    return post


def _judge_post(post):
    from llm_batch.hybrid_m3.judge import format_post_fields
    from llm_batch.hybrid_m3.pipeline import _extract_post_channels
    fields, _ = _extract_post_channels(post)
    _require(not fields["ocr"], "PRECOMPUTED_OCR_NOT_ALLOWED")
    return format_post_fields(fields)


def _input(path):
    data = path.read_bytes()
    rows = [_load(line) for line in data.decode("utf-8-sig").splitlines()]
    _require(rows, "INPUT_ROWS")
    for row in rows:
        _require(isinstance(row, dict) and re.fullmatch("[1-9][0-9]*", str(row.get("post_id"))),
                 "INPUT_ROWS")
        # PostInput의 정수 identity에 맞춘다. "101"과 101은 같은 노출을 소비한다.
        row["post_id"] = int(row["post_id"])
        _require(not any(row.get(k) is not None for k in ("identity", "run_meta", "decision_link",
                     "decision_seal", "judge_seed", "precomputed_search_results", "prior_output")),
                 "PRIOR_OUTPUT")
        _judge_post(_pipeline_post(row))
    ids = [r["post_id"] for r in rows]
    _require(len(set(ids)) == len(ids), "DUPLICATE_POST_ID")
    images = sum(map(_has_image, rows))
    return rows, dict(input_path=str(path), input_sha256=_sha(data), input_row_count=len(rows),
                      ordered_post_ids=ids, input_order_sha256=_hash([
                          [i, r["post_id"], _hash(r)] for i, r in enumerate(rows, 1)]),
                      image_policy=dict(image_post_count=images, image_post_ratio=images / len(rows),
                                        cohort="IMAGE_PRESENT" if images else "NO_IMAGE",
                                        vlm_enabled=False, ocr_enabled=False,
                                        vlm_ocr_semantic_review_ready=images == 0,
                                        reason="VLM_OCR_DISABLED" if images else "NO_IMAGES_REQUIRED"))


def _endpoint_key(value):
    """목적지마다 표기 하나만 받아 (scheme, host, port)를 반환한다.

    urlsplit과 HTTP 클라이언트는 ":03333", 빈 "@" userinfo, "127.1"을 일반 표기와 같은 곳으로 읽는다.
    그래서 서로 다른 문자열 16개가 shard 하나를 가리킬 수 있다.
    """
    # ASCII 문자 클래스에 fullmatch를 쓰므로 공백, 제어 문자, userinfo, 경로, query, fragment,
    # 대문자 별칭, 빠진 host, 빠졌거나 0으로 시작하는 port도 거부한다.
    match = _ENDPOINT.fullmatch(value) if type(value) is str else None
    _require(match and int(match[3]) <= 65535, "INVALID_ENDPOINT")
    scheme, host, port = match[1], match[2], int(match[3])
    bare = host[1:-1] if host.startswith("[") else host
    try:
        address = ipaddress.ip_address(bare)
    except ValueError:
        # 이름 host다. 마지막 label이 숫자면 127.1, 010.0.0.1, 0x7f000001 같은 주소 별칭이다.
        labels = host.split(".")
        _require(all(map(_LABEL.fullmatch, labels))
                 and not re.fullmatch("[0-9]+|0x[0-9a-f]*", labels[-1]), "INVALID_ENDPOINT")
    else:
        _require(str(address) == bare and (address.version == 6) == host.startswith("[")
                 and not getattr(address, "ipv4_mapped", None), "INVALID_ENDPOINT")
    return scheme, host, port


def _origin(value, *, dashboard=False):
    port = _endpoint_key(value)[2]
    if dashboard:
        _require(value == f"http://127.0.0.1:{port}", "DASHBOARD_ORIGIN")
    return value


def _approved_shards(endpoints):
    return (type(endpoints) is list and all(type(e) is str for e in endpoints)
            and tuple(endpoints) == APPROVED_SIXTEEN_SHARDS)


def _generation():
    return dict(stream=False, temperature=0.0, chat_template_kwargs={"enable_thinking": False})


def _config(*, databases, parallel, dashboard_url, offline_stub, llm_endpoint, mcp_endpoints,
            llm_http_max_concurrency=2, offline_stub_catalog=False):
    from llm_batch.hybrid_m3.uev_verifier import uev_response_format
    _require(type(parallel) is int and parallel > 0, "PARALLEL")
    # 자식 프로세스는 LLM_* 변수를 버리므로 동시 요청 한도는 계획에서만 정해진다.
    _require(type(llm_http_max_concurrency) is int and llm_http_max_concurrency >= 1,
             "LLM_HTTP_MAX_CONCURRENCY")
    _require(type(offline_stub) is bool and isinstance(mcp_endpoints, list), "PROVIDER_MODE")
    _require(type(offline_stub_catalog) is bool and (offline_stub or not offline_stub_catalog),
             "STUB_CATALOG_MODE")
    if offline_stub:
        _require((llm_endpoint is None or (type(llm_endpoint) is str and llm_endpoint == "")) and not mcp_endpoints, "STUB_ENDPOINT")
    else:
        _require(llm_endpoint and mcp_endpoints, "LIVE_ENDPOINTS_REQUIRED")
        _origin(llm_endpoint)
        shards = [_endpoint_key(endpoint) for endpoint in mcp_endpoints]
        _require(len(set(shards)) == len(shards), "DUPLICATE_MCP_ENDPOINT")
    return dict(databases=databases, verifier_mode="hybrid_routed", adversarial=True,
                **_product_pins(), offline_stub_catalog=offline_stub_catalog,
                uev_schema_sha256=_hash(uev_response_format()), uev_preflight_required=not offline_stub,
                meta_cache="OFF", allow_reuse_prior_output=False, requested_parallel=parallel,
                llm_http_max_concurrency=llm_http_max_concurrency,
                dashboard_policy=dict(required=True, url=_origin(dashboard_url, dashboard=True),
                                      port=urlsplit(dashboard_url).port, manifest_attach=True,
                                      record_pid_and_ack=True),
                offline_stub=offline_stub, llm_endpoint=llm_endpoint, mcp_endpoints=mcp_endpoints,
                generation=_generation(),
                launcher_sha256={name: _file_hash(ROOT / "tools" / name)
                                 for name in ("run_independent_plan.py", "build_single_exposure_plan.py",
                                              "attach_manifest_dashboard.py")})


def _spec(root, run_id, inputs, config):
    _require(re.fullmatch("[0-9a-f]{32}", run_id), "RUN_ID")
    parallel = config["requested_parallel"]
    values = dict(contract_version=CONTRACT, execution_mode=MODE, run_id=run_id,
                  output_root=str(root), **inputs, engine="hybrid_m3", model_id=MODEL,
                  requested_parallel=parallel, effective_parallel=min(parallel, inputs["input_row_count"]),
                  llm_http_max_concurrency=config["llm_http_max_concurrency"],
                  **{k: config[k] for k in _product_pins()},
                  dashboard_policy=config["dashboard_policy"], allow_reuse_prior_output=False,
                  config=config, config_hash=_hash(config), prompt_fingerprints=_prompts(),
                  catalog_db_hashes=_db_hashes(config["databases"]), release_sha256=_release())
    return {**values, "run_spec_sha256": _hash(values)}


def _plan(spec, spec_digest):
    values = dict(contract_version=CONTRACT, execution_mode=MODE, run_id=spec["run_id"],
                  run_spec_sha256=spec["run_spec_sha256"], run_spec_file_sha256=spec_digest,
                  output_root=spec["output_root"], requested_parallel=spec["requested_parallel"],
                  llm_http_max_concurrency=spec["llm_http_max_concurrency"],
                  **{k: spec[k] for k in _product_pins()},
                  dashboard_policy=spec["dashboard_policy"])
    return {**values, "plan_sha256": _hash(values)}


def _registry_path(spec):
    # 합성 fixture가 실제 글 ID를 소비하면 안 된다.
    if spec["config"]["offline_stub"]:
        return Path(spec["output_root"]).parent / ".synthetic-exposures.sqlite"
    return ROOT / "out" / "single_exposure_claims.sqlite"


@contextmanager
def _registry(spec, *, write=False):
    path = _registry_path(spec)
    _require(not path.is_symlink(), "REGISTRY_PATH")
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
    else:
        _require(path.is_file(), "PREBIND_MISSING")
    mode = "rwc" if write else "ro"
    with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True)) as db, db:
        if write:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, pin TEXT NOT NULL, "
                       "claim TEXT, terminal TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS posts (post_id TEXT PRIMARY KEY, run_id TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS preflights (run_id TEXT PRIMARY KEY, "
                       "attempt_id TEXT NOT NULL UNIQUE, status INTEGER, receipt_sha256 TEXT)")
        yield db


def build_plan(*, input_path, output_root, databases, dashboard_url, parallel=12,
               offline_stub=False, llm_endpoint=None, mcp_endpoints=(), llm_http_max_concurrency=2,
               require_approved_shards=False, offline_stub_catalog=False):
    # 호출자의 객체는 한 번만 읽는다. 입력을 읽는 동안 호출자가 순서를 바꾸거나 이미 소진된 iterator를
    # 넘겨도, 승인한 목록과 등록한 목록이 같다. str이나 bytes는 문자 단위로 쪼개지고,
    # 비어 있으면 "endpoint 없음"으로 통과해 버린다.
    text = isinstance(mcp_endpoints, (str, bytes, bytearray, memoryview))
    endpoints = None if text else list(mcp_endpoints)
    # Stage 3는 무엇이든 쓰거나 등록하기 전에 이 검사를 요구한다. readback이 다시 확인한다.
    _require(not require_approved_shards or _approved_shards(endpoints), "MCP_SHARDS_NOT_APPROVED")
    _require(not text, "INVALID_ENDPOINT")
    root = Path(output_root).absolute()
    _require(root == root.resolve() and not os.path.lexists(root), "OUTPUT_NOT_FRESH")
    _, inputs = _input(Path(input_path).resolve(strict=True))
    config = _config(databases={k: str(Path(v).resolve(strict=True)) for k, v in databases.items()},
                     parallel=parallel, dashboard_url=dashboard_url, offline_stub=offline_stub,
                     llm_endpoint=llm_endpoint, mcp_endpoints=endpoints,
                     llm_http_max_concurrency=llm_http_max_concurrency, offline_stub_catalog=offline_stub_catalog)
    spec = _spec(root, uuid.uuid4().hex, inputs, config)
    root.mkdir(parents=True, exist_ok=False)
    _write(root / "run_spec.json", spec)
    plan = _plan(spec, _file_hash(root / "run_spec.json"))
    _write(root / "plan.json", plan)
    pin = _sha(_encode(plan) + b"\n")
    _require(_file_hash(root / "plan.json") == pin, "PLAN_BYTES")
    with _registry(spec, write=True) as db:
        db.execute("INSERT INTO runs(id, pin) VALUES (?, ?)", (spec["run_id"], pin))
    return {**plan, "plan_pin": pin, "plan_path": str(root / "plan.json"), "model_calls": 0}


def verify_plan(plan_path, *, fresh=False, expected_pin=None):
    """현재 배포된 코드와 DB 네 개를 포함해 모든 값을 독립적으로 다시 만든다."""
    path = Path(plan_path).absolute()
    root = path.parent
    _require(path.name == "plan.json" and path.resolve() == path and path.is_file(), "PLAN_MISSING")
    plan_bytes = path.read_bytes()
    pin = _sha(plan_bytes)
    _require(expected_pin is None or expected_pin == pin, "PLAN_PIN_MISMATCH")
    spec_path = root / "run_spec.json"
    _require(spec_path.is_file() and not spec_path.is_symlink(), "PREBIND_MISSING")
    raw_spec = spec_path.read_bytes()
    spec = _load(raw_spec)
    config = spec["config"]
    _require(str(root) == spec["output_root"], "OUTPUT_ROOT_MISMATCH")
    # 입력/DB 참조를 따라가기 전에 등록된 계획 바이트를 확인한다.
    with _registry(spec) as db:
        record = db.execute("SELECT pin, claim, terminal FROM runs WHERE id=?", (spec["run_id"],)).fetchone()
        _require(record and record[0] == pin, "PREBIND_MISMATCH")
        _require(_load(plan_bytes)["run_spec_file_sha256"] == _sha(raw_spec), "SPEC_FILE_SHA")
        if fresh:
            _require(record[1:] == (None, None), "EXPOSURE_CONSUMED")
            if config.get("uev_preflight_required"):
                _require(not _probe_record(db, spec["run_id"]), "PREFLIGHT_ALREADY_STARTED")
            _require({p.name for p in root.iterdir()} == {"plan.json", "run_spec.json"}, "OUTPUT_NOT_FRESH")
    rebuilt = _config(**{k: config[k] for k in ("databases", "offline_stub", "llm_endpoint", "mcp_endpoints")},
                      offline_stub_catalog=config.get("offline_stub_catalog", False),
                      parallel=spec["requested_parallel"], dashboard_url=spec["dashboard_policy"]["url"],
                      llm_http_max_concurrency=spec.get("llm_http_max_concurrency"))
    _same(config, rebuilt, "CONFIG_DRIFT")
    rows, inputs = _input(Path(spec["input_path"]).resolve(strict=True))
    expected = _spec(root, spec["run_id"], inputs, rebuilt)
    for key, value in expected.items():
        _same(spec.get(key), value, "MISMATCH_" + key.upper())
    _require(raw_spec == _encode(expected) + b"\n", "SPEC_BYTES")
    plan = _plan(expected, _sha(raw_spec))
    _require(plan_bytes == _encode(plan) + b"\n", "PLAN_BYTES")
    return spec, rows, pin


def _probe_record(db, run_id):
    return db.execute("SELECT attempt_id, status, receipt_sha256 FROM preflights WHERE run_id=?",
                      (run_id,)).fetchone()


def _reserve_probe(spec, pin, attempt_id):
    # 네트워크 I/O 전에 고유한 소유자를 커밋한다. crash가 난 뒤에도 다른 launcher는 이 계획을 probe할 수
    # 없다. 무관한 계획은 HTTP timeout 동안 쓰기 lock을 쥐고 있을 필요가 없다.
    with _registry(spec, write=True) as db:
        run_id = spec["run_id"]
        state = db.execute("SELECT claim,terminal FROM runs WHERE id=? AND pin=?", (run_id, pin)).fetchone()
        _require(state == (None, None), "EXPOSURE_CONSUMED")
        _require(not _probe_record(db, run_id), "PREFLIGHT_ALREADY_STARTED")
        for pid in spec["ordered_post_ids"]:
            _require(not db.execute("SELECT 1 FROM posts WHERE post_id=?", (str(pid),)).fetchone(),
                     "PRIOR_EXPOSURE")
        db.execute("INSERT INTO preflights(run_id,attempt_id) VALUES (?,?)", (run_id, attempt_id))


def _finish_probe(db, proof):
    matched = db.execute("UPDATE preflights SET status=?,receipt_sha256=? WHERE run_id=? AND attempt_id=? "
                         "AND status IS NULL AND EXISTS (SELECT 1 FROM runs WHERE id=? AND pin=? "
                         "AND claim IS NULL AND terminal IS NULL)",
                         (proof["status"], _hash(proof), proof["run_id"], proof["attempt_id"],
                          proof["run_id"], proof["pin"]))
    _require(matched.rowcount == 1, "UEV_PREFLIGHT_BINDING")


def _consume(spec, pin, claim):
    with _registry(spec, write=True) as db:
        if spec["config"]["uev_preflight_required"]:
            _finish_probe(db, claim["uev_preflight"])
        matched = db.execute("UPDATE runs SET claim=? WHERE id=? AND pin=? AND claim IS NULL AND terminal IS NULL",
                             (_hash(claim), spec["run_id"], pin))
        _require(matched.rowcount == 1, "EXPOSURE_CONSUMED")
        try:
            db.executemany("INSERT INTO posts VALUES (?, ?)",
                           ((str(pid), spec["run_id"]) for pid in spec["ordered_post_ids"]))
        except sqlite3.IntegrityError as exc:
            raise Violation("PRIOR_EXPOSURE") from exc


def _attempt(claim, index, pid):
    return _hash([claim, index, pid])


def _usage(response, model):
    _require(response.get("model") == model, "ACTUAL_MODEL")
    _require(type(response.get("id")) is str and response["id"].strip(), "PROVIDER_RESPONSE_ID")
    counts = _response_counts(response)
    # 두 종류의 토큰을 모두 소비해야 하는 것은 완료된 생성뿐이다.
    _require(counts["prompt_tokens"] > 0 and counts["completion_tokens"] > 0, "USAGE_INCONSISTENT")
    return counts


def _token_counts(usage):
    _require(isinstance(usage, dict) and all(type(usage.get(k)) is int and usage[k] >= 0 for k in TOKENS),
             "USAGE_MISSING_OR_NEGATIVE")
    _require(usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"], "USAGE_INCONSISTENT")
    return {k: usage[k] for k in TOKENS}


_TOKEN_DETAILS = {
    "prompt_tokens_details": ("prompt_tokens", {"cached_tokens", "audio_tokens"}),
    "completion_tokens_details": ("completion_tokens", {
        "reasoning_tokens", "audio_tokens", "accepted_prediction_tokens", "rejected_prediction_tokens",
    }),
}


def _contains_usage(value, *, path=()):
    if isinstance(value, dict):
        for key, item in value.items():
            # 과금과 무관한 토큰 ID는 vLLM completion의 정확한 두 위치에만 올 수 있다.
            if ((path == () and key == "prompt_token_ids") or
                    (key == "token_ids" and len(path) == 2 and path[0] == "choices" and type(path[1]) is int)):
                if item is None or (isinstance(item, list) and all(type(n) is int and n >= 0 for n in item)):
                    continue
            normalized = re.sub(r"[^a-z]", "", key.lower())
            if "usage" in normalized or "token" in normalized or _contains_usage(item, path=(*path, key)):
                return True
    if isinstance(value, list):
        return any(_contains_usage(item, path=(*path, i)) for i, item in enumerate(value))
    return False


def _response_counts(data, *, optional=False):
    """provider 응답은 정확한 최상위 usage 필드로만 대조할 수 있다."""
    other = {k: v for k, v in data.items() if k != "usage"} if isinstance(data, dict) else data
    # 거부 응답은 최상위 필드를 흉내 내더라도 completion envelope이 아니다.
    _require(not _contains_usage(other, path=("rejection",) if optional else ()), "USAGE_CONFLICT")
    if optional and (not isinstance(data, dict) or "usage" not in data):
        return None
    usage = data.get("usage")
    counts = _token_counts(usage)
    # provider가 생략된 선택 세부 항목을 null로 직렬화할 수 있다. 건너뛰기 전에 이름을 확인한다.
    for key in usage.keys() - counts.keys():
        _require(key in _TOKEN_DETAILS, "USAGE_UNKNOWN_FIELD")
        parent, allowed = _TOKEN_DETAILS[key]
        details = usage[key]
        if details is None:
            continue
        _require(isinstance(details, dict) and details.keys() <= allowed, "USAGE_INVALID_DETAILS")
        values = [n for n in details.values() if n is not None]
        _require(all(type(n) is int and 0 <= n <= counts[parent] for n in values), "USAGE_INVALID_DETAILS")
        # 캐시된 prompt 토큰은 오디오일 수도 있다. completion 범주는 서로 겹치지 않는다.
        if parent == "completion_tokens":
            _require(sum(values) <= counts[parent], "USAGE_INCONSISTENT")
    return counts


def _rejection_usage(raw):
    """과금된 토큰을 dispatch receipt에 남긴다. provider 오류 본문은 저장하지 않는다."""
    if not raw.strip():
        return {"usage": None}
    try:
        data = _load(raw)
        if isinstance(data, (dict, list)):
            return {"usage": _response_counts(data, optional=True)}
    except (ValueError, RecursionError):
        pass
    return {"usage": "unverified"}


class _Wal:
    """전송하기 전에 dispatch를 차례로 기록한다. crash나 응답 없는 dispatch는 그대로 종결이다."""

    def __init__(self, stream, claim):
        self.stream = stream
        self.claim = claim
        self.lock = threading.Lock()
        self.previous = _hash(claim)
        self.digest = hashlib.sha256()
        self.start = time.perf_counter_ns()

    def append(self, kind, index, payload):
        with self.lock:
            event = dict(kind=kind, index=index, elapsed_ns=time.perf_counter_ns() - self.start,
                         previous=self.previous, payload=payload)
            line = _encode(event) + b"\n"
            self.stream.write(line)
            self.stream.flush()
            os.fsync(self.stream.fileno())
            self.digest.update(line)
            self.previous = _sha(line)
            return self.previous

    def elapsed(self):
        return time.perf_counter_ns() - self.start


class _Transport:
    """프로세스의 모든 표본 worker가 함께 쓰는 한도. 요청을 기록하고 보내기 전부터 결과를 기록할 때까지
    쥐고 있으므로 WAL 순서가 한도 준수를 증명한다.
    합성 preflight는 worker를 시작하기 전에 혼자 실행하며 여기를 거치지 않는다.
    """

    def __init__(self, limit):
        _require(type(limit) is int and limit >= 1, "LLM_HTTP_MAX_CONCURRENCY")
        self.limit = limit
        self.slots = threading.BoundedSemaphore(limit)
        self.lock = threading.Lock()
        self.in_flight = self.peak = self.acquired = self.released = self.dispatched = 0

    def acquire(self):
        self.slots.acquire()
        with self.lock:
            self.acquired += 1
            self.in_flight += 1
            self.peak = max(self.peak, self.in_flight)
            return self.acquired

    def sent(self):
        with self.lock:
            self.dispatched += 1

    def release(self):
        with self.lock:
            self.released += 1
            self.in_flight -= 1
        self.slots.release()

    def summary(self, config):
        with self.lock:
            return dict(limit=self.limit, peak=self.peak, acquire_count=self.acquired,
                        release_count=self.released, dispatch_count=self.dispatched,
                        in_flight_at_end=self.in_flight, preflight_separate=_preflight_separate(config))


def _preflight_separate(config):
    return dict(requests=int(config["uev_preflight_required"]), through_sample_gate=False)


def _stub(call_id, schema=None, *, quote=""):
    from llm_batch.hybrid_m3.uev_verifier import UEV_SCHEMA_NAME
    # 기본값은 후보가 없는 T1 대조군이다. 카탈로그 fixture는 실제 게이트를 거친다.
    answer = dict(selected_cid="none", primary_work_count="none", role="unknown",
                  title_identity_verified=False, is_other_media_or_adaptation=False,
                  is_multi_work_or_comparison=False, is_author_new_or_other_work=False,
                  search_query_hint="", source="none", quote="", reason="synthetic control")
    if schema == _T1 and quote:
        answer.update(selected_cid="c1", primary_work_count="single", role="primary_work",
                      title_identity_verified=True, quote=quote, source="body")
    elif schema == UEV_SCHEMA_NAME:
        answer = dict(topic_claim="제안 작품 감상", post_vs_official="글:작품 감상 | 공식:작품 정보",
                      attr_verdict="match", identity_alignment="matched", discourse_role="primary_story")
    elif schema == PRODUCT_ALIGNMENT_SCHEMA_NAME:
        answer = dict(evidence_summary="합성 상품 판정", stated_store="none", stated_edition="unspecified",
                      binding_intent="none", verdict="align_keep")
    return dict(id="stub-" + call_id, model=MODEL, choices=[dict(finish_reason="stop", message=dict(content=json.dumps(answer)))],
                usage=dict(prompt_tokens=10, completion_tokens=2, total_tokens=12))


def _post_completion(config, body):
    import httpx
    return httpx.post(config["llm_endpoint"] + "/v1/chat/completions", json=body,
                      timeout=180, trust_env=False, follow_redirects=False)


def _preflight_body(config):
    from llm_batch.hybrid_m3 import uev_verifier as uev
    payload = uev.build_uev_payload({"title": "Synthetic UEV schema probe"}, proposed_title="Synthetic probe")
    return dict(config["generation"], model=MODEL, messages=uev.build_uev_messages(payload),
                max_tokens=uev.UEV_MAX_TOKENS, response_format=uev.uev_response_format(), seed=uev.UEV_SEED)


def _completion(data, response_format, *, invalid="INVALID_COMPLETION"):
    """probe와 표본 호출에 같은 provider envelope과 자르지 않은 UEV 필드를 쓴다."""
    from llm_batch.hybrid_m3.uev_verifier import UEV_SCHEMA_NAME, parse_and_gate_uev_response
    _require(isinstance(data, dict), invalid)
    usage = _usage(data, MODEL)
    choices = data.get("choices")
    _require(isinstance(choices, list) and choices and isinstance(choices[0], dict), invalid)
    _require(choices[0].get("finish_reason") == "stop", invalid)
    message = choices[0].get("message")
    _require(isinstance(message, dict), invalid)
    content = message.get("content")
    _require(isinstance(content, str) and content.strip(), "RESPONSE_CONTENT_INVALID")
    schema = response_format.get("json_schema", {})
    if schema.get("name") == PRODUCT_ALIGNMENT_SCHEMA_NAME:
        from llm_batch.hybrid_m3.product_alignment_verifier import parse_product_alignment_response
        # reasoning 필드가 content와 함께 올 수 있다. 답을 대신할 수는 없다.
        index = choices[0].get("index", 0)
        _require(content.lstrip().startswith("{") and len(choices) == 1 and type(index) is int and index == 0
                 and parse_product_alignment_response(content)["valid"], "PRODUCT_CONTENT_INVALID")
    if schema.get("name") == UEV_SCHEMA_NAME:
        try:
            fields = _load(content)
        except ValueError as exc:
            raise Violation(invalid) from exc
        _require(isinstance(fields, dict), invalid)
        for key, rule in schema["schema"]["properties"].items():
            if "maxLength" in rule:
                _require(isinstance(fields.get(key), str), invalid)
                _require(len(fields[key]) <= rule["maxLength"], "UEV_FIELD_TOO_LONG")
        _require(parse_and_gate_uev_response(fields)["valid"], invalid)
    return usage, content


def _preflight(spec, pin, attempt_id):
    """합성 스키마 probe 한 번. 표본 글은 절대 쓰지 않으며 표본 호출 합계에도 넣지 않는다."""
    config = spec["config"]
    request = _preflight_body(config)
    _require(_hash(request["response_format"]) == config["uev_schema_sha256"], "UEV_SCHEMA_DRIFT")
    _reserve_probe(spec, pin, attempt_id)
    response = _post_completion(config, request)
    proof = dict(pin=pin, run_id=spec["run_id"], attempt_id=attempt_id,
                 request_sha256=_hash(request), response_sha256=_sha(response.content),
                 status=response.status_code, schema_sha256=config["uev_schema_sha256"])
    try:
        _require(response.status_code == 200, f"UEV_PREFLIGHT_HTTP_{response.status_code}")
        data = _load(response.content)
        usage, _ = _completion(data, request["response_format"], invalid="UEV_PREFLIGHT_INVALID")
    except (ValueError, RecursionError) as exc:
        code = str(exc) if isinstance(exc, Violation) else "UEV_PREFLIGHT_INVALID"
        if response.status_code in (400, 422):
            proof.update(_rejection_usage(response.content))
        proof["reason_code"] = code
        with _registry(spec, write=True) as db:
            _finish_probe(db, proof)
            _write(Path(spec["output_root"]) / "uev_rejection.json", proof)
        raise Violation(code) from exc
    return dict(proof, id=data["id"], model=data["model"], usage=usage)


def _verify_preflight(spec, claim):
    config = spec["config"]
    if not config["uev_preflight_required"]:
        _require("uev_preflight" not in claim, "UNEXPECTED_PREFLIGHT")
        return
    proof = claim.get("uev_preflight")
    _require(proof and proof["pin"] == claim["pin"] and proof["status"] == 200
             and proof["run_id"] == spec["run_id"] and proof["attempt_id"] == claim["nonce"]
             and proof["schema_sha256"] == config["uev_schema_sha256"]
             and proof["request_sha256"] == _hash(_preflight_body(config))
             and re.fullmatch("[0-9a-f]{64}", proof["response_sha256"]), "UEV_PREFLIGHT_BINDING")
    _usage(proof, MODEL)


def _judge_observation(messages, expected):
    payload = _load(messages[1]["content"])
    post = payload["post"]
    _require(post.get("ocr") == "", "JUDGE_OCR_MISMATCH")
    _same(post, expected, "JUDGE_POST_MISMATCH")
    _require(isinstance(payload["candidates"], list), "JUDGE_CANDIDATES")
    return dict(post_sha256=_hash(post), ocr_present=False, candidate_count=len(payload["candidates"]))


class _ProductRejection(Violation):
    def __init__(self, status, billed):
        self.rejection_usage = billed
        self.status_code = status
        super().__init__(f"PRODUCT_DISPATCH_HTTP_{status}")


class _MeasuredClient:
    """Hybrid M3는 _stream_chat_http만 요구한다. dispatch마다 stream이 아닌 응답 하나를 쓴다."""

    def __init__(self, config, wal, index, attempt, *, expected_post=None, transport=None):
        self.config, self.wal, self.index, self.attempt = config, wal, index, attempt
        # 한 실행의 worker는 게이트 하나를 공유해야 한다. 단독 클라이언트도 계획된 한도를 따른다.
        self.transport = transport or _Transport(config["llm_http_max_concurrency"])
        self.last_usage = None
        self.receipts = []
        self.totals = dict.fromkeys(TOKENS, 0)
        self.dispatched = 0
        self.expected_post = expected_post
        self.product_state = None
        self.retry_request = None

    def _stream_chat_http(self, messages, *, tag, use_grammar, max_tokens, quiet, temperature,
                          response_format, seed, enable_thinking, thinking_token_budget=None):
        _require(use_grammar is True and type(temperature) in (int, float) and temperature == 0
                 and isinstance(response_format, dict) and response_format,
                 "UNBOUND_GENERATION")
        schema = response_format.get("json_schema", {}).get("name")
        product = schema == PRODUCT_ALIGNMENT_SCHEMA_NAME
        _require(product == (tag == PRODUCT_ALIGNMENT_TAG), "PRODUCT_TAG_SCHEMA")
        _require(self.dispatched == len(self.receipts), "UNRESOLVED_DISPATCH")
        _require(self.product_state is None or (product and self.product_state == "retry"),
                 "PRODUCT_RETRY_ORDER")
        extra = {}
        _same(self.config["generation"], _generation(), "UNBOUND_GENERATION")
        body = dict(self.config["generation"], model=MODEL, messages=messages, max_tokens=max_tokens,
                    response_format=response_format, seed=seed)
        if product:
            retry = self.product_state == "retry"
            pins = _product_pins()
            _same({k: self.config.get(k) for k in pins}, pins, "PRODUCT_CONFIG_DRIFT")
            _require(enable_thinking is True and type(thinking_token_budget) is int
                     and thinking_token_budget == PRODUCT_ALIGNMENT_THINKING_BUDGET
                     and type(max_tokens) is int and max_tokens == PRODUCT_ALIGNMENT_MAX_TOKENS,
                     "UNBOUND_GENERATION")
            _require(self.transport.limit == self.config["llm_http_max_concurrency"] <= OPERATING_HTTP_LIMIT,
                     "PRODUCT_TRANSPORT_LIMIT")
            extra = _product_dispatch(self.config, retry)
            _require(_hash(response_format) == extra["product_alignment_schema_sha256"], "PRODUCT_SCHEMA_DRIFT")
            body.update(enable_thinking=True, chat_template_kwargs={"enable_thinking": True},
                        thinking_token_budget=thinking_token_budget)
            request = _hash([messages, seed])
            _require(not retry or request == self.retry_request, "PRODUCT_RETRY_DRIFT")
            extra["product_input_sha256"] = request
        else:
            _require(enable_thinking is False and thinking_token_budget is None, "UNBOUND_GENERATION")
        if self.expected_post is not None and self.dispatched == 0:
            _require(schema == _T1, "FIRST_T1_REQUIRED")
        judge = _judge_observation(messages, self.expected_post) if schema == _T1 else None
        from llm_batch.hybrid_m3.uev_verifier import UEV_SCHEMA_NAME
        if schema == UEV_SCHEMA_NAME:
            _require(_hash(response_format) == self.config["uev_schema_sha256"], "UEV_SCHEMA_DRIFT")
        if product:
            self.product_state = "sent"
        self.last_usage = None
        self.dispatched += 1
        ordinal = self.dispatched
        call_id = _hash([self.attempt, ordinal])
        # 한도가 찼으면 여기서 기다린다. slot을 얻기 전에는 기록하지도 보내지도 않는다.
        slot = self.transport.acquire()
        try:
            self.wal.append("dispatch", self.index, dict(attempt_id=self.attempt, call_id=call_id,
                            ordinal=ordinal, request_sha256=_hash(body), model=MODEL, tag=tag,
                            schema=schema, judge=judge, transport=dict(slot=slot), **extra))
            self.transport.sent()
            window = dict(slot=slot, send_ns=self.wal.elapsed())
            logged = False
            try:
                if self.config["offline_stub"]:
                    quote = self.expected_post["body"] if judge and judge["candidate_count"] else ""
                    response = _stub(call_id, schema, quote=quote)
                    window["recv_ns"] = self.wal.elapsed()
                else:
                    try:
                        result = _post_completion(self.config, body)
                    finally:
                        window["recv_ns"] = self.wal.elapsed()
                    if product and result.status_code in (400, 422):
                        logged = True
                        evidence = _rejection_usage(result.content)
                        self.receipts.append(self.wal.append("product_rejection", self.index, dict(
                            attempt_id=self.attempt, call_id=call_id, status=result.status_code,
                            response_sha256=_sha(result.content), transport=window, **evidence)))
                        billed = evidence["usage"] if isinstance(evidence["usage"], dict) else {}
                        for key, count in billed.items():
                            self.totals[key] += count
                        if not retry:
                            self.product_state, self.retry_request = "retry", request
                        else:
                            self.product_state = "deferred"
                        raise _ProductRejection(result.status_code, billed)
                    if schema == UEV_SCHEMA_NAME and result.status_code in (400, 422):
                        logged = True
                        self.wal.append("uev_rejection", self.index, dict(
                            attempt_id=self.attempt, call_id=call_id, status=result.status_code,
                            response_sha256=_sha(result.content), transport=window, **_rejection_usage(result.content)))
                        raise Violation(f"UEV_DISPATCH_HTTP_{result.status_code}")
                    result.raise_for_status()
                    _require(result.status_code == 200, "INVALID_COMPLETION")
                    response = _load(result.content)
                outcome = {}
                try:
                    self.last_usage, content = _completion(response, response_format)
                except Violation as error:
                    if not product or str(error) not in ("PRODUCT_CONTENT_INVALID", "RESPONSE_CONTENT_INVALID",
                                                         "INVALID_COMPLETION"):
                        raise
                    # 과금된 토큰을 검증기 누적값에 남긴다. 검증기 parser는 빈 content를 불확실로 보고 거부한다.
                    # 잘린 답이 유효한 JSON처럼 보였더라도 마찬가지다.
                    self.last_usage, content = _usage(response, MODEL), ""
                    self.product_state = "deferred"
                    outcome["invalid_product_content"] = True
                receipt = dict(attempt_id=self.attempt, call_id=call_id, id=response["id"],
                               model=response["model"], usage=self.last_usage, response_sha256=_hash(response),
                               provenance="SYNTHETIC" if self.config["offline_stub"] else "PROVIDER_REPORTED",
                               transport=window, **outcome)
                logged = True
                self.receipts.append(self.wal.append("usage", self.index, receipt))
            except Exception as exc:
                if not logged:
                    # 응답 없는 dispatch 뒤에 보류할 수 있는 것은 product 단계뿐이다.
                    # 실패 receipt는 slot을 닫지만 정확한 토큰 합계는 증명하지 못한다.
                    failure = self.wal.append("transport_failure", self.index, dict(
                        attempt_id=self.attempt, call_id=call_id, error=type(exc).__name__, transport=window))
                    if product and not self.config["offline_stub"]:
                        self.receipts.append(failure)
                        self.product_state = "deferred"
                raise
        finally:
            self.transport.release()
        for key in TOKENS:
            self.totals[key] += self.last_usage[key]
        return content


def _resources(stack, config):
    if config["offline_stub"] and not config["offline_stub_catalog"]:
        return {}
    from llm_batch.hybrid_m3 import HybridCatalog
    from llm_batch.hybrid_m3.official_catalog import OfficialPlatformCatalog
    from llm_batch.hybrid_m3.work_entity_graph import WorkEntityGraph
    paths = config["databases"]
    catalog = stack.enter_context(closing(HybridCatalog(paths["catalog"])))
    catalog.db.execute("PRAGMA query_only=ON")
    official = stack.enter_context(closing(OfficialPlatformCatalog(paths["official_catalog_v3"])))
    graph = stack.enter_context(closing(WorkEntityGraph(paths["work_entity_graph"], preload=False)))
    return dict(catalog=catalog, official_catalog=official, work_entity_graph=graph)


def _check_product(post, result, state):
    """삼켜진 호출 전 위반이 측정된 보류로 둔갑해서는 안 된다."""
    from llm_batch.hybrid_m3.pipeline import _comment_speaker_roles, _extract_post_channels
    from llm_batch.hybrid_m3.product_alignment_verifier import has_product_alignment_signal
    from llm_batch.hybrid_m3.output_tiers import PRODUCT_DEFER_PREFIX, LLM_PRODUCT_UNCERTAIN_DEFER
    identity = result["identity"]
    published = identity["publication_status"] == "published"
    fields, _ = _extract_post_channels(post)
    needed = published and has_product_alignment_signal(fields["title"], fields["body"], _comment_speaker_roles(post))
    _require(state != "retry" and needed == (state is not None), "PRODUCT_DISPATCH_REQUIRED")
    if state == "deferred":
        _require(any(line.startswith(PRODUCT_DEFER_PREFIX + LLM_PRODUCT_UNCERTAIN_DEFER + ";")
                     for line in identity["reason_lines"]), "PRODUCT_DEFERRAL_REQUIRED")


def _measure_row(index, row, spec, wal, shared, transport):
    from llm_batch.hybrid_m3 import HybridM3Pipeline, OfficialMetaCache
    from llm_batch.search.client import MCPClient
    config = spec["config"]
    attempt = _attempt(wal.claim, index, row["post_id"])
    wal.append("attempt", index, dict(attempt_id=attempt, post_id=row["post_id"], input_sha256=_hash(row)))
    post = _pipeline_post(row)
    client = _MeasuredClient(config, wal, index, attempt, expected_post=_judge_post(post),
                             transport=transport)
    endpoints = config["mcp_endpoints"]
    mcp = None if not endpoints else MCPClient(endpoint=endpoints[(index - 1) % len(endpoints)])
    pipeline = HybridM3Pipeline(llm=client, mcp=mcp, enable_t2=mcp is not None,
                                meta_cache=OfficialMetaCache(None, writable=False),
                                verifier_mode=config["verifier_mode"], enable_adversarial=config["adversarial"],
                                parallel_count=spec["effective_parallel"], **shared)
    pipeline.orchestrator.run_id = spec["run_id"]
    _require(pipeline.product_alignment_mode == config["product_alignment_mode"], "PRODUCT_MODE_DRIFT")
    item = pipeline.process_post(post)
    result = item.model_dump(mode="json")
    pipeline.verify_final_source_context_serialization(item, result, stage="single_exposure")
    _require(client.receipts and client.dispatched == len(client.receipts), "USAGE_MISSING")
    _check_product(post, result, client.product_state)
    observed = pipeline.orchestrator._last_ctx.token_usage
    _same(client.totals, observed, "PIPELINE_USAGE_MISMATCH")
    _same(row["post_id"], result["post_id"], "OUTPUT_ID")
    _require(result["identity"]["publication_status"] in STATUSES, "OUTPUT_STATUS")
    seal = wal.append("decision_seal", index, dict(attempt_id=attempt, receipts=client.receipts,
                                                   pipeline_usage=observed, result_sha256=_hash(result)))
    return result, seal


def _dashboard(spec, manifest, phase):
    from tools.attach_manifest_dashboard import _snapshot, _post_items
    from urllib.request import urlopen
    policy = spec["dashboard_policy"]
    url = policy["url"]
    with urlopen(url + "/api/health", timeout=5) as response:
        health = _load(response.read())
    _require(health.get("service") == "expert-pipeline-monitor" and health.get("standalone") is True
             and health.get("ok") is True and type(health.get("pid")) is int and health["pid"] > 0,
             "DASHBOARD_HEALTH")
    line = f"[manifest-attach] run_id={spec['run_id']} {phase} completed={manifest['completed_count']}"
    snap = _snapshot(manifest, started_at=manifest["started_at"], summary_limit=100)
    reply = _post_items(url, [dict(kind="status_snapshot", data=snap), dict(kind="log", line=line)],
                        token=os.environ.get("DASHBOARD_INGEST_TOKEN", "").strip())
    _require(reply.get("ok") is True and reply.get("accepted") == 2, "DASHBOARD_ACK")
    ack = dict(pid=health["pid"], port=policy["port"], accepted=2, log=line)
    print(json.dumps(ack), flush=True)
    return ack


def _manifest(spec, claim, completed):
    root = Path(spec["output_root"])
    return dict(run_id=spec["run_id"], input_file=spec["input_path"], output_file=str(root / "results.json"),
                started_at=claim["started_at"], input_post_count=spec["input_row_count"],
                requested_parallel=spec["requested_parallel"], effective_parallel=spec["effective_parallel"],
                llm_http_max_concurrency=spec["llm_http_max_concurrency"],
                image_policy=spec["image_policy"], completed_count=completed, failed_count=0, pending_count=0,
                flushed_count=completed if completed == spec["input_row_count"] else 0,
                large_run_complete=completed == spec["input_row_count"], dashboard_enabled=True,
                run_spec_sha256=spec["run_spec_sha256"], plan_pin=claim["pin"])


def _run(spec, rows, pin):
    root = Path(spec["output_root"])
    claim = dict(run_id=spec["run_id"], pin=pin, nonce=uuid.uuid4().hex, started_at=time.time(),
                 pid=os.getpid(), execution_mode=MODE)
    early = _dashboard(spec, _manifest(spec, claim, 0), "START")
    if spec["config"]["uev_preflight_required"]:
        claim["uev_preflight"] = _preflight(spec, pin, claim["nonce"])
        _verify_preflight(spec, claim)
    _consume(spec, pin, claim)
    _write(root / "claim.json", claim)
    with ExitStack() as stack:
        shared = _resources(stack, spec["config"])
        stream = stack.enter_context((root / "wal.jsonl").open("xb"))
        wal = _Wal(stream, claim)
        wal.append("start", 0, dict(claim=claim, dashboard=early, run_spec_sha256=spec["run_spec_sha256"]))
        transport = _Transport(spec["llm_http_max_concurrency"])
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=spec["effective_parallel"]))
        futures = {pool.submit(_measure_row, i, row, spec, wal, shared, transport): i
                   for i, row in enumerate(rows, 1)}
        completed = {}
        next_update = time.monotonic() + 2
        for future in as_completed(futures):
            completed[futures[future]] = future.result()
            if time.monotonic() >= next_update and len(completed) < len(rows):
                _dashboard(spec, _manifest(spec, claim, len(completed)), "RUNNING")
                next_update = time.monotonic() + 2
        results = [completed[i][0] for i in range(1, len(rows) + 1)]
        _write(root / "results.json", results)
        for index, result in enumerate(results, 1):
            seal = completed[index][1]
            wal.append("decision_link", index, dict(decision_seal=seal,
                       decision_id=_hash([claim, index, seal, result])))
        # 카운터는 관측한 그대로 기록한다. 통과 여부는 이 프로세스가 아니라 readback이 정한다.
        observed = transport.summary(spec["config"])
        wal.append("finish", 0, dict(results_sha256=_hash(results), row_count=len(rows), transport=observed))
    manifest = _manifest(spec, claim, len(rows))
    late = _dashboard(spec, manifest, "END")
    _require(early["pid"] == late["pid"], "DASHBOARD_PID")
    manifest.update(dashboard=[early, late], wal_sha256=wal.digest.hexdigest(),
                    results_sha256=_sha(_encode(results) + b"\n"), transport=observed)
    _require(_file_hash(root / "wal.jsonl") == manifest["wal_sha256"]
             and _file_hash(root / "results.json") == manifest["results_sha256"], "WRITE_DRIFT")
    verify_plan(root / "plan.json", expected_pin=pin)
    _write(root / "manifest.json", manifest)
    with _registry(spec, write=True) as db:
        matched = db.execute("UPDATE runs SET terminal=? WHERE id=? AND pin=? AND claim=? AND terminal IS NULL",
                             (_hash(manifest), spec["run_id"], pin, _hash(claim)))
        _require(matched.rowcount == 1, "REGISTRY_FINALIZATION")


def expert_cli(argv):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--single-exposure-plan", type=Path, required=True)
    parser.add_argument("--plan-pin", required=True)
    parser.add_argument("--parallel", type=int, required=True)
    args = parser.parse_args(argv)
    spec, rows, pin = verify_plan(args.single_exposure_plan, fresh=True, expected_pin=args.plan_pin)
    _require(args.parallel == spec["requested_parallel"], "PARALLEL")
    _require(not any(k.startswith(("MCP_", "M3_", "LLM_", "PIPELINE_")) for k in os.environ),
             "UNBOUND_ENVIRONMENT")
    _run(spec, rows, pin)
    return 0


def _transport_claim(spec, manifest):
    """WAL과 비교하기 전에 저장된 카운터가 자체 조건에 맞는지 확인한다."""
    limit = spec["llm_http_max_concurrency"]
    stored = manifest.get("transport")
    _require(isinstance(stored, dict), "TRANSPORT_MISSING")
    _require(set(stored) == {*TRANSPORT_COUNTERS, "preflight_separate"}
             and all(type(stored[key]) is int for key in TRANSPORT_COUNTERS), "TRANSPORT_FIELDS")
    _require(type(manifest.get("llm_http_max_concurrency")) is int and stored["limit"] == limit
             == manifest["llm_http_max_concurrency"], "TRANSPORT_LIMIT_MISMATCH")
    _require(stored["peak"] >= 0, "TRANSPORT_PEAK_INVALID")
    _require(stored["peak"] <= limit, "TRANSPORT_CONCURRENCY_EXCEEDED")
    _require(stored["acquire_count"] == stored["release_count"] and stored["in_flight_at_end"] == 0,
             "TRANSPORT_SLOT_LEAK")
    _same(stored["preflight_separate"], _preflight_separate(spec["config"]), "TRANSPORT_PREFLIGHT")
    return stored


def _replay(spec, rows, claim, raw, results, dashboard, transport):
    """저장된 합계를 믿지 않고 dispatch/종결 쌍과 판정 link를 다시 만든다."""
    n = len(rows)
    _require(isinstance(results, list) and len(results) == n, "OUTPUT_COUNT")
    # elapsed는 0에서 시작하므로, 첫 시각이 음수면 시간이 거꾸로 간 경우와 똑같이 거부한다.
    previous, elapsed, next_link = _hash(claim), 0, 1
    states, response_ids = {}, set()
    limit, slots, open_calls, wal_peak = spec["llm_http_max_concurrency"], set(), 0, 0
    max_slot = closed = 0
    rejections = failures = invalid_content = unverified_rejections = 0
    synthetic = spec["config"]["offline_stub"]
    _verify_preflight(spec, claim)
    lines = raw.splitlines(keepends=True)
    for position, line in enumerate(lines, 1):
        event = _load(line)
        _require(set(event) == {"kind", "index", "elapsed_ns", "previous", "payload"}
                 and event["previous"] == previous and line == _encode(event) + b"\n", "WAL_CHAIN")
        previous = _sha(line)
        kind, index, payload = event["kind"], event["index"], event["payload"]
        _require(type(index) is int and type(event["elapsed_ns"]) is int
                 and event["elapsed_ns"] >= elapsed and isinstance(payload, dict), "WAL_FIELDS")
        elapsed = event["elapsed_ns"]
        if position == 1:
            _require(kind == "start" and index == 0, "WAL_START")
            _same(payload, dict(claim=claim, dashboard=dashboard[0], run_spec_sha256=spec["run_spec_sha256"]),
                  "WAL_PREBIND")
            continue
        if position == len(lines):
            _require(kind == "finish" and index == 0, "WAL_FINISH")
            # 저장된 요약이 아니라 WAL 줄에서 센 값이다.
            _require(transport["acquire_count"] == len(slots) == transport["dispatch_count"],
                     "TRANSPORT_DISPATCH_MISMATCH")
            _require(slots == set(range(1, len(slots) + 1)) and open_calls == 0, "TRANSPORT_WAL_FIELDS")
            _require(wal_peak <= transport["peak"], "TRANSPORT_PEAK_UNDERREPORTED")
            _same(payload.get("transport"), transport, "TRANSPORT_WAL_SUMMARY")
            _same(payload, dict(row_count=n, results_sha256=_hash(results), transport=transport),
                  "WAL_RESULTS")
            continue
        _require(1 <= index <= n, "ROW_INDEX")
        row, result = rows[index - 1], results[index - 1]
        pid = row["post_id"]
        attempt = _attempt(claim, index, pid)
        if kind == "attempt":
            _require(index not in states, "DUPLICATE_ATTEMPT")
            _same(payload, dict(attempt_id=attempt, post_id=pid, input_sha256=_hash(row)), "ATTEMPT_ID")
            states[index] = dict(index=index, post_id=pid, attempt_id=attempt, start_ns=elapsed,
                                 pending=None, receipts=[], usage=dict.fromkeys(TOKENS, 0))
            continue
        _require(index in states, "ATTEMPT_MISSING")
        state = states[index]
        if kind == "decision_link":
            _require("decision_seal" in state and index == next_link, "LINK_ORDER_OR_SEAL")
            seal = state["decision_seal"]
            _same(payload, dict(decision_seal=seal, decision_id=_hash([claim, index, seal, result])),
                  "DECISION_LINK")
            state["decision_link"] = payload["decision_id"]
            next_link += 1
            continue
        _require("decision_seal" not in state and next_link == 1, "EVENT_AFTER_SEAL")
        _require(payload.get("attempt_id") == attempt, "ATTEMPT_ID")
        if kind in ("dispatch", "usage", "product_rejection", "transport_failure"):
            _require(isinstance(payload.get("transport"), dict), "TRANSPORT_MISSING")
            window = payload["transport"]
        if kind == "dispatch":
            ordinal = len(state["receipts"]) + 1
            schema, judge = payload.get("schema"), payload.get("judge")
            _require(ordinal != 1 or schema == _T1, "FIRST_T1_REQUIRED")
            product = schema == PRODUCT_ALIGNMENT_SCHEMA_NAME
            _require(product == (payload.get("tag") == PRODUCT_ALIGNMENT_TAG), "PRODUCT_TAG_SCHEMA")
            retry = state.get("product") == "retry"
            _require("product" not in state or (product and retry), "PRODUCT_RETRY_ORDER")
            extra = {}
            if product:
                _require(limit <= OPERATING_HTTP_LIMIT and (not synthetic or spec["config"]["offline_stub_catalog"]),
                         "PRODUCT_TRANSPORT_LIMIT")
                extra = _product_dispatch(spec["config"], retry)
                source = payload.get("product_input_sha256")
                _require(re.fullmatch("[0-9a-f]{64}", source) and
                         (not retry or state["product_input"] == source), "PRODUCT_RETRY_DRIFT")
                extra["product_input_sha256"] = source
                _same({k: payload.get(k) for k in extra}, extra, "PRODUCT_GENERATION_DRIFT")
                state.update(product="sent", product_input=source, fallback=retry)
            quote = ""
            if schema == _T1:
                _require(isinstance(judge, dict) and judge.get("ocr_present") is False, "JUDGE_OCR_MISMATCH")
                count = judge.get("candidate_count")
                _require(type(count) is int and count >= 0, "JUDGE_CANDIDATES")
                post = _judge_post(_pipeline_post(row))
                _same(judge["post_sha256"], _hash(post), "JUDGE_POST_MISMATCH")
                if synthetic and count:
                    quote = post["body"]
                if ordinal == 1:
                    state["first_t1"] = judge
            else:
                _require(judge is None, "UNEXPECTED_JUDGE")
            _require(state["pending"] is None and payload.get("model") == MODEL
                     and payload.get("call_id") == _hash([attempt, ordinal])
                     and type(payload.get("ordinal")) is int and payload["ordinal"] == ordinal
                     and re.fullmatch("[0-9a-f]{64}", payload["request_sha256"])
                     and type(payload["tag"]) is str and payload["tag"]
                     and set(payload) == {"attempt_id", "model", "ordinal", "call_id", "tag", "request_sha256",
                                          "schema", "judge", "transport", *extra},
                     "DISPATCH")
            _require(set(window) == {"slot"} and type(window["slot"]) is int
                     and window["slot"] not in slots, "TRANSPORT_WAL_FIELDS")
            slots.add(window["slot"])
            open_calls += 1
            max_slot = max(max_slot, window["slot"])
            # dispatch 줄은 slot을 쥔 동안에만 쓰고, slot은 결과 줄을 쓸 때까지 쥔다.
            # 따라서 응답 없는 dispatch가 한도보다 많으면 위반이다. slot 번호는 누적 획득 횟수이기도 하며,
            # slot은 결과 줄을 쓴 뒤에만 반환한다. 그래서 다른 보유자가 아직 dispatch를 기록하지 않았어도
            # 이 시점에 쥐고 있던 slot은 max_slot - closed개다. 순서만으로는 검사하지 않는다.
            # 한도 안의 두 worker가 slot 2와 1을 어느 순서로든 기록할 수 있기 때문이다.
            wal_peak = max(wal_peak, open_calls, max_slot - closed)
            _require(wal_peak <= limit, "TRANSPORT_WAL_OVERLAP_EXCEEDED")
            state["pending"] = payload["call_id"]
            state["schema"] = schema
            state["quote"] = quote
            state["window"] = window["slot"], elapsed
        elif kind in ("usage", "product_rejection", "transport_failure"):
            _require(state["pending"] and payload["call_id"] == state["pending"], "UNMATCHED_RECEIPT")
            schema, quote = state.pop("schema"), state.pop("quote")
            product = schema == PRODUCT_ALIGNMENT_SCHEMA_NAME
            slot, sent_after = state.pop("window")
            _require(set(window) == {"slot", "send_ns", "recv_ns"} and window["slot"] == slot
                     and all(type(window[key]) is int for key in window)
                     and window["send_ns"] >= 0 and window["recv_ns"] >= 0
                     and sent_after <= window["send_ns"] <= window["recv_ns"] <= elapsed,
                     "TRANSPORT_WAL_INTERVAL")
            open_calls -= 1
            closed += 1
            if kind != "usage":
                _require(product and not synthetic, "UNEXPECTED_FAILURE")
                keys = {"attempt_id", "call_id", "transport"}
                if kind == "product_rejection":
                    _require(set(payload) == keys | {"status", "response_sha256", "usage"}
                             and type(payload["status"]) is int and payload["status"] in (400, 422)
                             and re.fullmatch("[0-9a-f]{64}", payload["response_sha256"]), "PRODUCT_REJECTION")
                    state["product"] = "deferred" if state["fallback"] else "retry"
                    rejections += 1
                    if payload["usage"] == "unverified":
                        unverified_rejections += 1
                    elif payload["usage"] is not None:
                        billed = _token_counts(payload["usage"])
                        _same(billed, payload["usage"], "PRODUCT_REJECTION")
                        for key in TOKENS:
                            state["usage"][key] += billed[key]
                else:
                    _require(set(payload) == keys | {"error"} and type(payload["error"]) is str
                             and payload["error"], "PRODUCT_FAILURE")
                    state["product"] = "deferred"
                    failures += 1
                state["pending"] = None
                state["receipts"].append(previous)
                continue
            usage = _usage(payload, MODEL)
            flags = set()
            if "invalid_product_content" in payload:
                _require(product and not synthetic and payload["invalid_product_content"] is True,
                         "PRODUCT_INVALID_CONTENT")
                flags.add("invalid_product_content")
                state["product"] = "deferred"
                invalid_content += 1
            _require(set(payload) == {"attempt_id", "call_id", "model", "id", "usage", "response_sha256",
                                      "provenance", "transport", *flags} and usage == payload["usage"]
                     and re.fullmatch("[0-9a-f]{64}", payload["response_sha256"])
                     and payload["provenance"] == ("SYNTHETIC" if synthetic else "PROVIDER_REPORTED"),
                     "RECEIPT_FIELDS")
            _require(payload["id"] not in response_ids and payload["id"] != claim.get("uev_preflight", {}).get("id"),
                     "DUPLICATE_RECEIPT")
            if synthetic:
                response = _stub(state["pending"], schema, quote=quote)
                _require(response["usage"] == usage and payload["response_sha256"] == _hash(response)
                         and response["id"] == payload["id"], "STUB_RECEIPT")
            response_ids.add(payload["id"])
            state["pending"] = None
            state["receipts"].append(previous)
            for key in TOKENS:
                state["usage"][key] += usage[key]
        elif kind == "decision_seal":
            _require(state["receipts"] and state["pending"] is None, "USAGE_MISSING")
            _same(result["post_id"], pid, "OUTPUT_ID")
            status = result["identity"]["publication_status"]
            _require(status in STATUSES, "OUTPUT_STATUS")
            _same(payload, dict(attempt_id=attempt, receipts=state["receipts"],
                                pipeline_usage=state["usage"], result_sha256=_hash(result)),
                  "DECISION_SEAL")
            _check_product(_pipeline_post(row), result, state.get("product"))
            state.update(decision_seal=previous, status=status, processing_ns=elapsed - state["start_ns"],
                         calls=len(state["receipts"]), binding_status="BOUND")
            del state["pending"], state["start_ns"], state["receipts"]
        else:
            raise Violation("UNKNOWN_EVENT")
    _require(next_link == n + 1 and len(states) == n and elapsed > 0, "INCOMPLETE_WAL")
    ordered = [states[i] for i in range(1, n + 1)]
    return dict(rows=ordered, row_count=n, calls=closed, wall_ns=elapsed,
                product_rejections=rejections, unverified_rejections=unverified_rejections,
                product_failures=failures, invalid_product_content=invalid_content,
                transport=dict(transport, wal_recomputed=dict(
                    peak=wal_peak, sample_dispatch_count=len(slots), sample_terminal_count=closed)),
                posts_per_hour=n * 3_600_000_000_000 / elapsed,
                **{status: sum(s["status"] == status for s in ordered) for status in STATUSES},
                **{key: sum(s["usage"][key] for s in ordered) for key in TOKENS})


def _evidence(root, name):
    path = root / name
    _require(path.is_file() and not path.is_symlink() and path.stat().st_nlink == 1,
             "MISSING_OR_ALIASED_" + path.stem.upper())
    return path.read_bytes()


def _json_evidence(root, name):
    raw = _evidence(root, name)
    value = _load(raw)
    _require(raw == _encode(value) + b"\n", "NONCANONICAL_" + Path(name).stem.upper())
    return value


def _read_rejection(root, spec, pin, probe):
    attempt_id, status, receipt_sha = probe
    _require(status is not None, "PREFLIGHT_INCOMPLETE")
    try:
        proof = _json_evidence(root, "uev_rejection.json")
        _require(isinstance(proof, dict) and _hash(proof) == receipt_sha
                 and proof["run_id"] == spec["run_id"] and proof["pin"] == pin
                 and proof["attempt_id"] == attempt_id and proof["status"] == status
                 and proof["schema_sha256"] == spec["config"]["uev_schema_sha256"]
                 and proof["request_sha256"] == _hash(_preflight_body(spec["config"]))
                 and re.fullmatch("[0-9a-f]{64}", proof["response_sha256"])
                 and (status == 200 or proof["reason_code"] == f"UEV_PREFLIGHT_HTTP_{status}"),
                 "UEV_REJECTION_TAMPERED")
        return proof["reason_code"]
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
        raise Violation("UEV_REJECTION_TAMPERED") from exc


def _readback(plan_path, expected_pin):
    spec, rows, pin = verify_plan(plan_path, expected_pin=expected_pin)
    root = Path(spec["output_root"])
    run_id = spec["run_id"]
    with _registry(spec) as db:
        db.execute("BEGIN")
        record = db.execute("SELECT claim, terminal FROM runs WHERE id=? AND pin=?", (run_id, pin)).fetchone()
        _require(record, "PREBIND_MISMATCH")
        required = spec["config"]["uev_preflight_required"]
        probe = _probe_record(db, run_id) if required else None
        # 남아 있는 실패 파일이 등록된 claim이나 완료된 첫 기록을 가릴 수 없다.
        if record == (None, None) and probe:
            raise Violation(_read_rejection(root, spec, pin, probe))
        claim = _json_evidence(root, "claim.json")
        _require(claim["run_id"] == run_id and claim["pin"] == pin and claim["execution_mode"] == MODE,
                 "CLAIM_MISMATCH")
        _require(record[0] == _hash(claim) and record[1], "NO_FIRST_WRITE")
        if required:
            _require(probe == (claim["nonce"], 200, _hash(claim["uev_preflight"])), "UEV_PREFLIGHT_BINDING")
        ids = db.execute("SELECT post_id FROM posts WHERE run_id=?", (run_id,))
        _require({r[0] for r in ids} == set(map(str, spec["ordered_post_ids"])), "EXPOSURE_SCOPE")
    manifest = _json_evidence(root, "manifest.json")
    dashboard = manifest["dashboard"]
    pid = dashboard[0]["pid"]
    _require(type(pid) is int and pid > 0, "DASHBOARD_PID")
    _same(dashboard, [dict(pid=pid, port=spec["dashboard_policy"]["port"], accepted=2,
                           log=f"[manifest-attach] run_id={run_id} {phase} completed={count}")
                      for phase, count in (("START", 0), ("END", len(rows)))], "DASHBOARD_ACK")
    transport = _transport_claim(spec, manifest)
    raw = _evidence(root, "wal.jsonl")
    results = _json_evidence(root, "results.json")
    metrics = _replay(spec, rows, claim, raw, results, dashboard, transport)
    expected = _manifest(spec, claim, len(rows))
    expected.update(dashboard=dashboard, wal_sha256=_sha(raw), results_sha256=_sha(_encode(results) + b"\n"),
                    transport=transport)
    _same(manifest, expected, "TERMINAL_HASH_OR_MANIFEST")
    _require(record[1] == _hash(manifest), "TERMINAL_PIN")
    report = dict(contract_version=CONTRACT, execution_mode=MODE, run_id=run_id, plan_pin=pin,
                  run_spec_sha256=spec["run_spec_sha256"], wal_sha256=manifest["wal_sha256"],
                  binding_status="BOUND", fresh_execution_mode=True, actual_kpi_eligible=True,
                  measurement_parity="SINGLE_EXPOSURE_EXACT", reason_codes=[], actual_kpi_status="EXACT",
                  evidence_kind="SYNTHETIC" if spec["config"]["offline_stub"] else "PROVIDER_REPORTED",
                  production_enable_allowed=False, dashboard=dashboard, image_policy=spec["image_policy"],
                  uev_preflight=claim.get("uev_preflight"),
                  model_id=spec["model_id"], requested_parallel=spec["requested_parallel"],
                  effective_parallel=spec["effective_parallel"],
                  llm_http_max_concurrency=spec["llm_http_max_concurrency"], **metrics)
    if report["product_failures"] or report["unverified_rejections"]:
        report.update(actual_kpi_eligible=False, measurement_parity="NOT_ESTIMABLE",
                      actual_kpi_status="NOT_ESTIMABLE", reason_codes=["PRODUCT_USAGE_UNVERIFIED"])
    return dict(report, operating_11=_operating(spec, results, manifest, report))


def _gate_decisions(results):
    expected = dict(published=(True, "publish"), candidate_held=(False, "candidate_only"),
                    rejected=(False, "reject"))
    rows = bypassed = mismatched = 0
    for result in results:
        identity = result["identity"]
        decision = identity.get("promotion_decision")
        if not isinstance(decision, dict):
            continue
        rows += 1
        allowed, bypass, status = (decision.get(k) for k in ("publish_allowed", "bypassed_gate", "status"))
        # Python에서는 True == 1이고 False == 0이다. boolean 필드에 든 정수는 게이트 답이 아니다.
        typed = type(allowed) is bool and type(bypass) is bool and type(status) is str
        bypassed += bypass is not False
        mismatched += not typed or (allowed, status) != expected[identity["publication_status"]]
    return dict(row_count=len(results), decision_count=rows, bypassed_count=bypassed,
                status_mismatch_count=mismatched)


def _summarize(items):
    for item in items.values():
        item["ok"] = item["readback_ok"] and not item["external_required"]
    return dict(items=items, total=len(OPERATING_11), passed=sum(i["ok"] for i in items.values()),
                readback_passed=sum(i["readback_ok"] for i in items.values()),
                all_passed=all(i["ok"] for i in items.values()),
                failed_or_unverified=[name for name in OPERATING_11 if not items[name]["ok"]])


def _unverified_11():
    return _summarize({name: dict(readback_ok=False, external_required=[], evidence={})
                       for name in OPERATING_11})


def _operating(spec, results, manifest, report):
    """Wave 44 Stage 3 게이트. 여기 묶인 v1 readback만 사용하며 v4 실행에서 가져온 값은 없다.

    이 readback이 모든 부분을 증명한 항목만 ok다. 실행 디렉터리 밖의 증거가 필요한 부분은
    external_required에 적고 해당 항목은 false로 둔다.
    """
    n, config, transport = report["row_count"], spec["config"], report["transport"]
    gate = _gate_decisions(results)
    endpoints = config["mcp_endpoints"]
    recount = transport["wal_recomputed"]
    errors = report["product_rejections"] + report["product_failures"]

    def item(passed, evidence, *external):
        return dict(readback_ok=bool(passed), external_required=list(external), evidence=evidence)

    items = dict(
        ordered_output=item(len(set(spec["ordered_post_ids"])) == n == len(results), dict(
            input_row_count=n, input_order_sha256=spec["input_order_sha256"],
            results_sha256=manifest["results_sha256"])),
        terminal=item(manifest["completed_count"] == manifest["flushed_count"] == n
                      and manifest["failed_count"] == manifest["pending_count"] == 0, dict(
            completed=manifest["completed_count"], failed=manifest["failed_count"],
            pending=manifest["pending_count"], registry_terminal_sha256=_hash(manifest))),
        promotion_gate=item(gate["decision_count"] == n and not gate["bypassed_count"]
                            and not gate["status_mismatch_count"], gate),
        shadow_mode=item(report["execution_mode"] == MODE and report["production_enable_allowed"] is False, dict(
            execution_mode=report["execution_mode"], production_enable_allowed=False,
            output_scope="RUN_DIRECTORY_ONLY", v4_shadow_field="NOT_APPLICABLE")),
        ledger=item(report["actual_kpi_eligible"] and report["evidence_kind"] == "PROVIDER_REPORTED" and report["calls"] == recount[
            "sample_dispatch_count"] and all(row["binding_status"] == "BOUND" and "first_t1" in row
                                             for row in report["rows"]), dict(
            binding_status=report["binding_status"], measurement_parity=report["measurement_parity"],
            actual_kpi_status=report["actual_kpi_status"], evidence_kind=report["evidence_kind"],
            calls=report["calls"], first_t1_rows=sum("first_t1" in row for row in report["rows"]))),
        wal_links=item(all(row.get("decision_seal") and row.get("decision_link") for row in report["rows"]), dict(
            wal_sha256=report["wal_sha256"], sealed_and_linked=sum(
                bool(row.get("decision_seal") and row.get("decision_link")) for row in report["rows"]))),
        parallel=item(report["requested_parallel"] == report["effective_parallel"] == OPERATING_PARALLEL, dict(
            requested=report["requested_parallel"], effective=report["effective_parallel"],
            required=OPERATING_PARALLEL)),
        sixteen_shards=item(_approved_shards(endpoints), dict(
            planned_endpoint_count=len(endpoints), required=OPERATING_SHARDS,
            planned_endpoints_sha256=_hash(endpoints),
            approved_endpoints_sha256=_hash(list(APPROVED_SIXTEEN_SHARDS))),
            "health_16_of_16", "no_send_outside_planned_endpoints"),
        # product 실패도 보류 판정을 봉인할 수 있다. 이를 오류 없음으로 인증하면 안 된다.
        transport=item(not errors and not report["invalid_product_content"]
                       and transport["limit"] == OPERATING_HTTP_LIMIT and transport["peak"] <= transport["limit"]
                       and transport["acquire_count"] == transport["release_count"]
                       == recount["sample_dispatch_count"] == recount["sample_terminal_count"]
                       and recount["peak"] <= transport["limit"] and transport["in_flight_at_end"] == 0, dict(
            transport, required_limit=OPERATING_HTTP_LIMIT, llm_http_errors=errors, invalid_uev=0,
            invalid_product_content=report["invalid_product_content"]),
            "search_errors_zero"),
        final_snapshot=item(len(results) == n and manifest["large_run_complete"] is True, dict(
            result_rows=len(results), result_bytes=len(_encode(results)) + 1,
            results_sha256=manifest["results_sha256"], end_attach=manifest["dashboard"][1]),
            "dashboard_received_n_of_n"),
        release=item(True, dict(
            release_sha256=spec["release_sha256"], model_id=spec["model_id"],
            input_sha256=spec["input_sha256"], config_hash=spec["config_hash"],
            launcher_sha256=config["launcher_sha256"], prompt_fingerprints=spec["prompt_fingerprints"],
            catalog_db_hashes=spec["catalog_db_hashes"])))
    return _summarize(items)


def readback(plan_path, *, expected_pin=None):
    """readback 중에는 서비스 연결, 복구, 쓰기, 대체를 허용하지 않는다."""
    try:
        return _readback(plan_path, expected_pin)
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError,
            sqlite3.Error, OverflowError, RecursionError) as error:
        code = str(error) if isinstance(error, Violation) else "INVALID_EVIDENCE_" + type(error).__name__
        return dict(binding_status="UNBOUND", fresh_execution_mode=False, actual_kpi_eligible=False,
                    measurement_parity="NOT_ESTIMABLE", actual_kpi_status="NOT_ESTIMABLE",
                    reason_codes=["MEASUREMENT_NOT_BOUND_FRESH", code], operating_11=_unverified_11())
