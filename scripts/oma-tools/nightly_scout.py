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
STEPS_PER_BLOCK = 4
STMTS_PER_BLOCK = 2
OPEN_STEPS_PER_BLOCK = 1
KNOWN_PER_BLOCK = 1
KNOWN_MAX_DIFFICULTY = 65
NON_MO_STATEMENT_PREFIXES = ("arxiv-", "mse-", "oeis-")
EXCLUDED_STATEMENT_PREFIXES = ("mo-",)
TIER_NAMES = {1: "primary", 2: "fallback_mo", 3: "fallback_open_steps"}
MAX_TIER = 3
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


def non_mo_statement(row):
    """Full non-MO community statements (arxiv/mse/oeis): immediate payout, no escrow, disproof-eligible."""
    pid = str(row.get("id", ""))
    file_path = str(row.get("file", ""))
    return (row.get("kind") == "open"
            and file_path.startswith("statements/")
            and pid.startswith(NON_MO_STATEMENT_PREFIXES)
            and not pid.startswith(EXCLUDED_STATEMENT_PREFIXES))


def mo_statement(row):
    """Tier 2 fallback: unclaimed MO full statements."""
    pid = str(row.get("id", ""))
    file_path = str(row.get("file", ""))
    return row.get("kind") == "open" and file_path.startswith("statements/") and pid.startswith("mo-")


def known_root_step(row):
    """Reduction steps on proved (known) roots only — never open conjectures."""
    return row.get("kind") == "step" and row.get("root_kind") == "known"


def open_root_step(row):
    """Open-conjecture reduction steps (bounded/closer in Tier 1 slot; all in Tier 3 fallback)."""
    return row.get("kind") == "step" and row.get("root_kind") != "known"


def bounded_open_root_step(row):
    """Bounded/closer open-root step eligible for the 1/8 Tier 1 slot."""
    if not open_root_step(row):
        return False
    pid = str(row.get("id", ""))
    return pid.count(".H") >= 2 or (
        int(row.get("solved_hyps") or 0) >= 1 and int(row.get("remaining_hyps") or 99) <= 2
    )


def eligible_target(row, *, explicit=False, tier=1):
    """Tier 1: 4 proved-root steps + 2 non-MO statements + 1 bounded open-root step + 1 known; Tier 2: +MO; Tier 3: +open-root steps."""
    kind = row.get("kind")
    if tier == 2 and not explicit:
        return mo_statement(row)
    if tier == 3 and not explicit:
        return open_root_step(row)
    if kind == "open":
        return non_mo_statement(row) or (tier >= 2 and mo_statement(row))
    if kind == "known":
        return explicit or float(row.get("difficulty", 45)) <= KNOWN_MAX_DIFFICULTY
    if kind == "step":
        return known_root_step(row) or bounded_open_root_step(row) or (tier >= 3 and open_root_step(row))
    return False


def known_rank_score(row):
    """Rank known theorems by tractability (low difficulty + compactness), not points."""
    lean_len = float(row.get("lean_len") or 0)
    diff = float(row.get("difficulty") if row.get("difficulty") is not None else 45)
    tractability = max(5.0, 100.0 - min(95.0, diff))
    return round(tractability / (1.0 + lean_len / 400.0), 2)


def statement_rank_score(row):
    """Rank non-MO statements by expected progress/hour (empirical solve rate + compactness + freshness)."""
    lean_len = float(row.get("lean_len") or 0)
    pid = str(row.get("id", ""))
    # Empirical main solve rates: arxiv ~81%, oeis ~68%, mse ~55%.
    if pid.startswith("arxiv-"):
        family_mult = 1.30
    elif pid.startswith("oeis-"):
        family_mult = 1.15
    else:
        family_mult = 0.90
    age = row.get("age_hours")
    fresh_mult = 1.5 if (age is not None and age <= 24) else (1.2 if (age is not None and age <= 72) else 1.0)
    return round((100.0 * family_mult * fresh_mult) / (1.0 + lean_len / 400.0), 2)


def candidate_pool(repo, run_id=None, requested_ids=None, *, tier=1):
    explicit = requested_ids is not None
    ages = None if explicit else merged_ages(int(time.time()))
    if explicit:
        scan_kwargs = dict(
            include_reductions=True,
            kinds={"open", "known", "step"},
            max_difficulty=100,
            known_root_steps_only=(tier < 3),
        )
    elif tier == 1:
        scan_kwargs = dict(
            include_reductions=True,
            kinds={"open", "known", "step"},
            max_difficulty=KNOWN_MAX_DIFFICULTY,
            merged_ages=ages,
            exclude_prefixes=EXCLUDED_STATEMENT_PREFIXES,
            known_root_steps_only=False,
        )
    elif tier == 2:
        scan_kwargs = dict(
            include_reductions=False,
            kinds={"open"},
            max_difficulty=KNOWN_MAX_DIFFICULTY,
            merged_ages=ages,
            include_prefixes=("mo-",),
        )
    else:
        scan_kwargs = dict(
            include_reductions=True,
            kinds={"step"},
            max_difficulty=KNOWN_MAX_DIFFICULTY,
            known_root_steps_only=False,
        )
    ranked = scan_candidates(repo, tier="neon", limit=None, skip_gh=True,
                             disk_scan_limit=1024, sample_seed=run_id, requested_ids=requested_ids,
                             **scan_kwargs)
    stmts, steps, known = [], [], []
    for row in ranked:
        pid = row["id"]
        if not eligible_target(row, explicit=explicit, tier=tier) or not PROOF.fullmatch(f"proofs/{pid}.lean") or len(claim_query([pid])) > CLAIM_QUERY_LIMIT:
            continue
        if row["kind"] == "open":
            row["rank_score"] = statement_rank_score(row)
            stmts.append(row)
        elif row["kind"] == "step":
            steps.append(row)
        else:
            row["rank_score"] = known_rank_score(row)
            known.append(row)

    stmts.sort(key=lambda row: (-row["rank_score"], row.get("lean_len", 0), row["id"]))
    if tier >= 3:
        steps.sort(key=lambda row: (row.get("difficulty", 45), row.get("remaining_hyps", 9), row.get("lean_len", 0), row["id"]))
    else:
        steps.sort(key=lambda row: (row.get("difficulty", 45), row.get("remaining_hyps", 9), row.get("lean_len", 0), row["id"]))
    known.sort(key=lambda row: (-row["rank_score"], row.get("difficulty", 45), row.get("lean_len", 0), row["id"]))
    pool = steps + stmts + known
    return [
        {key: row[key] for key in ("id", "file", "kind", "points", "difficulty", "rank_score", "age_hours", "remaining_hyps", "solved_hyps", "root_id", "root_kind")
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


def _stmt_family(row):
    pid = row["id"]
    if pid.startswith("oeis-"):
        return "oeis"
    if pid.startswith("arxiv-"):
        return "arxiv"
    if pid.startswith("mse-"):
        return "mse"
    return pid.partition("-")[0]


def _order_non_mo_statements(stmts, head_limit):
    """Balance arxiv/mse (up to 3 of 5) with compact oeis (up to 2 of 5) in opening starters."""
    non_oeis = [r for r in stmts if not r["id"].startswith("oeis-")]
    oeis = [r for r in stmts if r["id"].startswith("oeis-")]
    oeis_quota = min(max(1, head_limit // 2), len(oeis)) if non_oeis else min(head_limit, len(oeis))
    non_oeis_head = min(max(0, head_limit - oeis_quota), len(non_oeis))
    oeis_head = min(head_limit - non_oeis_head, len(oeis))
    leaders = non_oeis[:non_oeis_head] + oeis[:oeis_head]
    chosen = {r["id"] for r in leaders}
    return leaders + [r for r in stmts if r["id"] not in chosen]


def order_available(pool, run_id, previous):
    """Lead with proved-root steps (4/8) + non-MO statements (2/8) + bounded open-root steps (1/8) + known (1/8)."""
    merged, stmts, steps, open_steps, known, deferred = [], [], [], [], [], []
    for row in pool:
        if row.get("age_hours", 25) <= 24 and row.get("file", "").startswith("statements/"):
            merged.append(row)
        elif row["id"] in previous:
            deferred.append(row)
        elif row.get("kind") == "step":
            if known_root_step(row):
                steps.append(row)
            else:
                open_steps.append(row)
        elif row.get("kind") == "known":
            known.append(row)
        else:
            stmts.append(row)
    rng = random.Random(run_id)
    # Allocate deterministic opening starter quotas (fill any shortfall from other lanes)
    steps_head = min(STEPS_PER_BLOCK, len(steps))
    stmts_head = min(STMTS_PER_BLOCK, len(stmts))
    open_steps_head = min(OPEN_STEPS_PER_BLOCK, len(open_steps))
    known_head = min(KNOWN_PER_BLOCK, len(known))
    shortfall = max(0, STARTER_SIZE - (steps_head + stmts_head + open_steps_head + known_head))
    for _ in range(shortfall):
        if steps_head < len(steps):
            steps_head += 1
        elif stmts_head < len(stmts):
            stmts_head += 1
        elif open_steps_head < len(open_steps):
            open_steps_head += 1
        elif known_head < len(known):
            known_head += 1
    steps = _diversify_leaders(
        steps, max(steps_head, STEPS_PER_BLOCK), 2,
        lambda r: r.get("root_id") or r["id"].rpartition(".H")[0],
    )
    open_steps = _diversify_leaders(
        open_steps, max(open_steps_head, OPEN_STEPS_PER_BLOCK), 2,
        lambda r: r.get("root_id") or r["id"].rpartition(".H")[0],
    )
    stmts = _order_non_mo_statements(stmts, stmts_head)
    known = _diversify_leaders(known, max(known_head, KNOWN_PER_BLOCK), 2, _group_key)
    for rows, head_keep in ((steps, steps_head), (stmts, stmts_head), (open_steps, open_steps_head), (known, known_head)):
        for pos in range(head_keep, min(36, len(rows) // 2), 3):
            other = rng.randrange(pos, len(rows))
            rows[pos], rows[other] = rows[other], rows[pos]
    ordered = []
    ti = si = oi = ki = 0
    while ti < len(steps) or si < len(stmts) or oi < len(open_steps) or ki < len(known):
        take_t = steps[ti:ti + STEPS_PER_BLOCK]
        ti += len(take_t)
        take_s = stmts[si:si + STMTS_PER_BLOCK]
        si += len(take_s)
        take_o = open_steps[oi:oi + OPEN_STEPS_PER_BLOCK]
        oi += len(take_o)
        take_k = known[ki:ki + KNOWN_PER_BLOCK]
        ki += len(take_k)
        ordered.extend(take_t)
        ordered.extend(take_s)
        ordered.extend(take_o)
        ordered.extend(take_k)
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


def prioritize_targets(repo, pool, requested, cleared, claims, *, tier=1):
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
        extra = candidate_pool(repo, requested_ids=missing, tier=tier)
        pool.extend(extra)
        for pid in missing - {row["id"] for row in extra}:
            reasons[pid] = "ineligible_or_missing"
    pool.sort(key=lambda row: priority.get(row["id"], len(priority)))
    return reasons


def _load_recent(previous):
    try:
        previous.update(json.loads(Path(__file__).with_name("recent.json").read_text()))
    except (OSError, ValueError, TypeError):
        pass
    return previous


def _filter_pool(repo, rows, claims, cleared_set):
    kept = []
    skipped = 0
    for row in rows:
        pid = row["id"]
        if (row.get("kind") not in (None, "open", "known", "step")
                or pid in cleared_set
                or (repo / "proofs" / f"{pid}.lean").exists()
                or (repo / ".oma" / "my_drafts" / f"{pid}.lean").exists()):
            continue
        if pid.lower() in claims:
            skipped += 1
            continue
        kept.append(row)
    return kept, skipped


def refill(repo, state_path, run_id, base, prioritize=(), tier=None):
    try:
        state = json.loads(state_path.read_text())
    except (FileNotFoundError, ValueError):
        state = {}
    initial = state.get("run_id") != run_id
    previous = set(state.get("cleared", [])) if initial else set()
    if initial:
        _load_recent(previous)
        active_tier = 1
        candidates = candidate_pool(repo, run_id, tier=active_tier)
        state = {"run_id": run_id, "base": base, "active_tier": active_tier,
                 "remaining": candidates, "next_search": 0, "cleared": []}
    if state["base"] != base:
        return {"status": "checkout_changed", "starter": [], "reserve": []}

    now = int(time.time())
    if now < state["next_search"]:
        return {"status": "cooldown", "retry_after_seconds": state["next_search"] - now,
                "starter": [], "reserve": []}

    active_tier = int(state.get("active_tier", 1))
    tier_changed = False
    if tier is not None and int(tier) > active_tier:
        active_tier = min(MAX_TIER, int(tier))
        state["active_tier"] = active_tier
        state["remaining"] = candidate_pool(repo, run_id, tier=active_tier)
        tier_changed = True
        previous = _load_recent(set(state.get("cleared", [])))

    claims = indexed_claims(now)
    cleared_set = set(state.get("cleared", []))
    pool, skipped = _filter_pool(repo, state["remaining"], claims, cleared_set)
    if initial or tier_changed:
        pool = order_available(pool, run_id, previous)

    # Auto-spill strictly to the next fallback tier when the current tier empties.
    while not pool and not prioritize and active_tier < MAX_TIER:
        active_tier += 1
        state["active_tier"] = active_tier
        fresh = candidate_pool(repo, run_id, tier=active_tier)
        pool, more_skipped = _filter_pool(repo, fresh, claims, cleared_set)
        skipped += more_skipped
        if pool:
            pool = order_available(pool, run_id, _load_recent(set(cleared_set)))

    reasons = {}
    if prioritize:
        reasons = prioritize_targets(repo, pool, prioritize, state.get("cleared", []), claims, tier=active_tier)
    if not pool:
        state["remaining"] = []
        write_state(state_path, state)
        return {"status": "exhausted", "tier": active_tier, "tier_name": TIER_NAMES.get(active_tier, "unknown"),
                "starter": [], "reserve": [], "indexed_skips": skipped,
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
        return {"status": "exhausted", "tier": active_tier, "tier_name": TIER_NAMES.get(active_tier, "unknown"),
                "starter": [], "reserve": [], "indexed_skips": skipped,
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
              "tier": active_tier,
              "tier_name": TIER_NAMES.get(active_tier, "unknown"),
              "statements_cleared": sum(row.get("kind") == "open" for row in ready),
              "known_steps_cleared": sum(row.get("kind") == "step" and row.get("root_kind") == "known" for row in ready),
              "open_steps_cleared": sum(row.get("kind") == "step" and row.get("root_kind") != "known" for row in ready),
              "known_cleared": sum(row.get("kind") == "known" for row in ready),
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
    info["step_disproofs_enabled"] = (repo / "tools" / "step-disproofs-enabled").is_file()
    return info


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--prioritize", help="Comma-separated eligible IDs to screen first")
    parser.add_argument("--tier", type=int, choices=[1, 2, 3],
                        help="Optional fallback escalation tier (2=unclaimed MO statements, 3=nested open-root steps) only after Tier 1 stalls")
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
            result = refill(repo, state_path, args.run_id, base, prioritize, tier=args.tier)
    if not args.prioritize:
        result["environment"] = environment(repo, base)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
