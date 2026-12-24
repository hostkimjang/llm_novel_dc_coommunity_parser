"""저장된 작품 판정과 사람 확정 참조를 읽어 등급별 제목 정확도를 집계한다."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
import unicodedata

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from llm_batch.domain.confidence import normalize_confidence_label
from llm_batch.measurement.research_evaluation_snapshot import REFERENCE_KINDS, REFERENCE_SCHEMA


GRADES = ("High", "Medium", "Low")


def _read_json(path: Path) -> tuple[object, str]:
    data = path.read_bytes()
    return json.loads(data.decode("utf-8-sig")), hashlib.sha256(data).hexdigest()


def _post_id(value: object) -> str:
    if type(value) is int and value >= 0:
        return str(value)
    if isinstance(value, str) and value.strip():
        return value.strip()
    raise ValueError("게시글 ID가 비어 있거나 형식이 잘못되었습니다.")


def _title(value: object) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split()) if isinstance(value, str) else ""


def _grade(value: object) -> str | None:
    grade = normalize_confidence_label(value)
    if value is not None and grade is None:
        raise ValueError(f"알 수 없는 작품 식별 등급 {value!r}")
    return grade.capitalize() if grade is not None else None


def _predictions(result: object, manifest: object) -> tuple[str, dict]:
    if not isinstance(result, list) or not result or not isinstance(manifest, dict):
        raise ValueError("저장 결과와 실행 manifest의 형식이 잘못되었습니다.")
    run_id = manifest.get("run_id")
    counts_match = all(manifest.get(field) == len(result) for field in (
        "input_post_count", "completed_count", "flushed_count",
    ))
    if not isinstance(run_id, str) or not run_id or not counts_match or any(
        manifest.get(field) != 0 for field in ("failed_count", "pending_count")
    ):
        raise ValueError("누락이나 실패가 없는 저장 실행만 집계합니다.")

    rows = {}
    indexes = set()
    for row in result:
        identity = row["analysis_result"]["identity"]
        run = row["run_meta"]
        coordinate = run["decision_call_attempt_receipt"]["row"]
        post = _post_id(row["post_id"])
        index = coordinate["input_index"]
        if (post in rows or _post_id(coordinate["post_id"]) != post
                or run["run_id"] != run_id or coordinate["attempt_run_id"] != run_id
                or type(index) is not int or not 1 <= index <= len(result) or index in indexes):
            raise ValueError(f"저장 결과의 실행 ID 또는 게시글 좌표가 일치하지 않습니다. 게시글 {post}")
        title = _title((identity.get("novel_identity") or {}).get("official_title"))
        if not title:
            title = _title(identity.get("blocked_official_title"))
        grade = _grade(identity["identity_confidence"])
        if grade in GRADES and not title:
            raise ValueError(f"등급이 붙은 행에 작품명이 없습니다. 게시글 {post}")
        rows[post] = {"input_index": index, "grade": grade, "title": title}
        indexes.add(index)
    return run_id, rows


def _apply_grade_audit(predictions: dict, audit: object, run_id: str, result_sha: str) -> None:
    if (not isinstance(audit, dict) or audit.get("mode") != "stored_output_label_audit"
            or audit.get("prediction_run_id") != run_id or audit.get("input_post_count") != len(predictions)
            or result_sha not in audit["sources"].values()):
        raise ValueError("등급 재계산 기록의 실행 ID 또는 저장 결과 SHA-256이 일치하지 않습니다.")

    projected = {}
    for row in audit["graded_rows"]:
        post = _post_id(row["post_id"])
        prediction = predictions.get(post)
        if (prediction is None or not prediction["title"] or post in projected
                or _grade(row["saved_grade"]) != prediction["grade"]
                or _title(row["title"]) != prediction["title"] or row["grade"] not in GRADES):
            raise ValueError(f"등급 재계산 기록이 저장 결과와 일치하지 않습니다. 게시글 {post}")
        projected[post] = row["grade"]

    if any(row["grade"] in GRADES and post not in projected for post, row in predictions.items()):
        raise ValueError("등급 재계산 기록에서 기존 집계 대상 게시글을 찾지 못했습니다.")
    for post, grade in projected.items():
        predictions[post]["grade"] = grade


def _references(reference: object, run_id: str, result_sha: str, predictions: dict) -> dict:
    if (not isinstance(reference, dict) or reference.get("schema_version") != REFERENCE_SCHEMA
            or reference.get("run_id") != run_id or reference.get("result_sha256") != result_sha
            or not isinstance(reference.get("rows"), list)):
        raise ValueError("참조의 스키마, 실행 ID 또는 저장 결과 SHA-256이 일치하지 않습니다.")

    refs = {}
    for row in reference["rows"]:
        post = _post_id(row["post_id"])
        prediction = predictions.get(post)
        index = row["input_index"]
        kind = row["reference_kind"]
        if (prediction is None or post in refs or type(index) is not int
                or index != prediction["input_index"] or kind not in REFERENCE_KINDS):
            raise ValueError(f"참조의 게시글 좌표 또는 판정 권위가 잘못되었습니다. 게시글 {post}")
        raw_title = row.get("preferred_title")
        title = _title(raw_title)
        if kind == "HUMAN_GOLD":
            status = row.get("reference_status")
            if not ((status == "WORK" and title) or (status == "NIL" and raw_title is None)):
                raise ValueError(f"사람 확정 참조에는 WORK와 제목 또는 NIL이 필요합니다. 게시글 {post}")
        refs[post] = {"kind": kind, "title": title}
    return refs


def read_accuracy(result_path: Path, manifest_path: Path, reference_path: Path | None = None,
                  grade_audit_path: Path | None = None) -> dict:
    result, result_sha = _read_json(result_path)
    manifest, manifest_sha = _read_json(manifest_path)
    run_id, predictions = _predictions(result, manifest)

    audit_sha = None
    if grade_audit_path is not None:
        audit, audit_sha = _read_json(grade_audit_path)
        _apply_grade_audit(predictions, audit, run_id, result_sha)

    refs, reference_sha = {}, None
    if reference_path is not None:
        reference, reference_sha = _read_json(reference_path)
        refs = _references(reference, run_id, result_sha, predictions)
    stats = {grade: {"rows": 0, "human_gold_rows": 0, "matches": 0} for grade in GRADES}
    checks = []
    for post, prediction in predictions.items():
        grade = prediction["grade"]
        if grade not in stats:
            continue
        stats[grade]["rows"] += 1
        ref = refs.get(post)
        if ref is not None and ref["kind"] == "HUMAN_GOLD":
            matched = prediction["title"] == ref["title"]
            stats[grade]["human_gold_rows"] += 1
            stats[grade]["matches"] += int(matched)
            checks.append({"post_id": post, "grade": grade, "match": matched})

    for bucket in stats.values():
        count = bucket["human_gold_rows"]
        bucket["accuracy"] = bucket["matches"] / count if count else None

    return {
        "schema_version": "identity_grade_accuracy_readback_v1",
        "status": "ESTIMATED_ON_LABELED_ROWS" if checks else "NOT_ESTIMABLE",
        "run_id": run_id,
        "input_rows": len(predictions),
        "outside_requested_grades": len(predictions) - sum(row["rows"] for row in stats.values()),
        "human_gold_rows_in_input": sum(row["kind"] == "HUMAN_GOLD" for row in refs.values()),
        "grade_statistics": stats,
        "checks": checks,
        "grade_basis": "RECORDED_PROJECTION" if audit_sha else "SAVED_IDENTITY_CONFIDENCE",
        "sources": {"result": result_sha, "manifest": manifest_sha,
                    "reference": reference_sha, "grade_audit": audit_sha},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--reference", type=Path, help="실행과 SHA-256을 결속한 사람 확정 참조 JSON")
    parser.add_argument("--grade-audit", type=Path, help="등급 재계산을 기록한 4단계 PROCESS.json")
    args = parser.parse_args()
    try:
        report = read_accuracy(args.result, args.manifest, args.reference, args.grade_audit)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        parser.exit(2, f"작품 식별 등급 집계 오류\n{exc}\n")
    print(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
