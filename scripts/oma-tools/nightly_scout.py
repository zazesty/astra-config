#!/usr/bin/env python3
"""Prepare and refill a ranked, competition-screened OMA shortlist on lean-dev."""

import argparse
import fcntl
import json
from collections import Counter
import math
import random
import re
import subprocess
import time
from pathlib import Path

from scanner import scan_candidates
from submission_checks import CLAIM_QUERY_LIMIT, LookupFailed, PROOF, claim_groups, claim_query, github, search_claims

MAX_SEARCHES = 6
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


def full_problem(row):
    return (row.get("kind") != "step" and not row.get("file", "").startswith("reductions/")
            and not re.search(r"\.R\d+\.H\d+(?:\.|$)", row["id"]))


CREDIT = re.compile(r"(?:Credit:|submitted by|formalized by)\s*@([\w.-]+)", re.I)


def theorem_weights(counts, sizes, targets):
    """Smoothed relative frequencies of Lean terms in proved vs open statements."""
    if min(sizes) < 100:
        return {}
    weights = {term: math.log((counts[1][term] / sizes[1] + .001) /
                              (counts[0][term] / sizes[0] + .001))
               for term in counts[0].keys() | counts[1].keys()}
    result = {}
    for pid, terms in targets.items():
        score = sum(weights.get(term, 0) for term in sorted(terms)) / math.sqrt(max(4, len(terms)))
        result[pid] = math.exp(max(-2, min(2, score * .65)))
    return result


def coverage_rates(repo):
    """Bound cold reads and fall back to source coverage for unknown authors."""
    total, solved, authors = Counter(), Counter(), {}
    counts, sizes, targets = [Counter(), Counter()], [0, 0], {}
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
                text = stream.read(6000)
                match = CREDIT.search(text[:2600])
        except OSError:
            continue
        _, marker, main = text.partition("theorem main")
        if marker:
            terms = set(re.findall(r"[A-Za-z]{2,}|[∀∃ℕℤℚℝℂ∑∏∪∩↔∧∨≤≥=≠→∣]|\d+", main.partition(":= by")[0]))
            proved = int(path.stem in proofs)
            counts[proved].update(terms)
            sizes[proved] += 1
            if not proved:
                targets[path.stem] = terms
        if match:
            author = "@" + match[1].rstrip(".").lower()
            authors[path.stem] = author
            total[author] += 1
            solved[author] += int(path.stem in proofs)
    rates = {key: (solved[key] + 10) / (count + 20) for key, count in total.items()}
    return rates, authors, theorem_weights(counts, sizes, targets)


def candidate_pool(repo, run_id=None, requested_ids=None):
    ranked = scan_candidates(repo, tier="neon", limit=None, skip_gh=True,
                             disk_scan_limit=1024, sample_seed=run_id, requested_ids=requested_ids,
                             include_reductions=False, merged_ages=merged_ages(time.time()))
    rates, authors, form = coverage_rates(repo) if requested_ids is None else ({}, {}, {})
    statements, known = [], []
    for row in ranked:
        pid = row["id"]
        source = row["file"]
        if not full_problem(row) or not PROOF.fullmatch(f"proofs/{pid}.lean") or len(claim_query([pid])) > CLAIM_QUERY_LIMIT:
            continue
        if source.startswith("statements/") and (repo / source).is_file():
            # Retain freshness and length discounts, remove point weighting.
            coverage = rates.get(authors.get(pid, pid.partition("-")[0]), 0.5)
            difficulty = max(1, row.get("difficulty", 45))
            row["rank_score"] = round(100 * coverage * form.get(pid, 1) * row["rank_score"] /
                                      max(1, row["points"]) * 45 / difficulty, 3)
            statements.append(row)
        elif row["kind"] == "known" and row["difficulty"] <= 45 and row["utility"] <= 72:
            known.append(row)

    statements.sort(key=lambda row: -row["rank_score"])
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
    # Avoid spending the whole opening window on one family of similar problems.
    leaders, seen = [], Counter()
    for row in fresh:
        family = row["id"].partition("-")[0]
        if seen[family] < 3:
            leaders.append(row)
        seen[family] += 1
        if len(leaders) == STARTER_SIZE:
            break
    chosen = {row["id"] for row in leaders}
    fresh = leaders + [row for row in fresh if row["id"] not in chosen]
    for rows in (fresh, known):
        for pos in range(STARTER_SIZE, min(36, len(rows) // 2), 3):
            other = rng.randrange(pos, len(rows))
            rows[pos], rows[other] = rows[other], rows[pos]
    ordered = []
    for i in range(max(len(known), math.ceil(len(fresh) / STARTER_SIZE))):
        ordered.extend(fresh[i * STARTER_SIZE:(i + 1) * STARTER_SIZE])
        ordered.extend(known[i:i + 1])
    # Recent additions win even over highly ranked older statements. Within
    # each hour favor untried targets, then preserve the tractability ranking.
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
                "priority_skips": reasons}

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
              "indexed_skips": skipped, "priority_skips": reasons, "searches": searches, "screened": screened,
              "remaining": len(state["remaining"])}
    if error:
        result["error"] = error
        result["retry_after_seconds"] = ERROR_BACKOFF
    return result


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
    print(json.dumps(result))


if __name__ == "__main__":
    main()
