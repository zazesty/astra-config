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


CREDIT = re.compile(r"(?:Credit:|submitted by|formalized by)\s*@([\w.-]+)", re.I)


def coverage_rates(repo):
    """Bound cold reads and fall back to source coverage for unknown authors."""
    total, solved, authors = Counter(), Counter(), {}
    deadline = time.monotonic() + 15
    proofs = {p.stem for p in (repo / "proofs").glob("*.lean")}
    for path in (repo / "statements").glob("*.lean"):
        family = path.stem.partition("-")[0]
        total[family] += 1
        solved[family] += int(path.stem in proofs)
        if time.monotonic() >= deadline:
            continue
        try:
            with path.open(errors="replace") as stream:
                match = CREDIT.search(stream.read(2600))
        except OSError:
            continue
        if match:
            author = "@" + match[1].rstrip(".").lower()
            authors[path.stem] = author
            total[author] += 1
            solved[author] += int(path.stem in proofs)
    rates = {key: (solved[key] + 10) / (count + 20) for key, count in total.items()}
    return rates, authors


def candidate_pool(repo, run_id=None, requested_ids=None):
    ranked = scan_candidates(repo, tier="neon", limit=None, skip_gh=True,
                             disk_scan_limit=1024, sample_seed=run_id, requested_ids=requested_ids,
                             include_reductions=False, merged_ages=merged_ages(time.time()))
    rates, authors = coverage_rates(repo) if requested_ids is None else ({}, {})
    statements, known = [], []
    for row in ranked:
        pid = row["id"]
        source = row["file"]
        if not full_problem(row) or not PROOF.fullmatch(f"proofs/{pid}.lean") or len(claim_query([pid])) > CLAIM_QUERY_LIMIT:
            continue
        if source.startswith("statements/") and (repo / source).is_file():
            # Newest hour first in order_available. Use history and size as hints.
            coverage = rates.get(authors.get(pid, pid.partition("-")[0]), 0.5)
            row["rank_score"] = round(100 * coverage, 1)
            statements.append(row)
        elif row["kind"] == "known" and row["difficulty"] <= 45 and row["utility"] <= 72:
            known.append(row)

    statements.sort(key=lambda row: (-row["rank_score"], row.get("lean_len", 0)))
    pool = statements + known
    return [
        {key: row[key] for key in ("id", "file", "kind", "points", "rank_score", "age_hours")
         if row.get(key) is not None}
        for row in pool
    ]


def order_available(pool, run_id, previous):
    """Preserve the best surviving starters. Explore in the reserve only."""
    merged, fresh, known, deferred = [], [], [], []
    for row in pool:
        if row.get("age_hours", 25) <= 24 and row.get("file", "").startswith("statements/"):
            merged.append(row)
        elif row["id"] in previous:
            deferred.append(row)
        elif row.get("kind") == "known":
            known.append(row)
        else:
            fresh.append(row)
    rng = random.Random(run_id)
    # Avoid spending the whole opening window on one family or OEIS when non-OEIS targets exist.
    non_oeis = [row for row in fresh if not row["id"].lower().startswith("oeis-")]
    oeis = [row for row in fresh if row["id"].lower().startswith("oeis-")]
    leaders, seen = [], Counter()
    for bucket in (non_oeis, oeis):
        for row in bucket:
            family = row["id"].partition("-")[0]
            if seen[family] < 3:
                leaders.append(row)
                seen[family] += 1
            if len(leaders) == STARTER_SIZE:
                break
        if len(leaders) == STARTER_SIZE:
            break
    chosen = {row["id"] for row in leaders}
    fresh = leaders + [row for row in non_oeis if row["id"] not in chosen] + [row for row in oeis if row["id"] not in chosen]
    for rows in (fresh, known):
        for pos in range(STARTER_SIZE, min(36, len(rows) // 2), 3):
            other = rng.randrange(pos, len(rows))
            rows[pos], rows[other] = rows[other], rows[pos]
    ordered = []
    for i in range(max(len(known), math.ceil(len(fresh) / STARTER_SIZE))):
        ordered.extend(fresh[i * STARTER_SIZE:(i + 1) * STARTER_SIZE])
        ordered.extend(known[i:i + 1])
    # Recent additions win even over highly ranked older statements. Within
    # each hour favor untried non-OEIS targets, then preserve tractability ranking.
    merged.sort(key=lambda row: (int(row["age_hours"]), row["id"] in previous, row["id"].lower().startswith("oeis-")))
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
            if full_problem(row) and not (repo / "proofs" / f'{row["id"]}.lean').exists()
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
              "merged_24h_cleared": sum(row.get("age_hours", 25) <= 24 for row in ready),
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
