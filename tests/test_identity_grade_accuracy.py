import hashlib
import json

import pytest

from tools.read_identity_grade_accuracy import read_accuracy


def _write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return path


def _row(post, index, grade, title=None, held=None):
    return {
        "post_id": post,
        "analysis_result": {"identity": {
            "identity_confidence": grade,
            "novel_identity": {"official_title": title},
            "blocked_official_title": held,
        }},
        "run_meta": {"run_id": "test-run", "decision_call_attempt_receipt": {"row": {
            "attempt_run_id": "test-run",
            "post_id": post,
            "input_index": index,
        }}},
    }


@pytest.fixture
def saved(tmp_path):
    result = _write(tmp_path / "result.json", [
        _row(101, 1, "High", title="정식  작품 A", held="다른 작품"),
        _row(102, 2, "High", title="다른 작품"),
        _row(103, 3, " mid ", held="정식 작품 C"),
        _row(104, 4, "Low", held="정식 작품 D"),
        _row(105, 5, None),
    ])
    manifest = _write(tmp_path / "manifest.json", {
        "run_id": "test-run", "input_post_count": 5, "completed_count": 5,
        "flushed_count": 5, "failed_count": 0, "pending_count": 0,
    })
    sha = hashlib.sha256(result.read_bytes()).hexdigest()
    return result, manifest, sha


def _ref(index, kind="HUMAN_GOLD", status="WORK", title=None):
    return {"post_id": str(100 + index), "input_index": index, "reference_kind": kind,
            "reference_status": status, "preferred_title": title}


def _ref_payload(sha, rows):
    return {"schema_version": "research_snapshot_reference_v1", "run_id": "test-run",
            "result_sha256": sha, "rows": rows}


def test_unlabeled_grades_keep_counts_and_null_accuracy(saved):
    result, manifest, _ = saved
    report = read_accuracy(result, manifest)
    assert report["status"] == "NOT_ESTIMABLE"
    assert report["outside_requested_grades"] == 1
    assert {key: value["rows"] for key, value in report["grade_statistics"].items()} == {
        "High": 2, "Medium": 1, "Low": 1,
    }
    assert all(value["accuracy"] is None for value in report["grade_statistics"].values())


def test_accuracy_uses_bound_human_labels_including_nil_and_held_titles(tmp_path, saved):
    result, manifest, sha = saved
    references = _write(tmp_path / "ref.json", _ref_payload(sha, [
        _ref(1, title="정식 작품 Ａ"),
        _ref(2, status="NIL"),
        _ref(3, title="정식 작품 C"),
        _ref(4, kind="MODEL_REFERENCE", title="정식 작품 D"),
        _ref(5, status="NIL"),
    ]))
    report = read_accuracy(result, manifest, references)
    assert report["status"] == "ESTIMATED_ON_LABELED_ROWS"
    assert report["human_gold_rows_in_input"] == 4
    assert report["grade_statistics"] == {
        "High": {"rows": 2, "human_gold_rows": 2, "matches": 1, "accuracy": 0.5},
        "Medium": {"rows": 1, "human_gold_rows": 1, "matches": 1, "accuracy": 1.0},
        "Low": {"rows": 1, "human_gold_rows": 0, "matches": 0, "accuracy": None},
    }


@pytest.mark.parametrize("edit", ["sha", "run", "index", "duplicate", "invalid_nil", "null"])
def test_reference_rejects_invalid_bindings(tmp_path, saved, edit):
    result, manifest, sha = saved
    references = _ref_payload(sha, [_ref(1, title="정식 작품 A")])
    if edit == "sha":
        references["result_sha256"] = "a" * 64
    elif edit == "run":
        references["run_id"] = "other-run"
    elif edit == "index":
        references["rows"][0]["input_index"] = 2
    elif edit == "duplicate":
        references["rows"].append(references["rows"][0])
    elif edit == "invalid_nil":
        references["rows"] = [_ref(1, status="NIL", title="정식 작품 A")]
    else:
        references = None
    with pytest.raises(ValueError):
        read_accuracy(result, manifest, _write(tmp_path / "ref.json", references))


def test_bound_projection_changes_grade_and_rejects_title_drift(tmp_path, saved):
    result, manifest, sha = saved
    audit = {"mode": "stored_output_label_audit", "prediction_run_id": "test-run",
             "input_post_count": 5, "sources": {"some/result.json": sha},
             "graded_rows": [
                 {"post_id": 101, "saved_grade": "High", "grade": "High", "title": "정식 작품 A"},
                 {"post_id": 102, "saved_grade": "High", "grade": "High", "title": "다른 작품"},
                 {"post_id": 103, "saved_grade": "Medium", "grade": "High", "title": "정식 작품 C"},
                 {"post_id": 104, "saved_grade": "Low", "grade": "Low", "title": "정식 작품 D"},
             ]}
    path = _write(tmp_path / "audit.json", audit)
    report = read_accuracy(result, manifest, grade_audit_path=path)
    assert report["grade_basis"] == "RECORDED_PROJECTION"
    assert report["grade_statistics"]["High"]["rows"] == 3
    assert report["grade_statistics"]["Medium"]["rows"] == 0
    audit["graded_rows"][2]["title"] = "다른 작품"
    with pytest.raises(ValueError, match="103"):
        read_accuracy(result, manifest, grade_audit_path=_write(path, audit))


def test_partial_run_does_not_report_accuracy(saved):
    result, manifest, _ = saved
    value = json.loads(manifest.read_text(encoding="utf-8"))
    value["completed_count"] = 4
    with pytest.raises(ValueError):
        read_accuracy(result, _write(manifest, value))
