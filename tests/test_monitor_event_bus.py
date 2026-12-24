from __future__ import annotations

import asyncio
import json
import sys
import time
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from llm_batch.monitor.event_bus import MonitorState  # noqa: E402
from llm_batch.monitor.server import api_llm_resume  # noqa: E402


class MonitorSuspendStateTest(unittest.TestCase):
    def test_llm_suspend_and_resume_are_reflected_in_status(self):
        monitor = MonitorState()
        monitor.emit(
            "batch_start",
            {
                "total": 10,
                "input_file": "input.jsonl",
                "output_file": "output.json",
                "parallel_count": 4,
            },
        )

        monitor.emit(
            "llm_suspend",
            {
                "failure_count": 3,
                "threshold": 3,
                "last_error": "OSError: vllm hung",
                "started_at": "2026-04-16T12:00:00",
                "message": "llm서버측의 응답이 이상합니다 확인해주세요",
            },
        )
        suspended = monitor.get_status()
        self.assertTrue(suspended["llm_suspended"])
        self.assertEqual(suspended["llm_suspend_failure_count"], 3)
        self.assertEqual(suspended["llm_suspend_threshold"], 3)
        self.assertEqual(suspended["llm_suspend_error"], "OSError: vllm hung")
        self.assertEqual(
            suspended["llm_suspend_message"],
            "llm서버측의 응답이 이상합니다 확인해주세요",
        )

        monitor.emit(
            "llm_resume",
            {
                "failure_count": 3,
                "threshold": 3,
                "last_error": "OSError: vllm hung",
                "started_at": "2026-04-16T12:00:00",
                "resumed_at": "2026-04-16T12:01:00",
                "message": "사용자 확인 후 처리 재개",
            },
        )
        resumed = monitor.get_status()
        self.assertFalse(resumed["llm_suspended"])
        self.assertEqual(resumed["llm_suspend_resumed_at"], "2026-04-16T12:01:00")


class MonitorResumeApiTest(unittest.TestCase):
    def test_api_llm_resume_forwards_source(self):
        with patch("llm_batch.llm.client.request_llm_server_resume", return_value=True) as fake_resume:
            response = asyncio.run(api_llm_resume(source="web_keyboard"))

        payload = json.loads(response.body.decode("utf-8"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["source"], "web_keyboard")
        fake_resume.assert_called_once_with(source="web_keyboard")

    def test_api_llm_resume_returns_conflict_when_not_paused(self):
        with patch("llm_batch.llm.client.request_llm_server_resume", return_value=False):
            response = asyncio.run(api_llm_resume(source="web_dashboard"))

        payload = json.loads(response.body.decode("utf-8"))
        self.assertEqual(response.status_code, 409)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["source"], "web_dashboard")


class NativeRecoveryProgressTest(unittest.TestCase):
    def event(self, sequence=0, status="RUNNING", **updates):
        return {"schema_version": "native_recovery_progress_v1", "run_id": "native-base",
            "publication_scope_id": "a" * 64, "policy_sha256": "b" * 64, "sequence": sequence,
            "status": status, "total": 3, "processed": 1, "completed": 0, "not_executed": 1,
            "incomplete": 0, "aggregate_ref": None, **updates}

    def test_native_snapshot_reconnect_duplicate_order_and_base_counters(self):
        m = MonitorState()
        m.emit("batch_start", {"total": 3, "run_id": "native-base", "publication_scope_id": "a" * 64})
        m.emit("post_complete", {"post_id": 1, "token_usage": {"total_tokens": 17}})
        before = m.get_status()
        first = self.event()
        m.emit("native_recovery_progress", first)
        first["processed"] = 3  # caller 변경이 snapshot을 오염시키지 않음
        self.assertEqual(m.get_status()["native_recovery"]["processed"], 1)
        m.emit("native_recovery_progress", self.event(sequence=0, processed=2))
        m.emit("native_recovery_progress", self.event(sequence=1, run_id="foreign"))
        complete = self.event(sequence=2, status="COMPLETED", processed=3, completed=1,
            not_executed=1, incomplete=1, aggregate_ref={"path": "result_recovery_native_view.json", "sha256": "c" * 64, "bytes": 100})
        m.emit("native_recovery_complete", complete)
        m.emit("native_recovery_progress", self.event(sequence=3, processed=3))
        self.assertEqual(m.get_status()["native_recovery"], complete)
        after = m.get_status()
        for key in ("done_count", "relevant_count", "noise_count", "token_usage"):
            self.assertEqual(before[key], after[key])
        restored = MonitorState(); restored.load_status_snapshot(after)
        self.assertEqual(restored.get_status()["native_recovery"], complete)
        restored.load_status_snapshot({**after, "native_recovery": self.event(sequence=1)})
        self.assertEqual(restored.get_status()["native_recovery"], complete)
        returned = restored.get_status(); returned["native_recovery"]["completed"] = 99
        self.assertEqual(restored.get_status()["native_recovery"]["completed"], 1)
        restored.output_file = "old.json"
        new = self.event(run_id="next-run")
        restored.load_status_snapshot({"output_file": "new.json", "native_recovery": new})
        self.assertEqual(restored.get_status()["native_recovery"], new)

    def test_native_invalid_event_is_not_forwarded_and_batch_start_resets(self):
        m = MonitorState()
        with patch.object(m, "_broadcast") as send:
            m.emit("native_recovery_complete", self.event(status="COMPLETED", processed=3))
            m.ingest_event("native_recovery_progress", self.event(sequence=True))
            m.emit("native_recovery_progress", self.event(policy_sha256="not-sha"))
            m.emit("native_recovery_progress", self.event(status={"invalid": True}))
            send.assert_not_called()
        m.emit("native_recovery_progress", self.event())
        m.emit("batch_start", {"total": 1, "run_id": "another"})
        self.assertIsNone(m.get_status()["native_recovery"])
        m.emit("native_recovery_progress", self.event(sequence=1))
        self.assertIsNone(m.get_status()["native_recovery"])


class MonitorLlmThroughputTest(unittest.TestCase):
    def _monitor(self) -> MonitorState:
        monitor = MonitorState()
        monitor.emit("batch_start", {"total": 4, "input_file": "in.jsonl", "output_file": "out.json",
                                     "parallel_count": 2})
        return monitor

    def test_llm_stream_without_worker_id_uses_logging_thread_worker(self):
        monitor = self._monitor()
        seen = {}

        def worker() -> None:
            monitor.add_log("[12:00:00.000|W1] Agentic Pipeline start", worker_id=1)
            monitor.emit("llm_stream", {"phase": "start", "tag": "decoder"})
            seen["sessions"] = monitor.get_status()["llm_throughput"]["sessions"]

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()
        self.assertEqual(seen["sessions"]["1"]["phase"], "streaming")
        self.assertEqual(seen["sessions"]["1"]["tag"], "decoder")

    def test_progress_then_end_counts_provider_usage_once(self):
        monitor = self._monitor()
        now = time.time()
        base = {"tag": "gatekeeper", "worker_id": 0}
        monitor.emit("llm_stream", {**base, "phase": "start", "at": now - 20})
        monitor.emit("llm_stream", {**base, "phase": "progress", "tokens": 200, "elapsed_s": 6.0,
                                    "ttft_s": 2.0, "at": now - 14})
        monitor.emit("llm_stream", {**base, "phase": "end", "tokens": 300, "elapsed_s": 12.0, "ttft_s": 2.0,
                                    "prompt_tokens": 1000, "completion_tokens": 400, "at": now - 8})
        throughput = monitor.get_status()["llm_throughput"]
        self.assertEqual(throughput["source"], "llm_stream")
        self.assertEqual((throughput["calls"], throughput["prompt_tokens"], throughput["completion_tokens"]),
                         (1, 1000, 400))
        # 진행 이벤트 200 + 끝 보정 200 = 출력 400. 첫 표본(14초 전)부터 나눈다.
        self.assertAlmostEqual(throughput["output_tps"], 400 / 14, delta=0.5)
        self.assertAlmostEqual(throughput["processed_tps"], 1400 / 14, delta=1.0)
        session = throughput["sessions"]["0"]
        self.assertEqual(session["phase"], "idle")
        self.assertEqual(session["last_call"]["tps"], 40.0)
        self.assertNotIn("_counted", session)

    def test_interleaved_deliberation_streams_report_separate_usage_on_one_worker(self):
        monitor = self._monitor()
        now = time.time()

        def emit(tag, phase, **data):
            monitor.emit("llm_stream", {"worker_id": 1, "tag": tag, "phase": phase, **data})

        with patch.object(monitor, "_broadcast") as broadcast:
            emit("arbiter_jury_0", "start", at=now - 20)
            emit("arbiter_jury_0", "progress", tokens=120, at=now - 18)
            emit("debate_advocate", "start", at=now - 17)
            emit("debate_advocate", "progress", tokens=40, at=now - 15)
            self.assertEqual(monitor.get_status()["llm_throughput"]["streaming"], 2)

            emit("arbiter_jury_0", "end", prompt_tokens=500, completion_tokens=130, at=now - 10)
            partial = monitor.get_status()["llm_throughput"]
            self.assertEqual(partial["streaming"], 1)
            self.assertEqual(partial["sessions"]["1"]["tag"], "debate_advocate")
            self.assertEqual(broadcast.call_args.args[0]["data"]["worker_session"]["phase"], "streaming")
            emit("debate_advocate", "end", prompt_tokens=300, completion_tokens=70, at=now)

        throughput = monitor.get_status()["llm_throughput"]
        self.assertEqual((throughput["calls"], throughput["prompt_tokens"], throughput["completion_tokens"]),
                         (2, 800, 200))
        self.assertEqual(throughput["streaming"], 0)
        self.assertAlmostEqual(throughput["output_tps"], 200 / 18, delta=0.5)

    def test_post_complete_tokens_give_approximate_rate_without_llm_stream(self):
        monitor = self._monitor()
        empty = monitor.get_status()["llm_throughput"]
        self.assertEqual(empty["source"], "none")
        self.assertIsNone(empty["output_tps"])
        monitor.emit("post_complete", {"post_id": 7, "title": "t", "is_relevant": True, "worker_id": 0,
                                       "token_usage": {"prompt_tokens": 3000, "completion_tokens": 600,
                                                       "total_tokens": 3600}})
        throughput = monitor.get_status()["llm_throughput"]
        self.assertEqual(throughput["source"], "post_complete")
        self.assertGreater(throughput["output_tps"], 0)
        self.assertGreater(throughput["processed_tps"], throughput["output_tps"])

    def test_batch_start_clears_llm_sessions(self):
        monitor = self._monitor()
        monitor.emit("llm_stream", {"phase": "queued", "tag": "verifier", "worker_id": 1})
        self.assertIn("1", monitor.get_status()["llm_throughput"]["sessions"])
        monitor.emit("batch_start", {"total": 1, "input_file": "in.jsonl", "output_file": "out2.json",
                                     "parallel_count": 2})
        self.assertEqual(monitor.get_status()["llm_throughput"]["sessions"], {})

    def test_unknown_llm_stream_phase_is_not_broadcast(self):
        monitor = self._monitor()
        sent = []
        with patch.object(monitor, "_broadcast", side_effect=sent.append):
            monitor.emit("llm_stream", {"phase": "bogus", "worker_id": 0})
        self.assertEqual(sent, [])
        self.assertEqual(monitor.get_status()["llm_throughput"]["sessions"], {})

    def test_progress_lines_are_throttled_per_worker(self):
        monitor = self._monitor()
        sent = []
        with patch.object(monitor, "_broadcast", side_effect=sent.append):
            for worker_id in (0, 1, 2):
                monitor.add_log(f"[12:00:00.000|W{worker_id}] [OK] Gatekeeper 완료", worker_id=worker_id)
            # 진행 줄은 워커가 다르면 같은 순간에 와도 모두 보낸다.
            self.assertEqual(len(sent), 3)
            monitor.add_log("[12:00:00.010|W0] 검색 시작", worker_id=0)
            self.assertEqual(len(sent), 3)
            # LLM 응답 JSON 조각은 워커와 상관없이 전체 간격을 따른다.
            monitor.add_log('    "query": "a",', worker_id=1)
            monitor.add_log('    "query": "b",', worker_id=2)
            self.assertEqual(len(sent), 4)

class DashboardScaleTest(unittest.TestCase):
    def test_hybrid_snapshot_keeps_phase_and_resumes_worker_logs(self):
        source = MonitorState()
        source.emit("batch_start", {"output_file": "one.json", "run_id": "one", "parallel_count": 2})
        source.emit("post_start", {"post_id": 42, "worker_id": 0})
        for expert, expected in (
            ("Gatekeeper", "gatekeeper"), ("DECODER", "decoder"), ("Verifier", "verifier"),
            ("Critic", "critic"), ("SubjectFocusVerifier", "verifier"), ("UnifiedEvidenceVerifier", "verifier"),
        ):
            data = {"expert": expert, "post_id": 42}
            source.ingest_event("expert_start", data)
            state = MonitorState()
            state.load_status_snapshot(source.get_status())
            entry = state.active_posts[42]
            self.assertEqual((entry["expert"], entry["expert_status"]), (expected, "running"))
            self.assertEqual(entry["flow_log"][-1]["expert"], expected)
            state.ingest_event("expert_done", data)
            self.assertEqual(entry["expert_status"], "done")
            state.ingest_event("expert_start", {"post_id": 42, "expert": "unknown"})
            self.assertEqual(entry["expert_status"], "done")
        state.ingest_log("after restore", 0)
        state.load_status_snapshot(state.get_status())
        self.assertEqual(state.get_post_logs(42), ["after restore"])
        state.load_status_snapshot({"output_file": "two.json", "run_id": "two"})
        state.ingest_log("other run", 0)
        self.assertEqual(state.get_post_logs(42), [])

    def test_active_log_survives_eviction_and_result_lines_survive_throttle(self):
        state = MonitorState()
        state.emit("post_start", {"post_id": 1, "worker_id": 0})
        state.ingest_log("long running", 0)
        for pid in range(2, 203):
            state.emit("post_start", {"post_id": pid, "worker_id": 1})
            state.ingest_log(str(pid), 1)
            state.emit("post_complete", {"post_id": pid})
        self.assertEqual(len(state._post_log_lines), 200)
        self.assertEqual(state.get_post_logs(1), ["long running"])
        self.assertEqual(state.get_post_logs(2), [])
        for i in range(510):
            state.ingest_log(str(i), 1)
        for wid in (-1, 1):
            self.assertEqual(state.get_logs(501, wid), list(map(str, range(10, 510))))
        lines = ["[W0] Result (post_id=1):", "   is_relevant: True", "   title: 제목",
                 "   confidence: High", "   reason: 근거"]
        with patch("llm_batch.monitor.event_bus.time.time", return_value=123.0), patch.object(
                state, "_forwarder") as forwarder:
            for line in ["first", "throttled", *lines]:
                state.add_log(line, 0)
            self.assertEqual([call.args[0]["line"] for call in forwarder.enqueue.call_args_list],
                             ["first", *lines])

    def test_unfiltered_pages_and_id_lookup_do_not_copy_or_scan_all_summaries(self):
        class SliceOnly(list):
            def __iter__(self):
                raise AssertionError("full scan")

            def __reversed__(self):
                raise AssertionError("full reverse")

        state = MonitorState()
        state.load_status_snapshot({"post_summaries": [{"post_id": i} for i in range(10000)],
                                    "done_count": 10000})
        state.post_summaries = SliceOnly(state.post_summaries)
        self.assertEqual(state.get_result_by_post_id(7), {"post_id": 7})
        self.assertEqual(state.get_results(offset=9998, limit=5)["items"], [{"post_id": 1}, {"post_id": 0}])
        self.assertEqual(state.get_results(offset=10001)["items"], [])
        self.assertEqual(state.get_results(offset=7, limit=1, order="asc")["items"], [{"post_id": 7}])
        state.emit("batch_start", {"run_id": "new"})
        self.assertIsNone(state.get_result_summary(7))


if __name__ == "__main__":
    unittest.main()
