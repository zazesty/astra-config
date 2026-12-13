import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import merged_statements
import nightly_scout
import scanner


class TestMergedStatements(unittest.TestCase):
    def test_only_new_paths_on_first_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)

            def git(*args, timeout=10):
                return subprocess.check_output(
                    ["git", "-c", "user.name=fixture", "-c", "user.email=test@example.org",
                     "-c", "commit.gpgsign=false", *args], cwd=repo, timeout=timeout, text=True)

            git("init", "-q", "-b", "main")
            (repo / "statements").mkdir()
            old = repo / "statements/old.lean"
            old.write_text("original")
            git("add", ".")
            git("commit", "-qm", "root")
            git("checkout", "-qb", "topic")
            old.write_text("edit")
            (repo / "statements/new.lean").touch()
            (repo / "reductions").mkdir()
            (repo / "reductions/step.lean").touch()
            git("add", ".")
            git("commit", "-qm", "topic")
            git("checkout", "-q", "main")
            git("merge", "-q", "--no-ff", "topic", "-m", "land")
            mirror = type("History", (), {"git": staticmethod(git)})()
            now = int(time.time())
            self.assertEqual(set(merged_statements.additions(mirror, "HEAD", now)), {"new"})
            self.assertFalse(merged_statements.additions(mirror, "HEAD", now + 86401))

    def test_snapshot_rejects_old_data_and_invalid_files(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(nightly_scout, "__file__", tmp + "/scout.py"):
            path = Path(tmp) / "merged-statements.json"
            path.write_text(json.dumps({"as_of": 100000, "added": {"recent": 96400, "old": 1}}))
            self.assertEqual(nightly_scout.merged_ages(100000), {"recent": 1})
            self.assertEqual(nightly_scout.merged_ages(110000), {})
            path.write_text("broken")
            self.assertEqual(nightly_scout.merged_ages(100000), {})

    def test_new_merges_survive_sample_and_precede_backlog(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "statements").mkdir()
            ages = {"mo-2": 2, "mo-3": .5, "mo-4": 23}
            for i in range(5):
                (repo / f"statements/mo-{i}.lean").write_text("theorem main : True := by sorry")
            with patch.object(scanner, "fetch_recent_statement_ages", return_value={}):
                rows = scanner.scan_candidates(repo, tier="neon", skip_gh=True, disk_scan_limit=1,
                                               merged_ages=ages)
            self.assertEqual({r["id"] for r in rows}, set(ages))
            rows.insert(0, dict(id="old", file="statements/old.lean", rank_score=9999))
            ordered = nightly_scout.order_available(rows, 123, {"mo-3"})
            self.assertEqual([r["id"] for r in ordered], ["mo-3", "mo-2", "mo-4", "old"])

    def test_incremental_refresh_resumes_newest_first_and_ignores_edits(self):
        snapshot = {"added": {"expired": 1}}
        checked = []

        def read(path):
            if path.startswith("commits?"):
                return [dict(sha=sha, commit={"committer": {"date": "2026-12-13T05:00:00Z"}})
                        for sha in ["new", "older"]]
            sha = path.split("/")[1].split("?")[0]
            checked.append(sha)
            return {"files": [
                {"filename": f"statements/{sha}.lean", "status": "added"},
                {"filename": "statements/changed.lean", "status": "modified"},
                {"filename": "reductions/skip.lean", "status": "added"},
            ]}

        now = 1797140000
        self.assertEqual(merged_statements.update(snapshot, read, now, limit=1), 1)
        self.assertEqual(set(snapshot["added"]), {"new"})
        self.assertEqual(merged_statements.update(snapshot, read, now), 1)
        self.assertEqual(merged_statements.update(snapshot, read, now), 0)
        self.assertEqual(set(snapshot["added"]), {"new", "older"})
        self.assertEqual(checked, ["new", "older"])

    def test_failed_sync_or_walk_preserves_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(merged_statements, "STATE", Path(tmp)):
            path = Path(tmp) / "merged-statements.json"
            mirror = type("Mirror", (), {"tip": "a" * 40, "status": "failed"})()
            with patch.object(merged_statements, "additions", return_value={"mo-1": 123}):
                merged_statements.publish(mirror, 124)
            saved = path.read_bytes()
            self.assertEqual(json.loads(saved)["tip"], mirror.tip)
            with patch.object(merged_statements, "additions", side_effect=OSError), self.assertRaises(OSError):
                merged_statements.publish(mirror, 125)
            mirror.tip = None
            with self.assertRaises(RuntimeError):
                merged_statements.publish(mirror, 126)
            self.assertEqual(saved, path.read_bytes())
