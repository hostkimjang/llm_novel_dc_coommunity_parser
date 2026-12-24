"""브라우저와 브리지의 감사 JSONL을 연결한다. 시각이 앞에 붙은 Docker 로그도 읽는다.

python tools/audit_sidecar_v2.py --legacy DIR
python tools/audit_sidecar_v2.py --bridge FILE ... --sidecar FILE ... [--shards 16]
수집 구간은 어떤 순번에서든 시작할 수 있다. 시작과 끝의 누락까지 검사하려면 --bounds를 지정한다.
{"bridge:1":{"instance_id":"...", "before":10, "after":20, "in_flight":0}, ...}
숫자는 각 경계에서 마지막으로 발행한 seq다. 서비스와 샤드별로 /healthz에서 읽은
audit_v2 객체 두 개를 "before"와 "after"에 넣어도 된다.
샤드 16개 전체를 확인하려면 --shards 16과 --bounds를 함께 쓴다.
경계를 지정하지 않으면 제공된 구간 안의 기록만 판정한다.
"""
from __future__ import annotations

import argparse
import json
import math
import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path

COMMON = set("schema event origin run_id shard search_request_id attempt_id instance_id seq utc_ns "
             "mono_ns deadline_unix_ns budget_ms".split())
TERMINAL = {
    "bridge": {"outcome", "status", "elapsed_ms", "abort_ns"},
    "sidecar": set(("outcome provider cached results_count error_type stage elapsed_ms evidence_ids cleanup_ok "
                    "degraded deadline_exceeded timeout").split()),
}
EVENTS = {"bridge": {"dispatch", "terminal"}, "sidecar": {"start", "nav_dispatch", "diagnostic", "terminal"}}
COUNTERS = ("late aborted unresolved duplicate coverage_failed post_deadline_dispatch provider_timeout "
            "orphan degraded deadline_exceeded browser_transport_timeout budget_overruns").split()


def _rows(source):
    for row in source:
        if isinstance(row, str):
            line = row.strip()
            if not line:
                continue
            if not line.startswith("{") and '"schema"' not in line:
                if re.match(r"\d{4}-\d\d-\d\dT", line) or line.startswith(("[", "INFO:")):
                    continue
            try:
                row = json.loads(line[line.index("{"):])
            except ValueError:
                yield {}
                continue
        yield row if isinstance(row, dict) else {}


def audit(bridge, sidecar, *, shards=None, bounds=None):
    issues = {k: set() for k in COUNTERS}
    coverage = issues["coverage_failed"]
    attempts = defaultdict(lambda: defaultdict(list))
    streams = {}
    totals = defaultdict(int)
    for service, source in (("bridge", bridge), ("sidecar", sidecar)):
        for i, row in enumerate(_rows(source), 1):
            event = row.get("event")
            required = COMMON.copy()
            if event == "terminal":
                required.update(TERMINAL[service])
            if event == "nav_dispatch":
                required.add("provider")
            if event == "diagnostic":
                required.update(("evidence_id", "provider", "outcome", "stage", "error_type"))
            if (not required.issubset(row) or row.get("schema") != "v2" or row.get("service", service) != service
                    or not isinstance(event, str) or event not in EVENTS[service]
                    or any(not isinstance(row[k], str) or not row[k] for k in
                           ("attempt_id", "search_request_id", "instance_id", "origin"))
                    or not isinstance(row["shard"], (str, int)) or not row["shard"]
                    or any(type(row[k]) is not int or row[k] <= 0 for k in
                           ("seq", "mono_ns", "utc_ns", "deadline_unix_ns", "budget_ms"))):
                coverage.add(f"{service}:line:{i}")
                continue
            aid = row["attempt_id"]
            if (event == "terminal" and (type(row["elapsed_ms"]) not in (float, int)
                    or not math.isfinite(row["elapsed_ms"]) or row["elapsed_ms"] < 0)):
                coverage.add(aid)
            if event == "diagnostic" and not row["evidence_id"]:
                coverage.add(aid)
            key = f'{service}:{row["shard"]}'
            totals[key, "started"] += event in {"dispatch", "start"}
            totals[key, "finished"] += event == "terminal"
            if key in streams:
                prev = streams[key][1]
                if (row["instance_id"] != prev["instance_id"] or row["seq"] != prev["seq"] + 1
                        or row["mono_ns"] < prev["mono_ns"] or row["utc_ns"] < prev["utc_ns"]):
                    coverage.add(f"{key}:sequence:{i}")
            streams[key] = (streams.get(key, (row,))[0], row)
            attempts[aid][service, event].append(row)

    if not attempts:
        coverage.add("empty")
    if shards is not None:
        expected = {f"{side}:{i}" for side in EVENTS for i in range(1, shards + 1)}
        if bounds is None:
            coverage.add("missing_bounds")
        coverage.update(expected.symmetric_difference(streams if bounds is None else bounds))
    if bounds is not None:
        coverage.update(set(streams) - set(bounds))
        for key, edge in bounds.items():
            if not isinstance(edge, dict):
                coverage.add(key)
                continue
            before, after = edge.get("before"), edge.get("after")
            if isinstance(before, dict) and isinstance(after, dict):
                if (before.get("instance_id") != after.get("instance_id")
                        or before.get("in_flight") != 0 or after.get("in_flight") != 0):
                    coverage.add(key)
                for field in ("started", "finished"):
                    if (type(before.get(field)) is not int or type(after.get(field)) is not int
                            or after[field] - before[field] != totals[key, field]):
                        coverage.add(key)
                edge = dict(instance_id=after.get("instance_id"), in_flight=after.get("in_flight"),
                            before=before.get("seq"), after=after.get("seq"))
            if type(edge.get("before")) is not int or type(edge.get("after")) is not int:
                coverage.add(key)
            if edge.get("in_flight") != 0 or not edge.get("instance_id"):
                coverage.add(key)
            if key not in streams:
                if edge.get("before") is None or edge.get("before") != edge.get("after"):
                    coverage.add(key)
                continue
            first, last = streams[key]
            if (edge.get("before") != first["seq"] - 1 or edge.get("after") != last["seq"]
                    or edge.get("instance_id") != last["instance_id"]):
                coverage.add(key)

    for aid, events in attempts.items():
        for key in (("bridge", "dispatch"), ("sidecar", "start"), ("bridge", "terminal"), ("sidecar", "terminal")):
            if len(events[key]) != 1:
                issues["duplicate" if events[key] else "unresolved"].add(aid)
        dispatch, start, end, finish = (next(iter(events[key]), None) for key in (
            ("bridge", "dispatch"), ("sidecar", "start"), ("bridge", "terminal"), ("sidecar", "terminal")))
        records = [r for group in events.values() for r in group]
        if len(events["sidecar", "nav_dispatch"]) > 1:
            issues["duplicate"].add(aid)
        if any(any(row[k] != records[0][k] for k in ("origin", "run_id", "shard", "search_request_id",
                                                       "deadline_unix_ns", "budget_ms")) for row in records):
            issues["unresolved"].add(aid)
        side = [r for (s, _), rows in events.items() if s == "sidecar" for r in rows]
        if side and not dispatch:
            issues["orphan"].add(aid)
        if dispatch and start and start["utc_ns"] < dispatch["utc_ns"]:
            coverage.add(aid)
        if end:
            if end["outcome"] == "timeout":
                issues["browser_transport_timeout"].add(aid)
            if end["outcome"] != "reply" or end["abort_ns"] is not None:
                issues["aborted"].add(aid)
                if type(end["abort_ns"]) is not int:
                    coverage.add(aid)
            elif end["status"] != 200:
                issues["degraded"].add(aid)
            if dispatch and end["seq"] <= dispatch["seq"]:
                coverage.add(aid)
            if end["utc_ns"] > end["deadline_unix_ns"]:
                issues["budget_overruns"].add(aid)
        for row in side:
            expired = row["utc_ns"] > row["deadline_unix_ns"]
            if expired and row["event"] == "nav_dispatch":
                issues["post_deadline_dispatch"].add(aid)
            if end:
                cutoff = end["abort_ns"] if type(end["abort_ns"]) is int else end["utc_ns"]
                expired |= row["utc_ns"] > cutoff
            if expired:
                issues["late"].add(aid)
                issues["orphan"].add(aid)
            if (start and row["seq"] < start["seq"]) or (finish and row["seq"] > finish["seq"]):
                coverage.add(aid)
            if row.get("timeout") or "timeout" in str(row.get("error_type")).lower() or row.get("outcome") == "timeout":
                issues["provider_timeout"].add(aid)
            if row.get("deadline_exceeded") or row.get("outcome") == "deadline_exceeded":
                issues["deadline_exceeded"].add(aid)
        if finish:
            if (finish["degraded"] is not False or finish["cleanup_ok"] is not True
                    or finish["outcome"] not in ("success", "cached", "empty")):
                issues["degraded"].add(aid)
            count = finish["results_count"]
            if (any(type(finish[k]) is not bool for k in ("cached", "degraded", "deadline_exceeded", "timeout"))
                    or type(count) is not int or count < 0
                    or (finish["outcome"] == "success" and count == 0)
                    or (finish["outcome"] == "empty" and (count != 0 or finish["degraded"] is not False))
                    or finish["evidence_ids"] != [r["evidence_id"] for r in events["sidecar", "diagnostic"]]):
                coverage.add(aid)
            if (finish["outcome"] == "success" and not finish["cached"]
                    and not events["sidecar", "nav_dispatch"]):
                coverage.add(aid)
            if finish["cached"] and events["sidecar", "nav_dispatch"]:
                coverage.add(aid)
    consistent = not any(issues[k] for k in ("coverage_failed", "unresolved", "duplicate", "orphan"))
    return dict(attempts=len(attempts), accounting_consistent=consistent,
                coverage_scope="bounded" if bounds is not None else "segment",
                verdict="NO-GO" if any(issues.values()) else "GO",
                details={k: sorted(v) for k, v in issues.items() if v},
                **{k: len(v) for k, v in issues.items()})


def legacy(directory, shards=16):
    """구형 로그로 실패를 확인할 수는 있지만 v2 수집 범위가 충분한지는 입증할 수 없다."""
    counts = dict(dispatch=0, access=0, late=0, unresolved=0, access_orphan=0, aborted=0, coverage_failed=0)
    evidence = []
    for shard in range(1, shards + 1):
        fallback, access, errors, diagnostics = [], [], [], []
        for service in ("mcp-bridge", "browser-search"):
            paths = list(Path(directory).glob(f"warp-shards-{service}-{shard}-1.log"))
            if not paths:
                paths = list(Path(directory).glob(f"{service}-{shard}.log"))
            if len(paths) != 1:
                counts["coverage_failed"] += 1
                continue
            for line in paths[0].read_text(encoding="utf-8-sig").splitlines():
                try:
                    stamp, rest = line.split(" ", 1)
                    when = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
                    if "headless_google fallback:" in rest:
                        fallback.append(when)
                    elif '"POST /search HTTP/' in rest:
                        access.append(when)
                    elif "[browser-search] diagnostic " in rest:
                        diagnostics.append((when, json.loads(rest.split("diagnostic ", 1)[1])))
                    elif "[mcp-bridge] search_diagnostic " in rest:
                        data = json.loads(rest.split("search_diagnostic ", 1)[1])
                        if "browser_transport_timeout" in data["reasons"]:
                            errors.append((when, data))
                except (ValueError, KeyError, TypeError):
                    counts["coverage_failed"] += 1
        counts["dispatch"] += len(fallback)
        counts["access"] += len(access)
        counts["aborted"] += len(errors)
        for when in sorted(access):
            hit = next((x for x in fallback if -0.3 <= x - when <= 2), None)
            if hit is None:
                counts["access_orphan"] += 1
            else:
                fallback.remove(hit)
        for when in fallback:
            matches = [(ts, r) for ts, r in errors if 0 <= ts - when <= 2]
            request = matches[0][1] if len(matches) == 1 else {}
            if request:
                errors.remove(matches[0])
            # 같은 질의가 반복되면 새 구간이 시작된다. 이후 진단을 이전 질의에 연결하지 않는다.
            until = min((ts for ts, r in errors if ts > when and r.get("query") == request.get("query")),
                        default=float("inf"))
            candidates = [(ts, r) for ts, r in diagnostics if when < ts < until and request
                          and r.get("query") == request.get("query") and r.get("outcome") == "error"]
            late = len(candidates) == 1
            if late:
                diagnostics.remove(candidates[0])
            counts["late" if late else "unresolved"] += 1
            evidence.append(dict(shard=shard, search_request_id=request.get("search_request_id"),
                                 evidence_id=candidates[0][1].get("evidence_id") if late else None))
    return dict(counts, accounting_consistent=False, verdict="NO-GO", evidence=evidence,
                orphan=counts["late"] + counts["access_orphan"])


def _lines(paths):
    for path in paths:
        with path.open(encoding="utf-8-sig") as stream:
            yield from stream


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--legacy", type=Path)
    parser.add_argument("--bridge", nargs="+", type=Path)
    parser.add_argument("--sidecar", nargs="+", type=Path)
    parser.add_argument("--bounds", type=Path)
    parser.add_argument("--shards", type=int)
    args = parser.parse_args()
    if args.legacy:
        report = legacy(args.legacy, args.shards or 16)
    elif args.bridge and args.sidecar:
        bounds = json.loads(args.bounds.read_text(encoding="utf-8-sig")) if args.bounds else None
        report = audit(_lines(args.bridge), _lines(args.sidecar), shards=args.shards, bounds=bounds)
    else:
        parser.error("supply --legacy or both --bridge and --sidecar")
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["verdict"] == "GO" else 1


if __name__ == "__main__":
    raise SystemExit(main())
