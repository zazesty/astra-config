#!/usr/bin/env python3
"""Zero-token Lean 4 tactic pre-pass for open-math-agents.

Tests standard Lean tactics (`simp`, `omega`, `linarith`, `norm_num`, `ring`,
`decide`, `tauto`, `positivity`, `nlinarith`, `aesop`) directly against
`tools/oma.sh check <id>` before spending any LLM tokens.

For each candidate:
  1. Writes a minimal `proofs/<id>.lean` using `type_of% @<decl>`.
  2. Runs `tools/oma.sh check <id>` with a short per-target timeout.
  3. If ACCEPTED: copies to `.oma/my_drafts/<id>.lean`, records solved in
     `attempt_cache.json`, and keeps it ready for `batch_submit.py`.
  4. For `open` targets, optionally tests a quick `OMA.disproof` pass.
  5. Always cleans up `proofs/<id>.lean` on failure so the tree stays spotless.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


def build_proof_skeleton(
    module: str,
    decl: str,
    disproof: bool = False,
    lean_target: str = "",
) -> str:
    stmt = lean_target or f"type_of% @{decl}"
    if disproof:
        return (
            f"import {module}\n"
            "import Mathlib\n\n"
            f"theorem OMA.disproof : ¬ ({stmt}) := by\n"
            "  push_neg\n"
            "  first\n"
            "  | decide\n"
            "  | omega\n"
            "  | norm_num\n"
            "  | linarith\n"
            "  | simp\n"
        )
    return (
        f"import {module}\n"
        "import Mathlib\n\n"
        f"theorem OMA.solution : {stmt} := by\n"
        "  first\n"
        "  | simp\n"
        "  | omega\n"
        "  | linarith\n"
        "  | norm_num\n"
        "  | ring\n"
        "  | decide\n"
        "  | tauto\n"
        "  | positivity\n"
        "  | nlinarith\n"
        "  | aesop\n"
    )


def update_cache(cache_path: Path, pid: str, status: str, tier: str = "prepass") -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {}
    if cache_path.exists():
        try:
            loaded = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            pass
    entry = data.get(pid)
    if not isinstance(entry, dict):
        entry = {}
    now = time.time()
    if status == "solved":
        entry["status"] = "solved"
        entry["solved_by"] = tier
        entry["solved_at"] = now
        entry.pop("escalate_to_neon", None)
    elif status == "dead_end":
        tiers = entry.get("failed_tiers")
        if not isinstance(tiers, dict):
            tiers = {}
        tiers[tier] = now
        tiers["dead_end"] = now
        entry["failed_tiers"] = tiers
        entry.pop("escalate_to_neon", None)
    elif status == "escalate":
        tiers = entry.get("failed_tiers")
        if not isinstance(tiers, dict):
            tiers = {}
        tiers[tier] = now
        entry["failed_tiers"] = tiers
        entry["escalate_to_neon"] = now
    else:
        tiers = entry.get("failed_tiers")
        if not isinstance(tiers, dict):
            tiers = {}
        tiers[tier] = now
        entry["failed_tiers"] = tiers
        if tier == "neon":
            entry.pop("escalate_to_neon", None)
    data[pid] = entry
    tmp = cache_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(cache_path)


def _run_check_with_pgkill(
    cmd: list[str],
    cwd: str,
    timeout_sec: float,
) -> tuple[int, str, str] | None:
    """Run cmd in its own process group; on timeout, kill the whole group so
    child Lean/lake processes cannot hold stdout/stderr pipes open."""
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout_sec)
        return proc.returncode, stdout or "", stderr or ""
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
        return None


def try_candidate(
    repo_root: Path,
    cand: dict[str, Any],
    timeout_sec: int = 45,
    try_disproof: bool = True,
    deadline: float | None = None,
) -> tuple[bool, str]:
    pid = cand["id"]
    module = cand["module"]
    decl = cand["decl"]
    kind = cand.get("kind", "open")
    proof_file = repo_root / "proofs" / f"{pid}.lean"
    draft_file = repo_root / ".oma" / "my_drafts" / f"{pid}.lean"

    modes = [False, True] if (try_disproof and kind == "open") else [False]
    stmt = str(cand.get("lean_target") or f"type_of% @{decl}")
    for is_disproof in modes:
        eff_timeout: float = float(timeout_sec)
        if deadline is not None:
            remaining = deadline - time.time()
            if remaining < 5.0:
                break
            eff_timeout = min(eff_timeout, remaining)
        proof_file.parent.mkdir(parents=True, exist_ok=True)
        proof_file.write_text(
            build_proof_skeleton(module, decl, disproof=is_disproof, lean_target=stmt),
            encoding="utf-8",
        )
        try:
            res = _run_check_with_pgkill(
                ["bash", "tools/oma.sh", "check", pid],
                cwd=str(repo_root),
                timeout_sec=eff_timeout,
            )
            if res is not None:
                rc, stdout, stderr = res
                combined = stdout + "\n" + stderr
                if rc == 0 and ("ACCEPTED" in combined.upper() or '"verdict": "accepted"' in combined.lower()):
                    draft_file.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(proof_file, draft_file)
                    return True, ("disproof" if is_disproof else "proof")
        finally:
            if proof_file.exists():
                proof_file.unlink()
    return False, ""


def main() -> int:
    ap = argparse.ArgumentParser(description="Zero-token Lean tactic pre-pass")
    ap.add_argument("--repo", default=".", help="Path to open-math-agents checkout")
    ap.add_argument("--candidates", required=True, help="JSON file of candidates from scanner.py")
    ap.add_argument("--max-targets", type=int, default=20)
    ap.add_argument("--timeout", type=int, default=45, help="Per-check timeout in seconds")
    ap.add_argument("--max-seconds", type=int, default=480, help="Total pre-pass time cap in seconds")
    ap.add_argument("--no-disproof", action="store_true")
    args = ap.parse_args()

    repo_root = Path(args.repo).resolve()
    cache_path = repo_root / ".oma" / "my_drafts" / "attempt_cache.json"
    cands = json.loads(Path(args.candidates).read_text(encoding="utf-8"))[: args.max_targets]

    start = time.time()
    deadline = start + args.max_seconds
    solved: list[dict[str, Any]] = []
    checked = 0
    for cand in cands:
        if (deadline - time.time()) < 5.0:
            break
        checked += 1
        ok, mode = try_candidate(
            repo_root,
            cand,
            timeout_sec=args.timeout,
            try_disproof=not args.no_disproof,
            deadline=deadline,
        )
        if ok:
            update_cache(cache_path, cand["id"], "solved", tier="prepass")
            solved.append({"id": cand["id"], "points": cand["points"], "mode": mode})
            print(f"PREPASS_SOLVED {cand['id']} points={cand['points']} mode={mode}", flush=True)
        else:
            update_cache(cache_path, cand["id"], "failed", tier="prepass")

    print(json.dumps({"solved": solved, "checked": checked}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
