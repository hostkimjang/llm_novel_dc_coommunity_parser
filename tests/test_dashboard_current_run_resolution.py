"""현재 실행 결과·로그가 과거 실행으로 바뀌지 않는 대시보드 계약."""

from __future__ import annotations

import hashlib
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

import llm_batch.monitor.run_index as run_index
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
            rows = _result(2, "현재 제목", "Medium")
            rows[0].update(gallery_id="current", url="javascript:alert(1)", image_urls=["cover.png"])
            rows[0]["analysis_result"]["analysis"] = {"community_augmentation": None}
            current.write_text(json.dumps(rows), encoding="utf-8")
            pending.write_text("[]", encoding="utf-8")
            history = _result(2, "과거 제목", "High")
            history[0].update(gallery_id="old", comments=["과거 댓글"])
            historical.write_text(json.dumps(history), encoding="utf-8")
            state = _State(str(current.resolve()), summary={"post_id": 2, "title": "현재 요약",
                                                           "has_augmentation": True, "augmentation_source": "llm_stage2"})

            with (
                patch.object(server_module, "monitor", state),
                patch.object(server_module, "_OUT_DIR", out_dir),
                patch.object(server_module, "_recent_final_result_paths", return_value=[historical]),
            ):
                self.assertEqual(server_module._candidate_result_paths(), [current.resolve(), pending.resolve()])
                transport = httpx.ASGITransport(app=server_module.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    [summary] = (await client.get("/api/results")).json()["items"]
                    response = await client.get("/api/results/2")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["official_title"], "현재 제목")
        self.assertEqual(response.json()["confidence"], "Medium")
        expected = {"url": "https://gall.dcinside.com/mgallery/board/view/?id=current&no=2",
                    "gallery_id": "current", "comment_count": None, "image_count": 1,
                    "has_augmentation": False, "augmentation_source": None}
        for result in (summary, response.json()):
            self.assertEqual({key: result[key] for key in expected}, expected)
        self.assertIsNone(response.json()["comments"])
        self.assertTrue(state.summary["has_augmentation"])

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

    async def history_client(self):
        self.enterContext(patch.object(run_index, "RESULT_LIMIT", 128))
        self.enterContext(patch.multiple(server_module, _run_index=run_index.RunIndex(), monitor=_State()))
        self.addCleanup(server_module._history_index.cache_clear)
        transport = httpx.ASGITransport(app=server_module.app)
        return await self.enterAsyncContext(httpx.AsyncClient(transport=transport, base_url="http://test"))

    async def test_large_checkpoint_restores_metadata_for_live_and_history_without_full_read(self):
        row = json.loads(self.row(1))
        item = row["result"]
        item["run_meta"]["publication_scope_id"] = "scope"
        comments = [f"댓글 {i}" for i in range(37)]
        item.update(gallery_id="novel", comments=comments, image_urls=["first.png"],
                    content_blocks=[{"type": "image", "url": "first.png"}, {"type": "image", "src": "second.png"}])
        aug = {"augmentation_source": "uev_promoted_only", "vector_document": "체크포인트의 증강 전문"}
        item["analysis_result"]["analysis"] = {"community_augmentation": aug}
        self.checkpoint.write_text(json.dumps(row) + "\n", encoding="utf-8")
        self.manifest.write_text(json.dumps(dict(self.binding, completed_count=1,
                                                 checkpoint_jsonl=str(self.checkpoint))), encoding="utf-8")
        self.state.ingest_event("post_complete", {"post_id": 1, "comments": comments[:30]})
        self.assertEqual(self.state.get_result_summary(1)["comment_count"], 30)
        with patch.object(server_module, "_load_result_file", side_effect=AssertionError("full read")):
            transport = httpx.ASGITransport(app=server_module.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                [live_row] = (await client.get("/api/results")).json()["items"]
                live = (await client.get("/api/results/1")).json()
            client = await self.history_client()
            key = (await client.get("/api/runs")).json()[0]["run_key"]
            [history_row] = (await client.get(f"/api/runs/{key}/results")).json()["items"]
            history = (await client.get(f"/api/runs/{key}/posts/1")).json()
        expected = {"url": "https://gall.dcinside.com/mgallery/board/view/?id=novel&no=1",
                    "gallery_id": "novel", "comment_count": 37, "image_count": 2,
                    "has_augmentation": True, "augmentation_source": "uev_promoted_only"}
        for result in (live_row, live, history_row, history):
            self.assertEqual({field: result[field] for field in expected}, expected)
        for summary in (live_row, history_row):
            for heavy in ("content", "comments", "image_urls", "content_blocks", "analysis", "analysis_result"):
                self.assertNotIn(heavy, summary)
        self.assertEqual(live["comments"], comments)
        self.assertEqual(history["comments"], comments)
        self.assertEqual(live["analysis"]["community_augmentation"], aug)
        self.assertEqual(history["analysis_result"]["analysis"]["community_augmentation"], aug)

    async def test_large_history_pages_detail_and_bound_worker_log(self):
        client = await self.history_client()
        self.manifest.write_text(json.dumps(dict(self.binding, completed_count=2,
                                                 checkpoint_jsonl=str(self.checkpoint))), encoding="utf-8")
        first, second = (json.loads(self.row(i)) for i in (1, 2))
        for row in (first, second):
            row["result"]["run_meta"]["publication_scope_id"] = "scope"
        first["result"]["analysis_result"]["analysis"] = {"notes": "uev_topic=원문"}
        second["result"]["analysis_result"]["identity"] = {"is_relevant": False}
        second["result"]["title"] = "한글 검색"
        self.checkpoint.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n"
                                           for row in (second, first)), encoding="utf-8")
        (self.root / f"expert_run_{self.rid}.log").write_bytes(b"Post ID: 1\nmixed\n")
        (self.root / f"expert_run_{self.rid}_W1.log").write_bytes(b"Post ID: 1\nwrong\n")
        key = (await client.get("/api/runs")).json()[0]["run_key"]
        url = f"/api/runs/{key}"
        with patch.object(server_module, "_load_result_file", side_effect=AssertionError("full read")):
            page = (await client.get(url + "?summary=1&limit=1")).json()
            self.assertEqual(page["run_manifest"]["binding_status"], "BOUND")
            self.assertEqual(page["stats"], dict(relevant=1, identified=1, noise=1))
            self.assertEqual((page["total"], page["has_more"], page["items"][0]["post_id"]), (2, True, 1))
            record = server_module._run_index.resolve(key, self.root)
            index = server_module._history_checkpoint(record)
            with patch.object(index.parser, "parse", wraps=index.parser.parse) as parse:
                self.assertEqual((await client.get(url + "/results?limit=1")).json(), page)
                for query in ("offset=1", "relevance=noise", "q=한글", "order=desc&limit=1"):
                    data = (await client.get(url + "/results?" + query)).json()
                    self.assertEqual([it["post_id"] for it in data["items"]], [2])
                filtered = (await client.get(url + "/results?q=TITLE&relevance=relevant")).json()
                self.assertEqual((filtered["total"], filtered["items"][0]["post_id"]), (1, 1))
                self.assertEqual(filtered["stats"], page["stats"])
                self.assertEqual((await client.get(url + "/posts/999")).status_code, 404)
                log = (await client.get(url + "/post_log/1")).json()
                self.assertEqual((log["source"], log["lines"][1], log["partial"]), (self.log.name, "file", False))
                self.assertEqual((await client.get(url + "/log")).json()["run_id"], self.rid)
                parse.assert_not_called()
                detail = (await client.get(url + "/posts/1")).json()
                self.assertEqual(detail["analysis_result"]["analysis"]["notes"], "uev_topic=원문")
                parse.assert_called_once()
                self.assertEqual(json.loads(parse.call_args.args[0]), first)
            self.log.unlink()
            self.assertEqual((await client.get(url + "/post_log/1")).status_code, 404)
            self.checkpoint.write_bytes(self.row(3) + self.row(4))
            self.assertEqual((await client.get(url + "/posts/1")).status_code, 404)
            self.assertEqual((await client.get(url + "/posts/4")).status_code, 200)

    async def test_history_rejects_stale_or_mismatched_checkpoint_even_off_page(self):
        client = await self.history_client()
        self.checkpoint.write_bytes(self.row(1))
        url = "/api/runs/" + (await client.get("/api/runs")).json()[0]["run_key"]
        self.assertEqual((await client.get(url + "/results")).status_code, 200)
        stamp = self.checkpoint.stat()
        self.checkpoint.write_bytes(self.row(2))
        os.utime(self.checkpoint, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))
        with patch.object(server_module._run_index, "records", side_effect=AssertionError("full rescan")):
            self.assertEqual((await client.get(url + "/results")).json()["items"][0]["post_id"], 2)
        self.checkpoint.write_bytes(self.row(1))
        for change in (dict(publication_scope_id="different"), dict(run_id="20261224_180524_999999"),
                       dict(output_file="../results_10000.json"), dict(checkpoint_jsonl="../other.jsonl"),
                       dict(completed_count=3)):
            self.manifest.write_text(json.dumps(dict(self.binding, **change)), encoding="utf-8")
            for route in ("/results", "/posts/1", "/post_log/1", "/log"):
                self.assertIn((await client.get(url + route)).status_code, (404, 422), (change, route))
        self.manifest.write_text(json.dumps(self.binding), encoding="utf-8")
        conflict = json.loads(self.row(2))
        conflict["result"]["run_meta"]["decision_call_ledger"] = {"row": {"attempt_run_id": "other"}}
        for invalid in (json.dumps(conflict).encode() + b"\n",
                        self.row(2, run_id="conflict"), self.row(2, publication_scope_id="conflict"),
                        self.row(2).replace(b'"scope"', b'"wrong"'), self.row(1), self.row(2)[:-1]):
            self.checkpoint.write_bytes(self.row(1) + invalid)
            for route in ("/results?limit=1", "/posts/1", "/post_log/1"):
                self.assertEqual((await client.get(url + route)).status_code, 422)
        self.checkpoint.unlink()
        self.assertEqual((await client.get(url + "/results")).status_code, 422)

    async def test_history_never_uses_checkpoint_for_official_or_small_results(self):
        client = await self.history_client()
        self.output.write_bytes(b"[]" + b" " * 126)
        self.checkpoint.write_bytes(self.row(1))
        folder = self.root / "run_root"
        folder.mkdir()
        output = folder / "results.json"
        output.write_bytes(b"[" + b" " * 128 + b"{}]")
        manifest = dict(output_file=str(output), run_id="a"*32, run_spec_sha256="b"*64, plan_pin="c"*64,
                        wal_sha256="d"*64, results_sha256=hashlib.sha256(output.read_bytes()).hexdigest(),
                        large_run_complete=True, input_post_count=1, completed_count=1, flushed_count=1,
                        failed_count=0, pending_count=0)
        (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        (folder / "results_checkpoint.jsonl").write_bytes(self.row(1))
        runs = (await client.get("/api/runs")).json()
        self.assertEqual([run["filename"] for run in runs], [self.output.name])
        url = "/api/runs/" + runs[0]["run_key"]
        with patch.object(server_module, "_history_index", side_effect=AssertionError("checkpoint")):
            self.assertEqual((await client.get(url + "/results")).json()["total"], 0)
            self.assertEqual((await client.get(url + "/posts/1")).status_code, 404)
            self.assertEqual((await client.get(url)).json(), [])
            with self.assertRaisesRegex(ValueError, "read limit"):
                server_module._run_index.load_result(output, self.root)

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
