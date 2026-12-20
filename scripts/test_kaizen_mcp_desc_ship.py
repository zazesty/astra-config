"""Unit tests for kaizen-mcp-desc-ship.sh diff-shape and allowlist gates."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path("/root/astra-config/scripts/kaizen-mcp-desc-ship.sh")


def _run(cmd: list[str], cwd: Path, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    return subprocess.run(cmd, cwd=cwd, env=full_env, capture_output=True, text=True)


class TestKaizenMcpDescShip(unittest.TestCase):
    def _make_repo(self, td: str) -> Path:
        repo = Path(td)
        _run(["git", "init", "-q"], repo)
        _run(["git", "config", "user.email", "test@local"], repo)
        _run(["git", "config", "user.name", "Test"], repo)
        (repo / "README.md").write_text("# MCP\nOld docs\n")
        (repo / "src").mkdir()
        (repo / "src/panel.ts").write_text(
            'const s = z.enum(["grok", "neon"]).describe(\n'
            '  "Old panel wording " +\n'
            '  "with stale seat."\n'
            ');\n'
        )
        _run(["git", "add", "."], repo)
        _run(["git", "commit", "-q", "-m", "init"], repo)
        return repo

    def test_allows_description_only_diff_in_panel_ts(self):
        with tempfile.TemporaryDirectory() as td:
            repo = self._make_repo(td)
            (repo / "src/panel.ts").write_text(
                'const s = z.enum(["grok", "neon"]).describe(\n'
                '  "Updated panel wording " +\n'
                '  "with current seat."\n'
                ');\n'
            )
            res = _run(["bash", str(SCRIPT), str(repo)], repo, {"KAIZEN_MCP_DRY_RUN": "1"})
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("dry-run gate OK", res.stdout)

    def test_rejects_enum_or_logic_change_in_panel_ts(self):
        with tempfile.TemporaryDirectory() as td:
            repo = self._make_repo(td)
            (repo / "src/panel.ts").write_text(
                'const s = z.enum(["grok", "neon", "opus"]).describe(\n'
                '  "Old panel wording " +\n'
                '  "with stale seat."\n'
                ');\n'
            )
            res = _run(["bash", str(SCRIPT), str(repo)], repo, {"KAIZEN_MCP_DRY_RUN": "1"})
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("non-description diff", res.stderr)

    def test_rejects_other_dirty_file(self):
        with tempfile.TemporaryDirectory() as td:
            repo = self._make_repo(td)
            (repo / "src/other.ts").write_text("export const x = 1;\n")
            res = _run(["bash", str(SCRIPT), str(repo)], repo, {"KAIZEN_MCP_DRY_RUN": "1"})
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("untracked file", res.stderr)


if __name__ == "__main__":
    unittest.main()
