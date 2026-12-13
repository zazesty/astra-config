"""Render the real solver prompts without starting a VM or solver."""
from pathlib import Path
import json
import subprocess
import tempfile
from unittest.mock import patch
import nightly_scout
import unittest


TOOLS = Path(__file__).resolve().parent


def render(launcher, warmup=1):
    source = (TOOLS.parent / launcher).read_text()
    prompt = source[source.index("read -r -d '' PROMPT"):].split("\nEOF\n", 1)[0]
    script = """set -eu
source ./nightly-scout.sh
WRAP_TIME=fixture WRAP_EPOCH=100 ACTIVE_MIN=15 MODEL=fixture SOLVER=agy
MODEL_CREDIT=fixture AGENT_CREDIT=fixture TODAY=2026-12-13
SCOUT_RUN_ID=123 SCOUT_SHORTLIST='{"starter":[{"id":"mo-1"}]}'
OMA_WARMUP_OK=$1
""" + prompt + '\nEOF\nprintf "%s" "$PROMPT"\n'
    return subprocess.check_output(["bash", "-c", script, "fixture", str(warmup)], cwd=TOOLS, text=True)


class TestSolverGuidance(unittest.TestCase):
    def test_unknown_warmup_and_pinned_versions(self):
        self.assertIn("warmup unconfirmed", render("oma-nightly.sh", 0))
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {"OMA_FC": directory}):
            repo = Path(directory)
            self.assertEqual(nightly_scout.environment(repo, "abc")["lean"], "unknown")
            (repo / "lean-toolchain").write_text("leanprover/lean4:v4.33.1\n")
            (repo / "lake-manifest.json").write_text(json.dumps(
                {"packages": [{"name": "mathlib", "rev": "a" * 40}]}))
            info = nightly_scout.environment(repo, "abc")
            self.assertEqual(info["lean"], "leanprover/lean4:v4.33.1")
            self.assertEqual(info["mathlib"], "a" * 12)
            self.assertIn("batch_submit.py", info["present"])

    def test_scheduled_and_short_run(self):
        for launcher in ("oma-nightly.sh", "oma-test-pass.sh"):
            with self.subTest(launcher=launcher):
                prompt = render(launcher)
                self.assertIn("--batch-size 1", prompt)
                self.assertIn("--batch-size 4", prompt)
                self.assertIn("single-proof PR", prompt)
                self.assertIn("Standing batch-size rule (adaptive k)", prompt)
                self.assertIn("five minutes without a fresh Lean check", prompt)
                self.assertIn("Build or adapt helpers", prompt)
                self.assertIn("Mandatory Reflection", prompt)
                self.assertIn("If no change was justified", prompt)
                self.assertIn("2026-12-13", prompt)
                self.assertIn("warmup passed", prompt)
                self.assertIn("After launching the first Lean check", prompt)
                self.assertIn("starter mo-1", prompt)
                self.assertNotIn("last 5 lines", prompt)
                self.assertNotIn("Preflight shortlist:", prompt)
                self.assertIn("kaizen=", prompt)
                self.assertIn("verified mathematical progress per hour", prompt)
                self.assertIn("OMA.disproof", prompt)
                self.assertIn("non-MO full statements", prompt)
                self.assertIn("proved-root reduction steps", prompt)
                self.assertIn("step_disproofs_enabled", prompt)
                self.assertIn("--tier 2", prompt)
                self.assertIn("--tier 3", prompt)
                self.assertNotIn("Defer tooling changes", prompt)
                self.assertNotIn("Author 1 concrete", prompt)
