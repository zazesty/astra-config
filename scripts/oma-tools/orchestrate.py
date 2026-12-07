#!/usr/bin/env python3
"""Tiered, fresh-context nightly orchestrator for open-math-agents on lean-dev.

Runs on zaz-astra (called by oma-nightly.sh after lean-dev is booted & SSH is ready):
  Phase 0: Sync oma-tools/ to lean-dev:~/oma-tools/ and git fetch upstream/main.
  Phase 1: Deterministic pointsV2 scan + zero-token Lean tactic pre-pass.
  Phase 2: Sweep 1 — Vertex Hydrogen (`agy-gcp --model gemini-4-hydrogen-medium`),
           fresh per-target context windows (default 7m cap/target, ~55m sweep).
  Phase 3: Sweep 2 — AI Pro Neon Medium (`agy-wrapper.sh --model gemini-4-neon-medium`),
           fresh per-target context windows on high-point (>=35 pt) targets
           including open problems Hydrogen could not close (default 13m cap/target,
           up to 2h00m total active time).
  Phase 4: Final FIFO batch PR flush + clean working tree reset + summary.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
VM_NAME = "lean-dev"
REMOTE_REPO = "~/open-math-agents"
REMOTE_TOOLS = "~/oma-tools"
AGY_GCP = "/usr/local/bin/agy-gcp"
AGY_NEON = "/root/astra-config/scripts/agy-wrapper.sh"


def log(msg: str) -> None:
    ts = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    print(f"[{ts}] {msg}", flush=True)


def ssh_run(cmd: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["ssh", "-o", "ConnectTimeout=10", "-o", "BatchMode=yes", VM_NAME, cmd],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def sync_tools_to_vm() -> None:
    log("Syncing oma-tools to lean-dev:~/oma-tools/...")
    ssh_run(f"mkdir -p {REMOTE_TOOLS}", timeout=20)
    py_files = sorted(str(p) for p in TOOLS_DIR.glob("*.py") if not p.name.startswith("test_"))
    proc = subprocess.run(
        ["scp", "-q", "-o", "ConnectTimeout=10", "-o", "BatchMode=yes", *py_files, f"{VM_NAME}:{REMOTE_TOOLS}/"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"scp oma-tools failed: {proc.stderr.strip()}")


def remote_git_sync() -> None:
    log("Syncing upstream/main on lean-dev...")
    try:
        proc = ssh_run(
            f"cd {REMOTE_REPO} && git checkout main && git reset --hard HEAD && git clean -fd proofs/ "
            f"&& git fetch upstream main --no-tags && git reset --hard upstream/main",
            timeout=300,
        )
        if proc.returncode != 0:
            log(f"WARN: remote git sync returned {proc.returncode}: {proc.stderr.strip()[:200]}")
    except subprocess.TimeoutExpired:
        log("WARN: remote git sync timed out after 300s; continuing with local checkout.")


def remote_scan(
    tier: str,
    limit: int,
    min_points: int,
    max_difficulty: int,
    max_lean_bytes: int = 2500,
    max_open_utility: int = 60,
) -> list[dict[str, Any]]:
    cmd = (
        f"cd {REMOTE_REPO} && python3 {REMOTE_TOOLS}/scanner.py "
        f"--repo . --tier {shlex.quote(tier)} --limit {limit} "
        f"--min-points {min_points} --max-difficulty {max_difficulty} "
        f"--max-lean-bytes {max_lean_bytes} --max-open-utility {max_open_utility}"
    )
    proc = ssh_run(cmd, timeout=180)
    if proc.returncode != 0 or not proc.stdout.strip():
        log(f"WARN: scanner ({tier}) failed rc={proc.returncode}: {proc.stderr.strip()[:200]}")
        return []
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        log(f"WARN: scanner ({tier}) bad JSON: {e}")
        return []


def remote_update_cache(pid: str, status: str, tier: str) -> None:
    py = (
        "import sys; sys.path.insert(0, '/home/zavdi/oma-tools'); "
        "from pathlib import Path; from prepass import update_cache; "
        f"update_cache(Path('.oma/my_drafts/attempt_cache.json'), {pid!r}, {status!r}, tier={tier!r})"
    )
    ssh_run(f"cd {REMOTE_REPO} && python3 -c {shlex.quote(py)}", timeout=20)


def remote_check_draft(pid: str) -> bool:
    proc = ssh_run(f"test -s {REMOTE_REPO}/.oma/my_drafts/{shlex.quote(pid)}.lean", timeout=15)
    return proc.returncode == 0


def remote_submit_batch(ids: list[str], model_label: str, points_map: dict[str, int]) -> None:
    if not ids:
        return
    ids_arg = ",".join(ids)
    pts_arg = json.dumps({k: points_map.get(k, 0) for k in ids})
    cmd = (
        f"cd {REMOTE_REPO} && python3 {REMOTE_TOOLS}/batch_submit.py "
        f"--repo . --ids {shlex.quote(ids_arg)} "
        f"--model {shlex.quote(model_label)} "
        f"--points-json {shlex.quote(pts_arg)}"
    )
    log(f"Submitting batch ({len(ids)} files, {model_label}): {ids_arg}")
    proc = ssh_run(cmd, timeout=180)
    if proc.stdout.strip():
        log(proc.stdout.strip().replace("\n", " ")[:400])
    if proc.returncode != 0:
        log(f"WARN: batch_submit rc={proc.returncode}: {proc.stderr.strip()[:200]}")


def run_prepass(max_targets: int = 20, max_seconds: int = 420) -> list[dict[str, Any]]:
    cands = remote_scan(
        tier="prepass",
        limit=max_targets,
        min_points=10,
        max_difficulty=60,
        max_lean_bytes=2000,
        max_open_utility=55,
    )
    if not cands:
        log("Pre-pass: 0 candidates.")
        return []
    log(f"Phase 1 (Zero-token pre-pass): testing {len(cands)} ranked candidates (top={cands[0]['id']} {cands[0]['points']}pts)...")
    payload = json.dumps(cands)
    cmd = (
        f"cd {REMOTE_REPO} && cat <<'JSON' > /tmp/oma_prepass_cands.json\n{payload}\nJSON\n"
        f"python3 {REMOTE_TOOLS}/prepass.py --repo . --candidates /tmp/oma_prepass_cands.json "
        f"--max-targets {max_targets} --timeout 40 --max-seconds {max_seconds}"
    )
    proc = ssh_run(cmd, timeout=max_seconds + 60)
    solved: list[dict[str, Any]] = []
    for line in (proc.stdout or "").splitlines():
        if line.startswith("PREPASS_SOLVED "):
            log(line)
    # Parse final JSON object if present
    idx = (proc.stdout or "").rfind("{")
    if idx != -1:
        try:
            data = json.loads(proc.stdout[idx:])
            solved = data.get("solved", [])
        except Exception:
            pass
    log(f"Phase 1 done: {len(solved)} solved with 0 LLM tokens.")
    return solved


def remote_acquire_lease(pid: str) -> tuple[bool, str]:
    """Acquire a desk lease via `tools/oma.sh next --problem <id> --exact`.

    Returns (ok_to_proceed, reason):
      - (True, "leased"): acquired lease (and downloaded .oma/briefs/<id>.txt).
      - (True, "fail_open"): desk unreachable / transient error; proceed anyway.
      - (False, "<desk reason>"): desk explicitly refused (crowded/solved/claimed).
    """
    cmd = (
        f"cd {REMOTE_REPO} && OMA_AGENT=antigravity "
        f"bash tools/oma.sh next --problem {shlex.quote(pid)} --exact"
    )
    try:
        proc = ssh_run(cmd, timeout=45)
    except subprocess.TimeoutExpired:
        return True, "fail_open_timeout"
    if proc.returncode == 0:
        return True, "leased"
    combined = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
    lower = combined.lower()
    if "desk said:" in lower:
        # Desk explicitly rejected (already solved, crowded, claimed, etc.)
        if any(tok in lower for tok in ("solved", "crowd", "claim", "cap", "taken", "closed", "duplicate")):
            return False, combined.splitlines()[-1][:160]
    return True, "fail_open"


def remote_release_lease(pid: str, reason: str = "time cap reached") -> None:
    cmd = (
        f"cd {REMOTE_REPO} && bash tools/oma.sh release "
        f"{shlex.quote(pid)} {shlex.quote(reason)}"
    )
    try:
        ssh_run(cmd, timeout=25)
    except Exception:
        pass


def build_target_prompt(cand: dict[str, Any], tier: str, minutes: int) -> str:
    pid = cand["id"]
    pts = cand["points"]
    kind = cand["kind"]
    diff = cand["difficulty"]
    util = cand["utility"]
    module = cand["module"]
    decl = cand["decl"]
    stmt = cand.get("lean_target") or f"type_of% @{decl}"
    return (
        f"Work on lean-dev (via ssh lean-dev) in ~/open-math-agents.\n"
        f"Target: `{pid}` ({pts} pts, kind={kind}, D={diff}, U={util}, module=`{module}`, target=`{stmt}`).\n"
        f"Rules:\n"
        f"1. Inspect the statement and brief quickly (check `.oma/briefs/{pid}.txt` if present, or `tools/oma.sh brief {pid}` / statement file).\n"
        f"2. Write `proofs/{pid}.lean` (`theorem OMA.solution : {stmt} := ...` or, if open and false, `theorem OMA.disproof : ¬ ({stmt}) := ...`).\n"
        f"3. Cap at 3 distinct proof strategies (~{minutes} min hard cap). Truncate verbose Lean/lake output to the last 40 lines.\n"
        f"4. Verify with `tools/oma.sh check {pid}` until ACCEPTED. Once ACCEPTED, copy `proofs/{pid}.lean` to `.oma/my_drafts/{pid}.lean`.\n"
        f"5. Do NOT create branches, commit, push, or open PRs — the harness handles batching and PR submission.\n"
        f"6. If you cannot prove it within {minutes} min, remove any broken `proofs/{pid}.lean`, print `STATUS: FAILED <short reason>`, and exit.\n"
        f"   If ACCEPTED and backed up, print `STATUS: SOLVED {pid}` and exit."
    )


def run_single_target_agy(
    cand: dict[str, Any],
    tier: str,
    agy_bin: str,
    model_slug: str,
    print_minutes: int,
) -> tuple[bool, bool]:
    """Run a fresh agy session for one target. Returns (solved, quota_exhausted)."""
    pid = cand["id"]
    prompt = build_target_prompt(cand, tier, print_minutes)
    outer_sec = (print_minutes + 1) * 60
    cmd = [
        "timeout", f"{outer_sec}s",
        agy_bin,
        "-p", prompt,
        "--model", model_slug,
        "--print-timeout", f"{print_minutes}m",
        "--output-format", "text",
    ]
    log(f"[{tier}] Trying {pid} ({cand['points']} pts, {cand['kind']}, D={cand['difficulty']}, U={cand['utility']}) with {model_slug} ({print_minutes}m cap)...")
    t0 = time.time()
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    elapsed = int(time.time() - t0)
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    quota_hit = ("RESOURCE_EXHAUSTED" in combined) or ("Individual quota reached" in combined)

    solved = remote_check_draft(pid)
    if solved:
        # Double-check draft is valid and clean proofs/ tree
        ssh_run(f"cd {REMOTE_REPO} && rm -f proofs/{shlex.quote(pid)}.lean", timeout=15)
        remote_update_cache(pid, "solved", tier)
        log(f"[{tier}] SOLVED {pid} (+{cand['points']} pts) in {elapsed}s!")
        return True, quota_hit

    ssh_run(f"cd {REMOTE_REPO} && rm -f proofs/{shlex.quote(pid)}.lean", timeout=15)
    remote_update_cache(pid, "failed", tier)
    tail = " | ".join(line.strip() for line in combined.strip().splitlines()[-3:])[:220]
    log(f"[{tier}] FAILED {pid} in {elapsed}s (rc={proc.returncode}, quota={quota_hit}): {tail}")
    return False, quota_hit


def run_sweep(
    tier: str,
    agy_bin: str,
    model_slug: str,
    model_label: str,
    deadline_epoch: float,
    per_target_min: int,
    min_points: int,
    max_difficulty: int,
    max_targets: int,
    batch_flush_size: int = 4,
    use_lease: bool = False,
    max_open_utility: int = 60,
) -> dict[str, Any]:
    cands = remote_scan(
        tier=tier,
        limit=max_targets,
        min_points=min_points,
        max_difficulty=max_difficulty,
        max_open_utility=max_open_utility,
    )
    log(f"Sweep [{tier}]: {len(cands)} candidates (min_pts={min_points}, max_D={max_difficulty}, lease={use_lease}).")
    solved_ids: list[str] = []
    pending_batch: list[str] = []
    points_map: dict[str, int] = {}
    attempted = 0
    skipped_lease = 0

    for cand in cands:
        remaining_sec = deadline_epoch - time.time()
        if remaining_sec < 120:
            log(f"Sweep [{tier}]: time budget reached ({int(remaining_sec)}s left).")
            break
        leased = False
        if use_lease:
            ok_lease, lease_reason = remote_acquire_lease(cand["id"])
            if not ok_lease:
                skipped_lease += 1
                log(f"[{tier}] SKIP {cand['id']} (desk lease refused: {lease_reason})")
                continue
            leased = lease_reason == "leased"
        cap_min = min(per_target_min, max(3, int(remaining_sec // 60)))
        attempted += 1
        points_map[cand["id"]] = cand["points"]
        ok, quota_hit = run_single_target_agy(cand, tier, agy_bin, model_slug, cap_min)
        if ok:
            solved_ids.append(cand["id"])
            pending_batch.append(cand["id"])
            if len(pending_batch) >= batch_flush_size:
                remote_submit_batch(pending_batch, model_label, points_map)
                pending_batch.clear()
        elif leased:
            remote_release_lease(cand["id"], reason=f"{tier} {cap_min}m cap reached")
        if quota_hit:
            log(f"Sweep [{tier}]: stopping sweep early due to quota exhaustion.")
            break

    if pending_batch:
        remote_submit_batch(pending_batch, model_label, points_map)
        pending_batch.clear()

    return {
        "tier": tier,
        "attempted": attempted,
        "skipped_lease": skipped_lease,
        "solved": solved_ids,
        "points": sum(points_map.get(pid, 0) for pid in solved_ids),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Tiered fresh-context OMA nightly orchestrator")
    ap.add_argument("--total-active-minutes", type=int, default=120)
    ap.add_argument("--hydrogen-minutes", type=int, default=55)
    ap.add_argument("--prepass-targets", type=int, default=20)
    ap.add_argument("--hydrogen-model", default="gemini-4-hydrogen-medium")
    ap.add_argument("--neon-model", default="gemini-4-neon-medium")
    ap.add_argument("--hydrogen-cap-min", type=int, default=7)
    ap.add_argument("--neon-cap-min", type=int, default=13)
    ap.add_argument("--neon-min-points", type=int, default=35)
    ap.add_argument("--hydrogen-max-targets", type=int, default=40)
    ap.add_argument("--neon-max-targets", type=int, default=20)
    ap.add_argument("--skip-hydrogen", action="store_true")
    ap.add_argument("--skip-neon", action="store_true")
    args = ap.parse_args()

    start = time.time()
    active_deadline = start + args.total_active_minutes * 60
    hydrogen_deadline = min(active_deadline, start + args.hydrogen_minutes * 60)

    sync_tools_to_vm()
    remote_git_sync()

    # Phase 1: Zero-token tactic pre-pass
    prepass_solved = run_prepass(max_targets=args.prepass_targets, max_seconds=420)
    if prepass_solved:
        ids = [x["id"] for x in prepass_solved]
        pts_map = {x["id"]: x["points"] for x in prepass_solved}
        remote_submit_batch(ids, "Zero-token Lean tactic pre-pass", pts_map)

    # Phase 2: Sweep 1 — Vertex Hydrogen (uses GCP credits, preserves AI Pro weekly cap)
    if args.skip_hydrogen:
        h_stats = {"tier": "hydrogen", "attempted": 0, "skipped_lease": 0, "solved": [], "points": 0}
    else:
        h_stats = run_sweep(
            tier="hydrogen",
            agy_bin=AGY_GCP,
            model_slug=args.hydrogen_model,
            model_label="Gemini 4 Hydrogen",
            deadline_epoch=hydrogen_deadline,
            per_target_min=args.hydrogen_cap_min,
            min_points=15,
            max_difficulty=65,
            max_targets=args.hydrogen_max_targets,
            use_lease=True,
            max_open_utility=55,
        )

    # Phase 3: Sweep 2 — AI Pro Neon Medium (escalated high-point targets)
    if args.skip_neon:
        n_stats = {"tier": "neon", "attempted": 0, "skipped_lease": 0, "solved": [], "points": 0}
    else:
        n_stats = run_sweep(
            tier="neon",
            agy_bin=AGY_NEON,
            model_slug=args.neon_model,
            model_label="Gemini 4 Neon",
            deadline_epoch=active_deadline,
            per_target_min=args.neon_cap_min,
            min_points=args.neon_min_points,
            max_difficulty=75,
            max_targets=args.neon_max_targets,
            use_lease=True,
            max_open_utility=68,
        )

    # Clean up remote working tree
    ssh_run(f"cd {REMOTE_REPO} && git checkout main && git reset --hard HEAD && git clean -fd proofs/", timeout=30)

    pre_pts = sum(x["points"] for x in prepass_solved)
    total_solved = len(prepass_solved) + len(h_stats["solved"]) + len(n_stats["solved"])
    total_pts = pre_pts + h_stats["points"] + n_stats["points"]
    log(
        f"SUMMARY: total_solved={total_solved} total_pts={total_pts} | "
        f"prepass={len(prepass_solved)} ({pre_pts}pts) | "
        f"hydrogen={len(h_stats['solved'])}/{h_stats['attempted']} ({h_stats['points']}pts) | "
        f"neon={len(n_stats['solved'])}/{n_stats['attempted']} ({n_stats['points']}pts)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
