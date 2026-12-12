"""Regression tests for evidence, retries and publication in the evaluator."""
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError


spec = importlib.util.spec_from_file_location("oma_eval", Path(__file__).with_name("oma-eval.py"))
evaluator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evaluator)
ISSUE = {"id": "issue:1", "number": 1, "problem": "mo-1", "proof_merges": []}
PROOF = {"id": "proof:mo-2", "problem": "mo-2", "pr_url": f"https://github.com/{evaluator.REPO}/pull/2"}
PACKET = {"statement": {"url": "https://example.org/lean", "excerpt": "Lean source"}, "source_links": []}
FINDING = {
    "problem": "mo-2",
    "title": "Missing hypothesis",
    "source_url": "https://example.org/question",
    "lean_url": f"https://raw.githubusercontent.com/{evaluator.REPO}/{'a' * 40}/statements/mo-2.lean",
    "lean_quote": "theorem main : True := trivial",
    "evidence": "The quantified claim omits the source hypothesis described in https://example.org/question.",
}


class EvaluatorTests(unittest.TestCase):
    def test_headerless_rate_limit_requires_cooldown(self):
        headers = Message()
        self.assertEqual(evaluator.rate_limit_delay(HTTPError("", 429, "", headers, None)), 60)
        headers["Retry-After"] = "23"
        self.assertEqual(evaluator.rate_limit_delay(HTTPError("", 403, "", headers, None)), 23)
        self.assertIsNone(evaluator.rate_limit_delay(HTTPError("", 403, "", Message(), None)))

    def test_missing_merge_uses_targeted_statement_history(self):
        with (
            patch.object(evaluator, "get_json", return_value=[{"sha": "a" * 40}]) as lookup,
            patch.object(evaluator, "pinned_excerpt", return_value=PACKET["statement"]) as excerpt,
        ):
            packet = evaluator.evidence_packet(ISSUE)
        lookup.assert_called_once_with(f"{evaluator.API}/commits?path=statements%2Fmo-1.lean&sha=main&per_page=1")
        excerpt.assert_called_once_with("statements/mo-1.lean", "a" * 40, 4200)
        self.assertEqual(packet["statement"], PACKET["statement"])

    def test_missing_lean_is_deferred_and_transient_fetch_is_retried(self):
        missing = dict(ISSUE, id="issue:2", number=2)
        outage = HTTPError("", 500, "", Message(), None)
        review = dict(id=ISSUE["id"], disposition="evidence_supported", brief="Evidence.", draft=None)
        args = SimpleNamespace(seconds=600, queue_only=False, no_publish=True,
                               benchmark=False, model="test", effort="medium")
        clock = [0]

        def sleep(seconds):
            clock[0] += seconds

        def hydrate(row):
            if row["id"] == ISSUE["id"] and clock[0] == 0:
                raise outage
            return row.copy()

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(evaluator, "STATE", Path(directory)),
            patch.object(evaluator.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(evaluator.time, "sleep", side_effect=sleep),
            patch.object(evaluator, "gather", return_value=([ISSUE, missing], [])),
            patch.object(evaluator, "reviewer_evidence", return_value={}),
            patch.object(evaluator, "hydrate", side_effect=hydrate),
            patch.object(evaluator, "evidence_packet",
                         side_effect=lambda row: PACKET if row["id"] == ISSUE["id"] else {}),
            patch.object(evaluator, "run_codex", side_effect=[(json.dumps([review]), {}), ("Kaizen.", {})]) as codex,
        ):
            evaluator.run_review(args)
            result = json.loads((Path(directory) / "metrics.jsonl").read_text())
        self.assertEqual(codex.call_count, 2)
        self.assertNotIn("issue:2", codex.call_args_list[0].args[0])
        self.assertEqual(result["retries"], {"issue:1": "reviewed"})
        self.assertEqual(result["missing_lean_deferred"], 1)
        self.assertEqual(result["substantive"], 1)
        self.assertEqual(result["failures"], [])

    def test_verifier_sees_leads_from_all_batches(self):
        leads = [(dict(PROOF, problem=f"mo-{i}"), dict(FINDING, title=f"Lead {i}")) for i in range(7)]
        outcomes = [{"problem": row["problem"], "reason": "Already covered."} for row, _ in leads]
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(evaluator, "STATE", Path(directory)),
            patch.object(evaluator, "github_token", return_value="test-token"),
            patch.object(evaluator, "run_codex", return_value=(json.dumps(outcomes), {})) as codex,
        ):
            results = evaluator.publish_findings(leads, Path(directory), "test", "medium",
                                                  evaluator.time.monotonic() + 360)
        self.assertIn("Lead 0", codex.call_args.args[0])
        self.assertIn("Lead 6", codex.call_args.args[0])
        self.assertEqual(len(results), 7)

    def test_failed_issue_creation_is_not_retried_blindly(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(evaluator, "hydrate", return_value=PROOF),
            patch.object(evaluator, "get_json", side_effect=[
                {"content": "dGhlb3JlbSBtYWluIDogVHJ1ZSA6PSB0cml2aWFs"},
                {"incomplete_results": False, "total_count": 0},
                {"login": evaluator.REVIEWER},
                {"permissions": {"push": True}},
            ]),
            patch.object(evaluator, "fetch", side_effect=[
                FINDING["lean_quote"], TimeoutError("create result unknown"),
            ]) as fetch,
        ):
            ledger = Path(directory) / "publication.json"
            with self.assertRaises(TimeoutError):
                evaluator.publish_finding(FINDING, {"mo-2": PROOF}, ledger, {})
            posted = json.loads(ledger.read_text())
            self.assertEqual(posted["mo-2"]["status"], "attempted")
            self.assertIsNone(evaluator.publish_finding(FINDING, {"mo-2": PROOF}, ledger, posted))
            self.assertEqual(fetch.call_count, 2)

    def test_filing_requires_permission_and_label_confirmation(self):
        for push, labels, status in (
            (False, [], "review_label_permission_missing"),
            (True, [], "created_without_review_label"),
            (True, [{"name": evaluator.REVIEW_LABEL}], "filed"),
        ):
            with (
                self.subTest(push=push, labels=labels),
                tempfile.TemporaryDirectory() as directory,
                patch.object(evaluator, "hydrate", return_value=PROOF),
                patch.object(evaluator, "get_json", side_effect=[
                    {"content": "dGhlb3JlbSBtYWluIDogVHJ1ZSA6PSB0cml2aWFs"},
                    {"incomplete_results": False, "total_count": 0},
                    {"login": evaluator.REVIEWER},
                    {"permissions": {"push": push}},
                ]),
                patch.object(evaluator, "fetch", side_effect=[
                    FINDING["lean_quote"], json.dumps({"html_url": "https://example.org/issue", "labels": labels}),
                ]) as fetch,
            ):
                ledger = Path(directory) / "publication.json"
                result = evaluator.publish_finding(FINDING, {"mo-2": PROOF}, ledger, {})
                self.assertEqual(result["status"], status)
                self.assertEqual(fetch.call_count, 2 if push else 1)
                self.assertEqual(ledger.exists(), push)
                if push:
                    self.assertEqual(json.loads(ledger.read_text())["mo-2"]["label_confirmed"], bool(labels))
                else:
                    self.assertEqual(result["verified_draft"], FINDING)

    def test_completion_uses_current_invocation_and_compares_previous_run(self):
        previous = {"reviewed": 18, "elapsed_seconds": 3169}
        current = {
            "invocation": "test-rerun", "reviewed": 20, "elapsed_seconds": 3114,
            "substantive": 8, "failures": [], "batch_usage": [], "rate_limits": [],
            "candidate_results": {}, "publication": [{"status": "review_label_permission_missing"}],
        }
        sender = Mock(return_value=(True, "test"))
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            (state / "metrics.jsonl").write_text(json.dumps(previous) + "\n" + json.dumps(current) + "\n")
            service_start = str(int((evaluator.time.monotonic() - 60) * 1_000_000))
            with (
                patch.object(evaluator, "STATE", state),
                patch.object(evaluator.subprocess, "check_output", return_value=service_start),
                patch.dict(sys.modules, {"budget_bot.photon_asks": SimpleNamespace(send_photon_text=sender)}),
                patch.dict(os.environ, {"INVOCATION_ID": "test-rerun", "SERVICE_RESULT": "success"}),
            ):
                evaluator.notify_completion()
                evaluator.notify_completion()
            self.assertEqual((state / "last-photon-invocation").read_text(), "test-rerun")
        sender.assert_called_once()
        message = sender.call_args.args[0]
        self.assertIn("20 reviewed", message)
        self.assertIn("Previous run: 18 reviews", message)
        self.assertIn("0 label-confirmed filings", message)
        self.assertIn("review label permission missing", message)


if __name__ == "__main__":
    unittest.main()
