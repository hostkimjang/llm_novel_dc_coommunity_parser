"""현재 실행 결과·로그가 과거 실행으로 바뀌지 않는 대시보드 계약."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

import llm_batch.monitor.server as server_module
from llm_batch.monitor.event_bus import MonitorState


class _State:
    def __init__(self, output_file: str = "", *, summary=None):
        self.output_file = output_file
        self.summary = summary

    def get_status(self):
        return {"output_file": self.output_file, "batch_running": True}

    def get_result_summary(self, post_id):
        return self.summary if self.summary and self.summary.get("post_id") == post_id else None

    def get_results(self, **kwargs):
        items = [dict(self.summary)] if self.summary else []
        return {"items": items, "total": len(items), "offset": 0, "limit": 200, "has_more": False}

    def get_post_logs(self, post_id):
        return []


def _result(post_id: int, title: str, confidence: str):
    return [{
        "post_id": post_id,
        "title": title,
        "analysis_result": {
            "identity": {
                "is_relevant": True,
                "novel_identity": {"official_title": title, "confidence": confidence},
            }
        },
    }]


class CurrentResultPathContract(unittest.IsolatedAsyncioTestCase):
    async def test_nested_result_json_is_authoritative_and_history_is_not_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            current = out_dir / "axis" / "actual" / "after_fresh" / "result.json"
            pending = current.with_name("result_pending_snapshot.json")
            historical = out_dir / "expert_result_20260922_210603_632991.json"
            current.parent.mkdir(parents=True)
            current.write_text(json.dumps(_result(2, "현재 제목", "Medium")), encoding="utf-8")
            pending.write_text("[]", encoding="utf-8")
            historical.write_text(json.dumps(_result(2, "과거 제목", "High")), encoding="utf-8")
            state = _State(str(current.resolve()), summary={"post_id": 2, "title": "현재 요약"})

            with (
                patch.object(server_module, "monitor", state),
                patch.object(server_module, "_OUT_DIR", out_dir),
                patch.object(server_module, "_recent_final_result_paths", return_value=[historical]),
            ):
                self.assertEqual(server_module._candidate_result_paths(), [current.resolve(), pending.resolve()])
                transport = httpx.ASGITransport(app=server_module.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    response = await client.get("/api/results/2")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["official_title"], "현재 제목")
        self.assertEqual(response.json()["confidence"], "Medium")

    async def test_missing_current_files_return_summary_instead_of_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            current = out_dir / "axis" / "actual" / "after_fresh" / "result.json"
            historical = out_dir / "expert_result_20260922_210603_632991.json"
            historical.parent.mkdir(parents=True)
            historical.write_text(json.dumps(_result(2, "과거 제목", "High")), encoding="utf-8")
            summary = {"post_id": 2, "title": "현재 요약", "confidence": "Medium"}
            state = _State(str(current.resolve()), summary=summary)

            with (
                patch.object(server_module, "monitor", state),
                patch.object(server_module, "_OUT_DIR", out_dir),
                patch.object(server_module, "_recent_final_result_paths", return_value=[historical]),
            ):
                transport = httpx.ASGITransport(app=server_module.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    response = await client.get("/api/results/2")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), summary)

    async def test_custom_json_output_under_out_is_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            current = out_dir / "custom" / "publication.json"
            current.parent.mkdir(parents=True)
            current.write_text(json.dumps(_result(3, "사용자 출력", "High")), encoding="utf-8")
            state = _State(str(current.resolve()), summary={"post_id": 3})
            with patch.object(server_module, "monitor", state), patch.object(server_module, "_OUT_DIR", out_dir):
                transport = httpx.ASGITransport(app=server_module.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    response = await client.get("/api/results/3")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["official_title"], "사용자 출력")

    async def test_live_list_enrichment_uses_current_file_not_same_post_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            current = out_dir / "axis" / "actual" / "after_fresh" / "result.json"
            historical = out_dir / "expert_result_20260922_210603_632991.json"
            current.parent.mkdir(parents=True)
            current.write_text(json.dumps(_result(2, "현재 제목", "Medium")), encoding="utf-8")
            historical.write_text(json.dumps(_result(2, "과거 제목", "High")), encoding="utf-8")
            summary = {"post_id": 2, "title": "현재 요약"}
            with (
                patch.object(server_module, "monitor", _State(str(current.resolve()), summary=summary)),
                patch.object(server_module, "_OUT_DIR", out_dir),
                patch.object(server_module, "_recent_final_result_paths", return_value=[historical]),
            ):
                transport = httpx.ASGITransport(app=server_module.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    response = await client.get("/api/results")
        payload = response.json()
        self.assertEqual(payload["items"][0]["official_title"], "현재 제목")
        self.assertEqual(payload["items"][0]["confidence"], "Medium")

    def test_unsafe_or_non_json_current_binding_never_falls_back_to_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_dir = root / "repo" / "out"
            history = out_dir / "expert_result_20260922_210603_632991.json"
            history.parent.mkdir(parents=True)
            history.write_text("[]", encoding="utf-8")
            for declared in (root / "outside.json", out_dir / "actual" / "result.jsonl"):
                with self.subTest(declared=declared):
                    with (
                        patch.object(server_module, "monitor", _State(str(declared.resolve()))),
                        patch.object(server_module, "_OUT_DIR", out_dir),
                        patch.object(server_module, "_recent_final_result_paths", return_value=[history]),
                    ):
                        self.assertEqual(server_module._candidate_result_paths(), [])

    def test_no_current_output_keeps_legacy_history_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            history = out_dir / "expert_result_20260922_210603_632991.json"
            with (
                patch.object(server_module, "monitor", _State()),
                patch.object(server_module, "_OUT_DIR", out_dir),
                patch.object(server_module, "_recent_final_result_paths", return_value=[history]),
            ):
                self.assertEqual(server_module._candidate_result_paths(), [history])


class CurrentLogBindingContract(unittest.IsolatedAsyncioTestCase):
    async def test_history_run_uses_full_run_id_log_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_dir = root / "out"
            log_dir = root / "logs"
            out_dir.mkdir()
            log_dir.mkdir()
            result = out_dir / "expert_result_20260922_234704_270181.json"
            current_named = out_dir / "result.json"
            log = log_dir / "expert_run_20260922_234704_270181.log"
            result.write_text("[]", encoding="utf-8")
            current_named.write_text("[]", encoding="utf-8")
            log.write_text("ok", encoding="utf-8")
            with (
                patch.object(server_module, "_OUT_DIR", out_dir),
                patch.object(server_module, "_LOG_DIR", log_dir),
            ):
                response = await server_module.api_runs()
        payload = json.loads(response.body)
        self.assertEqual([item["filename"] for item in payload], [result.name])
        self.assertEqual(payload[0]["log_file"], log.name)

    async def test_post_log_is_limited_to_current_run_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_dir = root / "out"
            log_dir = root / "logs"
            current_dir = out_dir / "axis" / "actual" / "after_fresh"
            current_dir.mkdir(parents=True)
            log_dir.mkdir()
            current = current_dir / "result.json"
            current.write_text("[]", encoding="utf-8")
            (current_dir / "result_manifest.json").write_text(
                json.dumps({
                    "run_id": "20260922_234704_270181",
                    "output_file": str(current.resolve()),
                }),
                encoding="utf-8",
            )
            current_log = log_dir / "expert_run_20260922_234704_270181_W2.log"
            old_log = log_dir / "expert_run_20260922_210603_632991_W2.log"
            current_log.write_text(
                "==========\nPost ID: 2\nCURRENT\n[OK] Post 2 완료\n요약\n==========\n"
                "[W2][2/2] Agentic Pipeline 시작\n==========\nPost ID: 3\nNEXT\n", encoding="utf-8"
            )
            old_log.write_text(
                "==========\n\U0001f4cc Post ID: 2\nOLD\n\u2705 Post 2 완료\n", encoding="utf-8"
            )
            with (
                patch.object(server_module, "monitor", _State(str(current.resolve()))),
                patch.object(server_module, "_OUT_DIR", root / "dashboard" / "out"),
                patch.object(server_module, "_LOG_DIR", root / "dashboard" / "logs"),
            ):
                # 독립 서버와 배치가 서로 다른 결과 디렉터리를 사용할 수 있다.
                self.assertEqual(server_module.api_post_log(2, source="file").status_code, 404)
                server_module.configure_disk_roots(output_root=out_dir, log_root=log_dir)
                response = server_module.api_post_log(2, source="file")
                old_lines = server_module._extract_post_log_from_file(old_log, 2)
        self.assertIn("OLD", old_lines)
        payload = json.loads(response.body)
        self.assertIn("CURRENT", payload["lines"])
        self.assertNotIn("OLD", payload["lines"])
        self.assertNotIn("[W2][2/2] Agentic Pipeline 시작", payload["lines"])
        self.assertNotIn("NEXT", payload["lines"])
        self.assertEqual(payload["source"], current_log.name)

    async def test_mismatched_manifest_cannot_select_a_current_run_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_dir = root / "out"
            log_dir = root / "logs"
            current_dir = out_dir / "axis" / "actual" / "after_fresh"
            current_dir.mkdir(parents=True)
            log_dir.mkdir()
            current = current_dir / "result.json"
            current.write_text("[]", encoding="utf-8")
            (current_dir / "result_manifest.json").write_text(
                json.dumps({
                    "run_id": "20260922_234704_270181",
                    "output_file": str((current_dir / "other.json").resolve()),
                }),
                encoding="utf-8",
            )
            old_log = log_dir / "expert_run_20260922_210603_632991_W2.log"
            old_log.write_text(
                "==========\n\U0001f4cc Post ID: 2\nOLD\n\u2705 Post 2 완료\n", encoding="utf-8"
            )
            with (
                patch.object(server_module, "monitor", _State(str(current.resolve()))),
                patch.object(server_module, "_OUT_DIR", out_dir),
                patch.object(server_module, "_LOG_DIR", log_dir),
            ):
                response = server_module.api_post_log(2, source="file")
        self.assertEqual(response.status_code, 404)
        payload = json.loads(response.body)
        self.assertEqual(payload["lines"], [])


class LargeDashboardRunTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.output = self.root / "results_10000.json"
        self.output.write_bytes(b" " * 128 + b"[]")
        self.checkpoint = self.root / "results_10000_checkpoint.jsonl"
        self.rid = "20261224_180524_454217"
        self.binding = dict(output_file=str(self.output), run_id=self.rid, publication_scope_id="scope")
        self.manifest = self.root / "results_10000_manifest.json"
        self.manifest.write_text(json.dumps(self.binding), encoding="utf-8")
        self.log = self.root / f"expert_run_{self.rid}_W0.log"
        self.log.write_text("Post ID: 1\nfile\n[OK] Post 1 완료\n", encoding="utf-8")
        self.state = MonitorState()
        self.state.emit("batch_start", dict(self.binding, parallel_count=12))
        self.enterContext(patch.multiple(server_module, monitor=self.state, _OUT_DIR=self.root,
                                         _LOG_DIR=self.root, RESULT_LIMIT=128))

    def row(self, pid, **changes):
        item = _result(pid, f"title {pid}", "High")[0]
        item["run_meta"] = {"run_id": self.rid, "worker_id": 0, "worker_log_file": "../ignored.log"}
        commit = dict(post_id=pid, attempt_run_id=self.rid, publication_scope_id="scope", input_index=pid)
        row = dict(post_id=pid, global_idx=pid, status="completed", publication_commit=commit, result=item)
        row.update(changes)
        return json.dumps(row).encode() + b"\n"

    async def test_large_file_requires_live_manifest_and_never_parses_for_logs(self):
        def fetch():
            return server_module.api_post_log(1, "file").status_code
        with patch.object(server_module, "_load_result_file", side_effect=AssertionError("full parse")):
            self.assertEqual(fetch(), 200)
            for change in ({"run_id": ""}, {"run_id": "other"}, {"output_file": ""},
                           {"publication_scope_id": "other"}):
                with patch.multiple(self.state, **change):
                    self.assertEqual(fetch(), 404)
            with patch.object(server_module, "official_result", return_value=True), patch.object(
                    server_module, "_load_result_file", side_effect=ValueError("digest")) as loader:
                self.assertEqual(fetch(), 404)
                loader.assert_called_once()
        self.output.write_text('[{"run_meta":{"run_id":"conflict"}}]', encoding="utf-8")
        self.assertEqual(fetch(), 404)
        self.output.write_bytes(b"[]")
        self.assertEqual(fetch(), 200)

    async def test_auto_prefers_worker_and_marks_memory_and_active_partial(self):
        state = self.state
        state.emit("post_start", {"post_id": 1, "worker_id": 0})
        for i in range(4):
            state.ingest_log(str(i), 0)
        active = json.loads(server_module.api_post_log(1, "auto").body)
        self.assertEqual((active["source"], active["partial"]), ("memory", True))
        state.emit("post_complete", {"post_id": 1})
        with patch.object(Path, "glob", side_effect=AssertionError("worker already known")):
            result = json.loads(server_module.api_post_log(1, "auto").body)
            self.assertEqual((result["source"], result["partial"]), (self.log.name, False))
        self.log.unlink()
        (self.root / f"expert_run_{self.rid}.log").write_bytes(b"Post ID: 1\nmixed\n")
        self.assertEqual(server_module.api_post_log(1, "file").status_code, 404)
        fallback = json.loads(server_module.api_post_log(1, "auto").body)
        self.assertEqual((fallback["source"], fallback["partial"]), ("memory", True))

    async def test_detail_only_reads_complete_bound_checkpoint_rows_and_updates_offsets(self):
        self.checkpoint.write_bytes(self.row(1) + b"bad\n" + self.row(2, status="failed")
                                    + self.row(3, global_idx=4) + self.row(4).replace(b"scope\"", b"other\"")
                                    + self.row(5).replace(self.rid.encode(), b"other", 1)
                                    + self.row(6).replace(b'"post_id": 6', b'"post_id": 66', 1)
                                    + self.row(7)[:-1])
        transport = httpx.ASGITransport(app=server_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            result = await client.get("/api/results/1")
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json()["official_title"], "title 1")
            self.assertEqual(result.json()["worker_id"], 0)
            for pid in range(2, 8):
                self.assertEqual((await client.get(f"/api/results/{pid}")).status_code, 404)
            with self.checkpoint.open("ab") as stream:
                stream.write(b"\n")
            self.assertEqual((await client.get("/api/results/7")).status_code, 200)
            with patch.object(Path, "glob", side_effect=AssertionError("worker indexed")):
                self.assertEqual(server_module.api_post_log(1, "file").status_code, 200)
            self.state.publication_scope_id = "other"
            self.assertEqual((await client.get("/api/results/1")).status_code, 404)

    async def test_ingest_restores_missing_summaries_once_without_recounting(self):
        self.checkpoint.write_bytes(self.row(1) + self.row(1) + self.row(2) + self.row(3, status="failed"))
        snapshot = dict(self.binding, done_count=502, relevant_count=400, noise_count=102,
                        post_summaries=[{"post_id": i} for i in range(3, 503)],
                        token_usage={"total_tokens": 900})
        threads = []
        schedule = server_module._schedule_checkpoint_restore

        def capture(state):
            threads.append(schedule(state))

        with patch.dict(os.environ, {"DASHBOARD_STANDALONE": "1", "DASHBOARD_INGEST_TOKEN": ""}), patch.object(
                server_module, "_schedule_checkpoint_restore", capture):
            transport = httpx.ASGITransport(app=server_module.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                r = await client.post("/api/ingest", json={"items": [{"kind": "status_snapshot", "data": snapshot}]})
                self.assertEqual(r.json()["accepted"], 1)
        threads[0].join(5)
        self.assertFalse(threads[0].is_alive())
        self.state.ingest_event("post_complete", {"post_id": 1, "token_usage": {"total_tokens": 999}})
        self.assertEqual(self.state.get_results()["total"], 502)
        self.assertEqual(self.state.get_result_summary(2)["worker_id"], 0)
        self.assertEqual(self.state.done_count, 502)
        self.assertEqual(self.state.token_usage["total_tokens"], 900)
        self.assertEqual(self.state.relevant_done_count, 400)
        self.state.emit("batch_start", {"output_file": "new.json", "run_id": "different"})
        self.state.restore_completed(server_module._binding_key(snapshot), [{"post_id": 1}])
        self.assertIsNone(self.state.get_result_summary(1))


if __name__ == "__main__":
    unittest.main()
