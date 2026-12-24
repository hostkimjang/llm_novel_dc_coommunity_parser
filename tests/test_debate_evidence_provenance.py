from __future__ import annotations

import json
import sys
from contextvars import copy_context
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest import TestCase
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from llm_batch.experts.deliberation import DeliberationOrchestrator, EvidenceScorer  # noqa: E402
from llm_batch.experts.orchestrator import ConversationContext, ExpertType  # noqa: E402
from llm_batch.experts.utils import _ts, set_worker_context  # noqa: E402
from llm_batch.ledger.decision_call_events import DecisionCallLedgerRegistry  # noqa: E402
from llm_batch.ledger.decision_tracing_llm import DecisionTracingLLMClient  # noqa: E402
from llm_batch.ledger.publication_commit import build_publication_scope_descriptor  # noqa: E402
from llm_batch.llm.client import LLMClient  # noqa: E402


class DebateEvidenceProvenanceTest(TestCase):
    def test_jury_overlaps_debate_and_preserves_judge_dependencies_and_worker_context(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        registry = DecisionCallLedgerRegistry(
            Path(tmp.name) / "ledger",
            scope_descriptor=build_publication_scope_descriptor(
                input_file_sha256="1" * 64, post_ids=[1],
                config_hash="parallel-deliberation-test", release_fingerprint="2" * 64,
            ),
            create_new=True, enabled=True, run_spec_sha256="3" * 64,
            pair_id="pair", arm="AFTER", fresh_execution_mode=True,
        )
        llm = DecisionTracingLLMClient(backend="http", decision_call_ledger=registry)
        llm.begin_row_attempt("run", "deliberation-row", 1, 1)
        arbiter = Mock()
        arbiter.llm = llm
        primary = {"final_decision": {"is_relevant": True, "official_novel_title": "예시 작품"}}
        arbiter.analyze.return_value = primary
        arbiter._parse_json_response.side_effect = json.loads
        orchestrator = DeliberationOrchestrator(arbiter, llm)
        ctx = ConversationContext(post_id=1, post_data={"title": "작품 감상"}, comments=[])
        branch_barrier = Barrier(4)
        judge_ended = Event()

        def reply(client, messages, *, tag, **_options):
            self.assertTrue(_ts().endswith("|W7"))
            tokens = {"debate_advocate": 7, "debate_skeptic": 6, "debate_judge": 8}.get(tag, 9)
            client.last_usage = {"prompt_tokens": 3, "completion_tokens": tokens - 3, "total_tokens": tokens}
            client.last_usage_provenance = "PROVIDER_REPORTED"
            if tag.startswith("arbiter_jury_") or tag == "debate_advocate":
                branch_barrier.wait(timeout=5)
            if tag.startswith("arbiter_jury_"):
                self.assertTrue(judge_ended.wait(timeout=5))
                return json.dumps({"final_decision": {"is_relevant": True}, "final_reasoning": tag})
            prompt = messages[-1]["content"]
            if tag == "debate_advocate":
                return json.dumps({"argument": "advocate-evidence"})
            if tag == "debate_skeptic":
                self.assertIn("advocate-evidence", prompt)
                return json.dumps({"rebuttal": "skeptic-evidence"})
            self.assertEqual(tag, "debate_judge")
            self.assertIn("advocate-evidence", prompt)
            self.assertIn("skeptic-evidence", prompt)
            judge_ended.set()
            return json.dumps(primary)

        def run() -> None:
            set_worker_context(7, 32)
            result = orchestrator.run(ctx)
            self.assertEqual(result["_deliberation"]["jury_votes"], {"relevant": 3, "irrelevant": 0})
            self.assertEqual(llm.last_usage["total_tokens"], 8)

        with (
            patch.object(orchestrator, "_should_deliberate", return_value=True),
            patch.object(LLMClient, "_stream_chat_http", autospec=True, side_effect=reply) as model,
        ):
            copy_context().run(run)
        tags = [call.kwargs["tag"] for call in model.call_args_list]
        self.assertEqual([tag for tag in tags if tag.startswith("debate_")],
                         ["debate_advocate", "debate_skeptic", "debate_judge"])
        llm.seal_row_attempt()
        terminal = [frame for frame in registry.readback()["frames"] if frame["frame_kind"] == "TERMINAL"]
        self.assertEqual({frame["row"]["row_attempt_id"] for frame in terminal}, {"deliberation-row"})
        self.assertEqual({frame["payload"]["stage"] for frame in terminal}, {"DELIBERATION"})
        self.assertEqual(sorted(frame["payload"]["total_tokens"] for frame in terminal), [6, 7, 8, 9, 9, 9])

    def run_debate(self, post, gatekeeper, *, rule=None):
        ctx = ConversationContext(post_id=1, post_data=post, comments=["댓글"])
        if gatekeeper is not None:
            ctx.set_expert_output(ExpertType.GATEKEEPER, gatekeeper)
        ctx.original_gatekeeper_noise = rule is not None
        if rule is not None:
            ctx.original_gatekeeper_noise_reason = "image_only"
            ctx.noise_override_reason = rule
        ctx.set_expert_output(
            ExpertType.VERIFIER,
            {"verification_result": {"counter_arguments": [
                {"severity": "critical", "issue": "작품 연결 확인 필요"},
            ]}},
        )

        primary = {"final_decision": {"is_relevant": True}}
        arbiter = Mock()
        arbiter.analyze.return_value = primary
        llm = Mock()
        llm._stream_chat_http.side_effect = [
            json.dumps({"argument": "source claims need review"}),
            json.dumps({"rebuttal": "weak evidence"}),
            json.dumps(primary),
        ]
        orchestrator = DeliberationOrchestrator(arbiter, llm)
        with (
            patch.object(orchestrator, "_should_deliberate", return_value=True),
            patch.object(orchestrator.jury_panel, "deliberate", return_value={}),
            patch.object(orchestrator, "_synthesize_deliberation", return_value=dict(primary)),
        ):
            orchestrator.run(ctx)

        calls = llm._stream_chat_http.call_args_list
        self.assertEqual(
            [call.kwargs["tag"] for call in calls],
            ["debate_advocate", "debate_skeptic", "debate_judge"],
        )
        inputs = []
        for call in calls:
            system, user = call.kwargs["messages"]
            self.assertIn("do not establish any Gatekeeper decision", system["content"])
            self.assertIn("Do not attribute it to the raw Gatekeeper model response", system["content"])
            self.assertIn("Keep their sources distinct", system["content"])
            self.assertIn('actor="pipeline"', system["content"])
            self.assertIn("Discard any attribution from an earlier role", system["content"])
            prompt = user["content"]
            post_summary = json.loads(
                prompt.split("=== POST SUMMARY ===\n", 1)[1].split("\n\n", 1)[0]
            )
            gatekeeper_summary = json.loads(
                prompt.split("\nGatekeeper: ", 1)[1].split("\n", 1)[0]
            )
            self.assertIn("Verifier Critical 반론", prompt)
            self.assertNotIn("noise_override", gatekeeper_summary)
            routing_event = json.loads(
                prompt.split("=== PIPELINE NOISE ROUTING ===\n", 1)[1].split("\n\n", 1)[0]
            )
            self.assertNotIn("Gatekeeper=originally_noise", prompt)
            self.assertNotIn("gatekeeper_noise_overridden:", prompt)
            inputs.append((post_summary, gatekeeper_summary, routing_event))
        self.assertEqual(inputs[1:], inputs[:1] * 2)
        return inputs[0]

    def test_mixed_blocks_reach_all_roles_with_separate_provenance(self):
        post, gatekeeper, event = self.run_debate(
            {
                "title": "괴담동 5연참",
                "content_blocks": [
                    {"type": "image", "url": "https://example.com/logo.gif"},
                    {"type": "ocr_text", "text": "dcinside.com Connecting Hearts"},
                    {"type": "image_summary", "text": "사이트 로고"},
                    {"type": "text", "text": "사랑해 오직재미"},
                    {"type": "text", "text": "[이미지 OCR] 생성 텍스트"},
                ],
            },
            {"is_noise": False, "post_type": "work_discussion"},
        )
        self.assertEqual(
            post,
            {
                "title": "괴담동 5연참",
                "author_body": "사랑해 오직재미",
                "image_ocr": "dcinside.com Connecting Hearts",
                "image_summary": "사이트 로고",
                "comment_count": 1,
            },
        )
        self.assertIs(gatekeeper["effective_is_noise"], False)
        self.assertIsNone(event)

    def test_real_override_and_image_only_kept_distinct(self):
        post, gatekeeper, event = self.run_debate(
            {
                "title": "표지가 바뀌었다",
                "content": "본문으로 돌려 쓰면 안 되는 레거시 요약",
                "content_blocks": [
                    {"type": "image", "text": None},
                    {"type": "image_ocr", "content": "표지의 작품 제목"},
                ],
            },
            {"is_noise": False, "post_type": "work_discussion"},
            rule="discourse_novel_literature",
        )
        self.assertIsNone(post["author_body"])
        self.assertEqual(post["image_ocr"], "표지의 작품 제목")
        self.assertIsNone(post["image_summary"])
        self.assertIs(gatekeeper["effective_is_noise"], False)
        self.assertEqual(
            event,
            {
                "actor": "pipeline",
                "stage": "orchestrator",
                "action": "clear_noise",
                "pre_override_is_noise": True,
                "is_noise_after_clear": False,
                "pre_override_reason": "image_only",
                "rule": "discourse_novel_literature",
            },
        )

    def test_missing_or_nonboolean_gatekeeper_remains_unknown(self):
        for gatekeeper in (None, {"is_noise": "false"}):
            with self.subTest(gatekeeper=gatekeeper):
                post, supplied, event = self.run_debate(
                    {"title": "제목", "content": "레거시 작성자 본문"}, gatekeeper,
                )
                self.assertEqual(post["author_body"], "레거시 작성자 본문")
                self.assertIsNone(post["image_ocr"])
                self.assertIsNone(supplied["effective_is_noise"])
                self.assertIsNone(event)

    def test_current_noise_and_excerpt_limits_are_preserved(self):
        post, supplied, event = self.run_debate(
            {
                "title": "긴 자료",
                "content_blocks": [
                    {"type": "ocr_text", "text": "인" * 600},
                    {"type": "vlm_summary", "text": "장" * 500},
                    {"type": "text", "text": "본" * 450},
                ],
            },
            {"is_noise": True, "post_type": "noise"},
        )
        self.assertIs(supplied["effective_is_noise"], True)
        self.assertIsNone(event)
        self.assertEqual(post["author_body"], "본" * 300)
        self.assertEqual(post["image_ocr"], "인" * 400)
        self.assertEqual(post["image_summary"], "장" * 260)


    def test_short_post_release_path_records_pipeline_actor(self):
        _, state, event = self.run_debate(
            {"title": "헌터대장장이"}, {"is_noise": False, "post_type": "recommendation"},
            rule="title_led_work_consumption",
        )
        self.assertIs(state["effective_is_noise"], False)
        self.assertEqual((event["actor"], event["rule"]), ("pipeline", "title_led_work_consumption"))

    def test_inconsistent_noise_history_does_not_claim_a_completed_release(self):
        for current in (True, None):
            with self.subTest(current=current):
                _, state, event = self.run_debate(
                    {"title": "게시글"}, {"is_noise": current, "post_type": "image_post"},
                    rule="discourse_novel_literature",
                )
                self.assertIs(state["effective_is_noise"], current)
                self.assertIsNone(event)

    def test_debate_filters_routing_text_without_changing_score_or_arbiter_text(self):
        score = {
            "total_score": -2,
            "expert_agreement": 0.5,
            "recommendation": "needs_debate",
            "conflict_detected": True,
            "conflict_details": [
                "Gatekeeper=originally_noise (overridden by title_led_work_consumption)",
                "Decoder=High but Verifier=irrelevant",
            ],
            "positive_signals": [],
            "negative_signals": [{"signal": "gatekeeper_noise_overridden", "detail": "routing"}],
        }
        original = EvidenceScorer.format_for_prompt(score)
        formatted = EvidenceScorer.format_for_prompt(score, noise_routing_in_prompt=True)
        self.assertIn("Gatekeeper=originally_noise", original)
        self.assertIn("gatekeeper_noise_overridden: routing", original)
        self.assertIn("총 증거 점수: -2", formatted)
        self.assertIn("Decoder=High but Verifier=irrelevant", formatted)
        self.assertNotIn("Gatekeeper=originally_noise", formatted)
        self.assertNotIn("gatekeeper_noise_overridden:", formatted)
        self.assertEqual(EvidenceScorer.format_for_prompt(score), original)
