"""Unit tests for fv_upstream_pr.py."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import fv_upstream_pr as up  # noqa: E402
import verify_gate  # noqa: E402


PATCH_A = """diff --git a/library/core/src/num/nonzero.rs b/library/core/src/num/nonzero.rs
index 1111111..2222222 100644
--- a/library/core/src/num/nonzero.rs
+++ b/library/core/src/num/nonzero.rs
@@ -10,0 +11,7 @@
+#[cfg(kani)]
+mod verify {
+    #[kani::proof]
+    fn check_a() {
+        assert!(true);
+    }
+}
"""

PATCH_B = """diff --git a/library/core/src/num/nonzero.rs b/library/core/src/num/nonzero.rs
index 1111111..3333333 100644
--- a/library/core/src/num/nonzero.rs
+++ b/library/core/src/num/nonzero.rs
@@ -10,0 +11,7 @@
+#[cfg(kani)]
+mod verify {
+    #[kani::proof]
+    fn check_b() {
+        assert!(true);
+    }
+}
"""


class TestFvUpstreamPr(unittest.TestCase):
    def _init_git_repo(self, path: Path) -> None:
        subprocess.run(["git", "init", str(path)], check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(path), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
        src = path / "library/core/src/num/nonzero.rs"
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_text("pub fn existing() {}\n#[cfg(kani)]\nmod verify {}\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(path), "add", "."], check=True)
        subprocess.run(["git", "-C", str(path), "commit", "-m", "base"], check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(path), "update-ref", "refs/remotes/upstream/main", "HEAD"], check=True)

    def test_compose_batch_appends_multiple_patches_and_renames_duplicate_mods(self):
        with tempfile.TemporaryDirectory() as td:
            mirror = Path(td) / "mirror"
            comp = Path(td) / "comp"
            self._init_git_repo(mirror)
            (comp / "proofs/a").mkdir(parents=True, exist_ok=True)
            (comp / "proofs/b").mkdir(parents=True, exist_ok=True)
            (comp / "proofs/a/patch.diff").write_text(PATCH_A, encoding="utf-8")
            (comp / "proofs/b/patch.diff").write_text(PATCH_B, encoding="utf-8")

            batch = {
                "challenge_issue": "656",
                "branch": "fv/challenge-656",
                "labels": ["Maintenance"],
                "harnesses": [
                    {"harness_name": "check_a", "patch_path": "proofs/a/patch.diff", "crate": "core", "target_fn": "a"},
                    {"harness_name": "check_b", "patch_path": "proofs/b/patch.diff", "crate": "core", "target_fn": "b"},
                ],
            }
            res = up.compose_batch(mirror, comp, batch)
            self.assertTrue(res["ok"], res)
            self.assertEqual(len(res["included"]), 2)
            self.assertIn("mod verify_fv_check_a", res["diff"])
            self.assertIn("mod verify_fv_check_b", res["diff"])
            integrity = verify_gate.check_patch_integrity(res["diff"])
            self.assertTrue(integrity["ok"], integrity["errors"])
            self.assertEqual(sorted(integrity["harnesses"]), ["check_a", "check_b"])

    def test_filter_and_rank_batches_filters_closed_proposals_existing_and_competing(self):
        with tempfile.TemporaryDirectory() as td:
            comp = Path(td)
            for name in ("h_open", "h_closed", "h_prop", "h_main", "h_comp"):
                p = comp / f"proofs/{name}/patch.diff"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(PATCH_A.replace("check_a", name), encoding="utf-8")
            rows = [
                {"harness_name": "h_open", "challenge_issue": "656", "crate": "core", "patch_path": "proofs/h_open/patch.diff", "upstream_pr_status": "companion_only"},
                {"harness_name": "h_closed", "challenge_issue": "526", "crate": "alloc", "patch_path": "proofs/h_closed/patch.diff", "upstream_pr_status": "companion_only"},
                {"harness_name": "h_prop", "challenge_issue": "771", "crate": "alloc", "patch_path": "proofs/h_prop/patch.diff", "upstream_pr_status": "companion_only"},
                {"harness_name": "h_main", "challenge_issue": "656", "crate": "core", "patch_path": "proofs/h_main/patch.diff", "upstream_pr_status": "companion_only"},
                {"harness_name": "h_comp", "challenge_issue": "281", "crate": "core", "patch_path": "proofs/h_comp/patch.diff", "upstream_pr_status": "companion_only"},
            ]
            issues = {
                "656": {"state": "open", "labels": [{"name": "Maintenance"}], "title": "NonZero"},
                "526": {"state": "closed", "labels": [{"name": "Challenge"}], "title": "Box"},
                "771": {"state": "open", "labels": [{"name": "Challenge Proposal"}], "title": "CString"},
                "281": {"state": "open", "labels": [{"name": "Challenge"}], "title": "slice"},
            }
            open_prs = [
                {"number": 900, "user": {"login": "other"}, "title": "Challenge #281 partial", "body": ""},
            ]
            out = up.filter_and_rank_batches(rows, comp, issues, open_prs, {"h_main"})
            self.assertEqual([b["challenge_issue"] for b in out["eligible_batches"]], ["656", "281"])
            self.assertEqual(out["skipped"]["issue_closed"], 1)
            self.assertEqual(out["skipped"]["issue_proposal_or_other"], 1)
            self.assertEqual(out["skipped"]["already_in_main"], 1)

    def test_pr_body_and_ledger_status_update(self):
        batch = {"challenge_issue": "656", "labels": ["Maintenance"]}
        inc = [{"crate": "core", "target_fn": "NonZero::unchecked_mul", "harness_name": "check_mul", "kani_seconds": 40.0}]
        body = up.build_pr_body(batch, inc)
        self.assertIn("Part of #656", body)
        self.assertNotIn("Resolves #656", body)
        self.assertIn(up.LICENSE_LINE, body)

        with tempfile.TemporaryDirectory() as td:
            comp = Path(td)
            (comp / "ledger.jsonl").write_text(
                json.dumps({"harness_name": "check_mul", "upstream_pr_status": "companion_only"}) + "\n",
                encoding="utf-8",
            )
            up.update_ledger_rows(comp, {"check_mul"}, {"upstream_pr_status": "open", "upstream_pr_number": 999})
            rows = up.load_ledger(comp)
            self.assertEqual(rows[0]["upstream_pr_status"], "open")
            self.assertEqual(rows[0]["upstream_pr_number"], 999)
            up.update_ledger_rows(comp, {"check_mul"}, {"upstream_pr_status": "merged"})
            self.assertEqual(up.load_ledger(comp)[0]["upstream_pr_status"], "merged")


    def test_adaptive_limits_and_style_feedback_harvest(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            comp = Path(td) / "comp"
            state_dir = Path(td) / "state"
            comp.mkdir()
            (comp / "ledger.jsonl").write_text(
                json.dumps({"harness_name": "h1", "upstream_pr_status": "open", "upstream_pr_number": 884}) + "\n",
                encoding="utf-8",
            )
            cold = up.compute_adaptive_limits(comp, 2, 15)
            self.assertEqual(cold["max_open_prs"], 2)
            self.assertEqual(cold["max_harnesses_per_pr"], 15)

            (comp / "ledger.jsonl").write_text(
                json.dumps({"harness_name": "h1", "upstream_pr_status": "merged", "upstream_pr_number": 884}) + "\n",
                encoding="utf-8",
            )
            warm = up.compute_adaptive_limits(comp, 2, 15)
            self.assertEqual(warm["max_open_prs"], 4)
            self.assertEqual(warm["max_harnesses_per_pr"], 25)

            def fake_gh(method, ep, token):
                if ep.endswith("/issues/884/comments"):
                    return 200, [
                        {"id": 1, "user": {"login": "zazesty"}, "body": "self comment"},
                        {"id": 2, "user": {"login": "github-actions[bot]"}, "body": "bot"},
                        {"id": 3, "user": {"login": "celinval"}, "body": "Please use pub mod verify."},
                    ]
                return 200, []

            state = {}
            with mock.patch.object(up, "gh_request", side_effect=fake_gh):
                n1 = up.harvest_style_feedback(884, state, state_dir, "tok")
                n2 = up.harvest_style_feedback(884, state, state_dir, "tok")
            self.assertEqual(n1, 1)
            self.assertEqual(n2, 0)
            notes = (state_dir / "upstream-style-notes.md").read_text(encoding="utf-8")
            self.assertIn("[PR #884 @celinval] Please use pub mod verify.", notes)


if __name__ == "__main__":
    unittest.main()
