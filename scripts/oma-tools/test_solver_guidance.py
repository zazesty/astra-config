"""Render the real solver prompts without starting a VM or solver."""
from pathlib import Path
import subprocess
import unittest


TOOLS = Path(__file__).resolve().parent


def render(launcher):
    source = (TOOLS.parent / launcher).read_text()
    prompt = source[source.index("read -r -d '' PROMPT"):].split("\nEOF\n", 1)[0]
    script = """set -eu
source ./nightly-scout.sh
WRAP_TIME=fixture WRAP_EPOCH=100 ACTIVE_MIN=15 MODEL=fixture SOLVER=agy
MODEL_CREDIT=fixture AGENT_CREDIT=fixture TODAY=2026-12-13
SCOUT_RUN_ID=123 SCOUT_SHORTLIST='{"starter":[{"id":"mo-1"}]}'
OMA_WARMUP_OK=1
""" + prompt + '\nEOF\nprintf "%s" "$PROMPT"\n'
    return subprocess.check_output(["bash", "-c", script], cwd=TOOLS, text=True)


class TestSolverGuidance(unittest.TestCase):
    def test_scheduled_and_short_run(self):
        for launcher, batch in [("oma-nightly.sh", 30), ("oma-test-pass.sh", 8)]:
            with self.subTest(launcher=launcher):
                prompt = render(launcher)
                self.assertIn(f"--batch-size {batch}", prompt)
                self.assertIn("five minutes without a fresh Lean check", prompt)
                self.assertIn("Build or adapt helpers", prompt)
                self.assertIn("Mandatory Reflection", prompt)
                self.assertIn("If no change was justified", prompt)
                self.assertIn("2026-12-13", prompt)
                self.assertIn("mo-1", prompt)
                self.assertIn("kaizen=", prompt)
                self.assertNotIn("Defer tooling changes", prompt)
                self.assertNotIn("Author 1 concrete", prompt)
