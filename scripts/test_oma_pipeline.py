#!/usr/bin/env python3
"""Unit tests for Stage 1 sweeper, Vertex runner, and Stage 2/3 hybrid escalation."""
import io
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import oma_vertex_runner as vr


def load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ev = load_module("oma_eval_pipeline_test", "oma-eval.py")
sweeper = load_module("oma_sweeper_pipeline_test", "oma-sweeper.py")


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class TestVertexRunner(unittest.TestCase):
    def test_generate_tracks_cost_and_respects_budget(self):
        captured = {}

        def fake_open(req, timeout=60):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data.decode("utf-8"))
            payload = {
                "candidates": [{
                    "finishReason": "STOP",
                    "content": {"parts": [
                        {"thought": True, "text": "thinking..."},
                        {"text": json.dumps({"reviews": []})},
                    ]},
                    "groundingMetadata": {"webSearchQueries": ["test query"]},
                    "urlContextMetadata": {"urlMetadata": [{"retrievedUrl": "https://example.com"}]},
                }],
                "usageMetadata": {
                    "promptTokenCount": 1000,
                    "toolUsePromptTokenCount": 2000,
                    "candidatesTokenCount": 500,
                    "thoughtsTokenCount": 500,
                    "totalTokenCount": 4000,
                },
            }
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        runner = vr.VertexGeminiRunner(cap_usd=0.25, token_getter=lambda: "tok", opener=fake_open)
        with tempfile.TemporaryDirectory() as tmp:
            text, meta = runner.generate(
                "hello", tmp, 60, model="gemini-4-hydrogen", effort="medium",
                schema={"type": "object", "properties": {"reviews": {"type": "array"}}},
            )
            self.assertEqual(json.loads(text), {"reviews": []})
            self.assertTrue((Path(tmp) / "review.md").is_file())
            self.assertEqual(meta["input_tokens"], 3000)
            self.assertEqual(meta["output_tokens"], 1000)
            self.assertEqual(meta["web_queries"], 1)
            self.assertEqual(meta["urls_fetched"], 1)
            # 3000 * 1.50/1M + 1000 * 7.50/1M + 0.035 = 0.0045 + 0.0075 + 0.035 = 0.047
            self.assertAlmostEqual(meta["cost_usd"], 0.047, places=5)
            self.assertIn("gemini-4-hydrogen:generateContent", captured["url"])
            self.assertEqual(captured["body"]["tools"], [{"google_search": {}}, {"url_context": {}}])
            self.assertEqual(captured["body"]["generationConfig"]["thinkingConfig"], {"thinkingLevel": "MEDIUM"})
            self.assertEqual(captured["body"]["generationConfig"]["responseMimeType"], "application/json")

            # Tight cap blocks next request before sending.
            runner.cap_usd = runner.spent_usd + 0.05
            with self.assertRaises(vr.VertexBudgetExceeded):
                runner.generate("next", tmp, 60, model="gemini-4-hydrogen")


class TestSweeper(unittest.TestCase):
    def test_classify_issue_partitions(self):
        pkt = {"statement": "theorem foo : True := trivial"}
        self.assertEqual(
            sweeper.classify_issue({"independence": "verified"}, pkt, {"status": "confirmable"}),
            ("ready_for_llm", "confirmable"),
        )
        self.assertEqual(
            sweeper.classify_issue({"independence": "verified"}, pkt, {"status": "awaiting_bot"}),
            ("blocked_upstream", "awaiting_bot"),
        )
        self.assertEqual(
            sweeper.classify_issue({"independence": "history_unavailable"}, pkt, {"status": "authorship_pending"}),
            ("authorship_pending", "history_unavailable"),
        )
        self.assertEqual(
            sweeper.classify_issue({"independence": "verified"}, {}, {"status": "confirmable"}),
            ("retry_later", "missing_lean"),
        )
        self.assertEqual(
            sweeper.classify_issue(None, {}, {}),
            ("blocked_upstream", "excluded"),
        )

    def test_needs_resweep_respects_updated_at_and_backoff(self):
        now = time.time()
        row = {"id": "issue:1", "updated_at": "2026-12-16T00:00:00Z"}
        fresh_blocked = {"updated_at": "2026-12-16T00:00:00Z", "bucket": "blocked_upstream",
                         "mirror_tip": "abc", "swept_at": now - 60}
        self.assertFalse(sweeper.needs_resweep(fresh_blocked, row, "abc", now))
        self.assertTrue(sweeper.needs_resweep(fresh_blocked, {"id": "issue:1", "updated_at": "2026-12-16T01:00:00Z"}, "abc", now))
        auth_pending = {"updated_at": "2026-12-16T00:00:00Z", "bucket": "authorship_pending",
                        "mirror_tip": "abc", "swept_at": now - 60}
        self.assertFalse(sweeper.needs_resweep(auth_pending, row, "abc", now))
        self.assertTrue(sweeper.needs_resweep(auth_pending, row, "def", now))


class TestHybridPipeline(unittest.TestCase):
    def test_apply_sweeper_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            idx = Path(tmp) / "sweeper-index.json"
            idx.write_text(json.dumps({
                "issues": {
                    "issue:1": {"updated_at": "t1", "bucket": "ready_for_llm"},
                    "issue:2": {"updated_at": "t2", "bucket": "blocked_upstream"},
                    "issue:3": {"updated_at": "t3", "bucket": "authorship_pending"},
                    "issue:4": {"updated_at": "old", "bucket": "blocked_upstream"},
                }
            }))
            reports = [
                {"id": "issue:1", "updated_at": "t1"},
                {"id": "issue:2", "updated_at": "t2"},
                {"id": "issue:3", "updated_at": "t3"},
                {"id": "issue:4", "updated_at": "new"},
            ]
            selected, stats = ev.apply_sweeper_filter(reports, idx)
            self.assertEqual([r["id"] for r in selected], ["issue:1"])
            self.assertEqual(stats["skipped_blocked"], 1)
            self.assertEqual(stats["skipped_authorship"], 1)
            self.assertEqual(stats["unindexed"], 1)

    def test_stage3_neon_escalation_and_override(self):
        calls = []

        def fake_run_model(prompt, directory, seconds, model, effort, schema=None):
            calls.append((model, effort))
            if model == "gemini-4-hydrogen":
                return json.dumps({"reviews": [
                    {"id": "issue:1", "disposition": "evidence_supported", "brief": "h1",
                     "next_action": "human_action_needed", "recommended_vote": "confirm", "draft": None},
                    {"id": "issue:2", "disposition": "already_covered", "brief": "h2",
                     "next_action": "none", "recommended_vote": "none", "draft": None},
                ]}), {"cost_usd": 0.08}
            return json.dumps({"reviews": [
                {"id": "issue:1", "disposition": "evidence_supported", "brief": "neon verified",
                 "next_action": "waiting_on_upstream", "recommended_vote": "none", "draft": None},
            ]}), {"cost_usd": 0.12}

        orig = ev.run_model
        ev.run_model = fake_run_model
        try:
            with tempfile.TemporaryDirectory() as tmp:
                candidates = [{"id": "issue:1", "number": 1}, {"id": "issue:2", "number": 2}]
                reviews, metrics, _, fatal, _ = ev.review_batch(
                    candidates, {}, "", Path(tmp), 180,
                    "gemini-4-hydrogen", "medium",
                    backup_model="gemini-4-neon", backup_effort="medium",
                )
                self.assertFalse(fatal)
                self.assertEqual(calls, [("gemini-4-hydrogen", "medium"), ("gemini-4-neon", "medium")])
                # issue:1 was escalated and overridden by Neon; issue:2 stayed with Hydrogen.
                self.assertEqual(reviews["issue:1"]["recommended_vote"], "none")
                self.assertEqual(reviews["issue:1"]["brief"], "neon verified")
                self.assertEqual(reviews["issue:2"]["disposition"], "already_covered")
                self.assertEqual(metrics["stage3_escalated"], ["issue:1"])
                self.assertEqual(metrics["stage3_overridden"], ["issue:1"])
                self.assertAlmostEqual(metrics["stage3_cost_usd"], 0.12, places=4)
        finally:
            ev.run_model = orig


if __name__ == "__main__":
    unittest.main()
