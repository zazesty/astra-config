import importlib.util
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

import batch_submit
import submission_checks
import submission_outcomes

SPEC = importlib.util.spec_from_file_location("oma_pr_drain", Path(__file__).resolve().parents[1] / "oma-pr-drain.py")
drain = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(drain)


class TestSubmissionFlow(unittest.TestCase):
    def test_exact_pr_titles_and_body_paths(self):
        responses = iter([
            (200, {}),
            (404, {}),
            (404, {}),
            (404, {}),
            (200, {"items": [
                {"number": 21, "state": "open", "title": "mo-1234", "body": ""},
                {"number": 22, "state": "open", "title": "[batch] proofs", "body": "See `proofs/mo-42.lean`"},
                {"number": 23, "state": "closed", "title": "mo-123"},
            ], "total_count": 3, "incomplete_results": False}),
        ])
        blocked = submission_checks.screen(
            ["proofs/mo-1.lean", "proofs/mo-123.lean", "proofs/mo-42.lean", "proofs/mo-1234.lean"],
            lambda _: next(responses),
        )
        self.assertEqual(blocked, {
            "proofs/mo-1.lean": {"reason": "already_on_main"},
            "proofs/mo-1234.lean": {"reason": "competing_pr", "pr": 21},
            "proofs/mo-42.lean": {"reason": "competing_pr", "pr": 22},
        })

    def test_incomplete_check_does_not_authorize_submission(self):
        with self.assertRaises(submission_checks.LookupFailed):
            submission_checks.search_claims(
                ["mo-1"], lambda _: (200, {"items": [], "total_count": 10, "incomplete_results": True}),
            )

    def test_drain_persists_salvage_before_opening_pr(self):
        old = drain.normalize_entry({
            "id": "oma/batch-x", "branch": "oma/batch-x",
            "files": ["proofs/mo-1.lean", "proofs/mo-2.lean"],
        })
        replacement = {**old, "head": "zazesty:oma/salvage-x", "files": ["proofs/mo-2.lean"]}
        with (
            patch.object(drain, "screen", side_effect=[{"proofs/mo-1.lean": {"reason": "already_on_main"}}, {}]),
            patch.object(drain, "repair_batch", return_value=replacement) as repair,
            patch.object(drain, "gh_request", side_effect=[(200, []), (200, []), (201, {"number": 1})]) as api,
            patch.object(drain, "log"),
            patch.object(drain.time, "sleep"),
        ):
            remaining = drain.drain([old], "fake", False, 10)
            self.assertEqual(remaining, [replacement])
            self.assertEqual(api.call_count, 1)
            repair.assert_called_once_with(old, ["proofs/mo-2.lean"], "fake")
            self.assertEqual(drain.drain(remaining, "fake", False, 10), [])
            self.assertEqual(api.call_args.args[0], "POST")
            self.assertEqual(api.call_args.kwargs["payload"]["head"], replacement["head"])

    def test_repair_reuses_checked_blobs_on_same_parent(self):
        item = drain.normalize_entry({
            "id": "oma/batch-x", "branch": "oma/batch-x",
            "files": ["proofs/mo-1.lean", "proofs/mo-2.lean"],
        })
        with patch.object(drain, "gh_request", side_effect=[
            (200, {"object": {"sha": "head"}}),
            (200, {"parents": [{"sha": "parent"}]}),
            (200, {"files": [
                {"filename": "proofs/mo-1.lean", "status": "added", "sha": "drop"},
                {"filename": "proofs/mo-2.lean", "status": "added", "sha": "keep"},
            ]}),
            (404, {}),
            (200, {"tree": {"sha": "base-tree"}}),
            (201, {"sha": "subset-tree"}),
            (201, {"sha": "new-commit"}),
            (201, {}),
        ]) as api:
            result = drain.repair_batch(item, ["proofs/mo-2.lean"], "fake")
            self.assertIn("oma/salvage-", result["head"])
            self.assertEqual(result["files"], ["proofs/mo-2.lean"])
            self.assertIn("Agent: antigravity", result["body"])
            self.assertEqual(api.call_args_list[5].args[3], {
                "base_tree": "base-tree", "tree": [
                    {"path": "proofs/mo-2.lean", "mode": "100644", "type": "blob", "sha": "keep"},
                ],
            })
            self.assertEqual(api.call_args_list[6].args[3]["parents"], ["parent"])

    def test_direct_queues_when_claim_appears_after_push(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            draft = repo / ".oma/my_drafts/mo-1.lean"
            draft.parent.mkdir(parents=True)
            draft.write_text("proof")

            def run(args, repo, timeout=60):
                value = ""
                if args[:3] == ["gh", "auth", "token"]:
                    value = "fake-token"
                elif args[:2] == ["git", "symbolic-ref"]:
                    value = "main"
                elif args[:2] == ["git", "rev-parse"]:
                    value = "proof-head"
                return CompletedProcess(args, 0, value, "")

            with (
                patch.object(batch_submit, "run", side_effect=run),
                patch.object(batch_submit, "gate_commit"),
                patch.object(batch_submit, "screen", side_effect=[{}, {"proofs/mo-1.lean": {"reason": "competing_pr"}}]),
                patch.object(batch_submit, "github") as github,
            ):
                result = batch_submit.submit_batch(repo, ["mo-1"], "Neon")
                self.assertEqual(result["status"], "queued_for_screening")
                github.assert_not_called()
                self.assertIn('proofs/mo-1.lean', (draft.parent / "pending_prs.jsonl").read_text())

    def test_credit_uses_the_exact_merged_pr(self):
        with patch.object(submission_outcomes, "read_json", return_value={"solution": {
            "pr_url": "https://github.com/lefttosolve2/open-math-agents/pull/70#proofs/mo-1.lean",
            "handle": "zazesty", "points": 48,
        }}):
            self.assertEqual(submission_outcomes.credited_points(70, "proofs/mo-1.lean"), 48)
            self.assertIsNone(submission_outcomes.credited_points(71, "proofs/mo-1.lean"))


if __name__ == "__main__":
    unittest.main()
