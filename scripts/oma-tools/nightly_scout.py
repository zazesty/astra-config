#!/usr/bin/env python3
"""Prepare and refill a ranked, competition-screened OMA shortlist on lean-dev."""

import argparse
import fcntl
import json
from collections import Counter
import math
import os
import random
import re
import subprocess
import time
from pathlib import Path

from scanner import scan_candidates
from submission_checks import CLAIM_QUERY_LIMIT, LookupFailed, PROOF, claim_groups, claim_query, github, pending_earliest, search_claims

MAX_SEARCHES = 6
SITE_SCREEN_LIMIT = 120
REFILL_INTERVAL = 60
ERROR_BACKOFF = 120
STARTER_SIZE = 8
KNOWN_PER_BLOCK = 6
CLOSERS_PER_BLOCK = 2
KNOWN_MAX_DIFFICULTY = 65
CLOSER_MIN_POINTS = 12
CLOSER_MAX_REMAINING = 2
CLAIMS_PATH = Path(__file__).with_name("open-claims.json")


def merged_ages(now):
    try:
        data = json.loads(Path(__file__).with_name("merged-statements.json").read_text())
        if 0 <= now - data["as_of"] <= 7200:
            return {pid: (now - ts) / 3600 for pid, ts in data["added"].items()
                    if isinstance(ts, int) and 0 <= now - ts <= 86400}
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        pass
    return {}


def indexed_claims(now):
    """An absent or stale snapshot always falls back to live screening."""
    try:
        snapshot = json.loads(CLAIMS_PATH.read_text())
        if 0 <= now - snapshot["as_of"] <= 2 * 3600 and isinstance(snapshot["claims"], dict):
            return snapshot["claims"]
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return {}


def site_pending_claims(ids, now=None):
    """Advisory exact-path screen via lefttosolve.com; fails open on outage/stale asOf."""
    try:
        return pending_earliest(ids, now=now)
    except Exception:
        return {}


def full_problem(row):
    return (row.get("kind") != "step" and not row.get("file", "").startswith("reductions/")
            and not re.search(r"\.R\d+\.H\d+(?:\.|$)", row["id"]))


def closer_step(row, *, explicit=False):
    """High-value reduction steps that close an active tree (no orphan low-point leaves)."""
    if row.get("kind") != "step":
        return False
    if int(row.get("points") or 0) < CLOSER_MIN_POINTS:
        return False
    if explicit:
        return True
    remaining = row.get("remaining_hyps")
    solved = row.get("solved_hyps")
    if remaining is None or solved is None:
        return False
    return 1 <= int(remaining) <= CLOSER_MAX_REMAINING and int(solved) >= 1


def eligible_target(row, *, explicit=False):
    """Deep known theorems (primary) plus high-value reduction closers (secondary); no open conjectures."""
    kind = row.get("kind")
    if kind == "known":
        return explicit or float(row.get("difficulty", 45)) <= KNOWN_MAX_DIFFICULTY
    if kind == "step":
        return closer_step(row, explicit=explicit)
    return False


def known_rank_score(row):
    pts = float(row.get("points") or 0)
    lean_len = float(row.get("lean_len") or 0)
    diff = float(row.get("difficulty") if row.get("difficulty") is not None else 45)
    diff_factor = 1.0 if diff <= 45 else max(0.55, 1.0 - (diff - 45) / 45.0)
    return round((pts * diff_factor) / (1.0 + lean_len / 500.0), 2)


def candidate_pool(repo, run_id=None, requested_ids=None):
    explicit = requested_ids is not None
    ranked = scan_candidates(repo, tier="neon", limit=None, skip_gh=True,
                             disk_scan_limit=1024, sample_seed=run_id, requested_ids=requested_ids,
                             include_reductions=True, kinds={"known", "step"},
                             max_difficulty=KNOWN_MAX_DIFFICULTY if not explicit else 100)
    known, closers = [], []
    for row in ranked:
        pid = row["id"]
        if not eligible_target(row, explicit=explicit) or not PROOF.fullmatch(f"proofs/{pid}.lean") or len(claim_query([pid])) > CLAIM_QUERY_LIMIT:
            continue
        if row["kind"] == "known":
            row["rank_score"] = known_rank_score(row)
            known.append(row)
        else:
            closers.append(row)

    known.sort(key=lambda row: (-row["rank_score"], row.get("difficulty", 45), row.get("lean_len", 0), row["id"]))
    closers.sort(key=lambda row: (row.get("remaining_hyps", 9), -row.get("points", 0), row.get("lean_len", 0), row["id"]))
    pool = known + closers
    return [
        {key: row[key] for key in ("id", "file", "kind", "points", "difficulty", "rank_score", "remaining_hyps", "solved_hyps")
         if row.get(key) is not None}
        for row in pool
    ]


def _diversify_leaders(rows, limit, max_per_group, group_fn):
    leaders, seen = [], Counter()
    for row in rows:
        grp = group_fn(row)
        if seen[grp] < max_per_group:
            leaders.append(row)
            seen[grp] += 1
        if len(leaders) == limit:
            break
    chosen = {row["id"] for row in leaders}
    return leaders + [row for row in rows if row["id"] not in chosen]


def _group_key(row):
    pid = row["id"]
    if "." in pid:
        return pid.partition(".")[0]
    return pid.partition("-")[0]


def order_available(pool, run_id, previous):
    """Lead with deep known theorems (6/8) + near-complete reduction closers (2/8); explore in reserve."""
    merged, known, closers, deferred = [], [], [], []
    for row in pool:
        if row.get("age_hours", 25) <= 24 and row.get("file", "").startswith("statements/"):
            merged.append(row)
        elif row["id"] in previous:
            deferred.append(row)
        elif row.get("kind") == "step":
            closers.append(row)
        else:
            known.append(row)
    rng = random.Random(run_id)
    known_head = STARTER_SIZE - min(CLOSERS_PER_BLOCK, len(closers))
    closer_head = min(CLOSERS_PER_BLOCK, len(closers))
    known = _diversify_leaders(known, known_head, 2, _group_key)
    closers = _diversify_leaders(closers, closer_head, 1, lambda r: r["id"].rpartition(".H")[0])
    for rows, head_keep in ((known, known_head), (closers, closer_head)):
        for pos in range(head_keep, min(36, len(rows) // 2), 3):
            other = rng.randrange(pos, len(rows))
            rows[pos], rows[other] = rows[other], rows[pos]
    ordered = []
    ki = ci = 0
    while ki < len(known) or ci < len(closers):
        take_k = known[ki:ki + KNOWN_PER_BLOCK]
        ki += len(take_k)
        take_c = closers[ci:ci + CLOSERS_PER_BLOCK]
        ci += len(take_c)
        ordered.extend(take_k)
        ordered.extend(take_c)
    merged.sort(key=lambda row: (int(row["age_hours"]), row["id"] in previous))
    return merged + ordered + deferred


def screen_next(pool, read):
    """Return only resolved groups. Keep an unresolved group for a later refill."""
    searches = 0
    screened = 0
    candidates = []
    error = None

    def bounded_read(path):
        nonlocal searches
        if searches >= MAX_SEARCHES:
            raise LookupFailed("scout search budget reached")
        searches += 1
        return read(path)

    for group in claim_groups(row["id"] for row in pool):
        if searches >= MAX_SEARCHES:
            break
        try:
            claims = search_claims(group, bounded_read)
        except LookupFailed as exc:
            error = str(exc)
            if exc.status:
                error += f" (HTTP {exc.status})"
            break
        rows = pool[screened:screened + len(group)]
        candidates.extend(row for row in rows if row["id"] not in claims)
        screened += len(group)
    return candidates, screened, searches, error


def write_state(path, state):
    staging = path.with_suffix(".tmp")
    staging.write_text(json.dumps(state) + "\n")
    staging.replace(path)


def prioritize_targets(repo, pool, requested, cleared, claims):
    """Screen eligible nominations even when they missed the bounded disk sample."""
    reasons = {}
    priority = {}
    for pid in requested:
        path = f"proofs/{pid}.lean"
        if not PROOF.fullmatch(path) or len(claim_query([pid])) > CLAIM_QUERY_LIMIT:
            reasons[pid] = "invalid_id"
        elif (repo / path).exists():
            reasons[pid] = "already_on_main"
        elif (repo / ".oma/my_drafts" / f"{pid}.lean").exists():
            reasons[pid] = "saved_draft"
        elif pid.lower() in claims:
            reasons[pid] = "indexed_claim"
        elif pid in cleared:
            reasons[pid] = "already_cleared"
        else:
            priority.setdefault(pid, len(priority))
    missing = priority.keys() - {row["id"] for row in pool}
    if missing:
        extra = candidate_pool(repo, requested_ids=missing)
        pool.extend(extra)
        for pid in missing - {row["id"] for row in extra}:
            reasons[pid] = "ineligible_or_missing"
    pool.sort(key=lambda row: priority.get(row["id"], len(priority)))
    return reasons


def refill(repo, state_path, run_id, base, prioritize=()):
    try:
        state = json.loads(state_path.read_text())
    except (FileNotFoundError, ValueError):
        state = {}
    initial = state.get("run_id") != run_id
    if initial:
        previous = set(state.get("cleared", []))
        try:
            previous.update(json.loads(Path(__file__).with_name("recent.json").read_text()))
        except (OSError, ValueError, TypeError):
            pass
        candidates = candidate_pool(repo, run_id)
        state = {"run_id": run_id, "base": base, "remaining": candidates, "next_search": 0, "cleared": []}
    if state["base"] != base:
        return {"status": "checkout_changed", "starter": [], "reserve": []}

    now = int(time.time())
    if now < state["next_search"]:
        return {"status": "cooldown", "retry_after_seconds": state["next_search"] - now,
                "starter": [], "reserve": []}

    pool = [row for row in state["remaining"]
            if (row.get("kind") in (None, "known", "step"))
            and not (repo / "proofs" / f'{row["id"]}.lean').exists()
            and not (repo / ".oma" / "my_drafts" / f'{row["id"]}.lean').exists()]
    claims = indexed_claims(now)
    before = len(pool)
    pool = [row for row in pool if row["id"].lower() not in claims]
    skipped = before - len(pool)
    if initial:
        pool = order_available(pool, run_id, previous)
    reasons = {}
    if prioritize:
        reasons = prioritize_targets(repo, pool, prioritize, state.get("cleared", []), claims)
    if not pool:
        return {"status": "exhausted", "starter": [], "reserve": [], "indexed_skips": skipped,
                "site_skips": 0, "priority_skips": reasons}

    site_hits = site_pending_claims([row["id"] for row in pool[:SITE_SCREEN_LIMIT]], now=now)
    site_skips = 0
    if site_hits:
        kept = []
        for row in pool:
            if row["id"] in site_hits:
                site_skips += 1
                if row["id"] in prioritize:
                    reasons[row["id"]] = "competing_pr"
            else:
                kept.append(row)
        pool = kept
    if not pool:
        state["remaining"] = []
        write_state(state_path, state)
        return {"status": "exhausted", "starter": [], "reserve": [], "indexed_skips": skipped,
                "site_skips": site_skips, "priority_skips": reasons}

    # Persist cooldown before network I/O, including when an outer timeout interrupts us.
    state["next_search"] = now + REFILL_INTERVAL
    state["remaining"] = pool
    write_state(state_path, state)
    try:
        token = subprocess.check_output(["gh", "auth", "token"], text=True,
                                        stderr=subprocess.DEVNULL, timeout=5).strip()
    except (OSError, subprocess.SubprocessError):
        token = ""
    if token:
        ready, screened, searches, error = screen_next(
            pool, lambda path: github("GET", path, token, timeout=5)
        )
    else:
        ready, screened, searches, error = [], 0, 0, "GitHub authentication unavailable"

    state["remaining"] = pool[screened:]
    state.setdefault("cleared", []).extend(row["id"] for row in ready)
    for row in pool[:screened]:
        if row["id"] in prioritize and row not in ready:
            reasons[row["id"]] = "competing_pr"
    if error:
        state["next_search"] = int(time.time()) + ERROR_BACKOFF
    write_state(state_path, state)
    result = {"status": "partial" if error and screened else "unavailable" if error else "ok",
              "known_cleared": sum(row.get("kind") == "known" for row in ready),
              "closers_cleared": sum(row.get("kind") == "step" for row in ready),
              "starter": ready[:STARTER_SIZE], "reserve": ready[STARTER_SIZE:],
              "indexed_skips": skipped, "site_skips": site_skips, "priority_skips": reasons,
              "searches": searches, "screened": screened,
              "remaining": len(state["remaining"])}
    if error:
        result["error"] = error
        result["retry_after_seconds"] = ERROR_BACKOFF
    return result


def environment(repo, base):
    """Read pinned versions and check helper availability during existing preflight."""
    fc = Path(os.environ.get("OMA_FC") or repo / ".oma/formal-conjectures")
    info = {"checkout": base[:12], "lean": "unknown", "mathlib": "unknown"}
    try:
        lean = (fc / "lean-toolchain").read_text().strip()
        if re.fullmatch(r"[A-Za-z0-9_.:/+-]{1,80}", lean):
            info["lean"] = lean
    except OSError:
        pass
    try:
        packages = json.loads((fc / "lake-manifest.json").read_text())["packages"]
        for package in packages:
            if package.get("name") == "mathlib" and re.fullmatch(r"[0-9a-f]{7,64}", str(package.get("rev"))):
                info["mathlib"] = package["rev"][:12]
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    tools = Path.home() / "oma-kaizen/tools"
    paths = [tools / "check_batch.sh", tools / "rank_local_veins.py",
             Path(__file__).with_name("batch_submit.py"), Path(__file__).with_name("nightly_scout.py")]
    info["present"] = [path.name for path in paths if path.is_file()]
    return info


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--prioritize", help="Comma-separated eligible IDs to screen first")
    args = parser.parse_args()
    repo = Path.cwd()
    branch = subprocess.check_output(["git", "symbolic-ref", "--quiet", "HEAD"],
                                     cwd=repo, text=True, timeout=5).strip()
    if branch != "refs/heads/main":
        parser.error("refill from main")
    base, git_dir = subprocess.check_output(
        ["git", "rev-parse", "HEAD", "--absolute-git-dir"], cwd=repo, text=True, timeout=5
    ).splitlines()
    state_path = Path(git_dir) / "oma-nightly-scout.json"
    with state_path.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            result = {"status": "busy", "starter": [], "reserve": []}
        else:
            prioritize = args.prioritize.split(",") if args.prioritize else ()
            result = refill(repo, state_path, args.run_id, base, prioritize)
    if not args.prioritize:
        result["environment"] = environment(repo, base)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
