#!/usr/bin/env python3
"""Deterministic score-weighted scanner for lefttosolve2/open-math-agents.

Runs inside ~/open-math-agents on lean-dev (or any OMA checkout). Loads:
  - data/catalog.json (formal-conjectures provable targets)
  - data/statements.json + data/extra*.json[.gz] (community-formalized targets)
  - data/utility.json (curated utility scores for Scoring v2)
  - data/status_overrides.json (skip already-solved)
  - data/placeholders.json (skip non-auto-accepted placeholder targets)
  - open PRs via `gh pr list` (skip problems with active PRs)
  - .oma/my_drafts/attempt_cache.json (skip recent failures per tier)

Outputs a JSON list of ranked candidates to stdout.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import random
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from scoring import points_v2, tractability_rank, utility_of

UPSTREAM_REPO = "lefttosolve2/open-math-agents"
PROOF_PATH_RE = re.compile(r"^proofs/(.+)\.lean$")
REDUCTION_FILE_RE = re.compile(r"^(.+)\.R(\d{1,2})$")
STEP_SUFFIX_RE = re.compile(r"\.R\d{1,2}\.H[1-4]$")
HYPOTHESIS_RE = re.compile(
    r"^def\s+H([1-4])\s*:\s*Prop\s*:=\s*(.*?)(?=^\s*(?:def|theorem|lemma|end|namespace|open|section|variable|@\[)\b|\Z)",
    re.S | re.M,
)


def root_problem_id(pid: str) -> str:
    """Strip any .R<n>[.H<k>] suffixes to recover the root catalogue/statement ID."""
    cur = pid
    m = REDUCTION_FILE_RE.match(cur)
    if m:
        cur = m.group(1)
    while True:
        nxt = STEP_SUFFIX_RE.sub("", cur)
        if nxt == cur:
            return cur
        cur = nxt


def build_closed_ids(
    reductions_dir: Path,
    existing_proofs: set[str],
    solved_overrides: set[str],
) -> set[str]:
    """Return all IDs proved directly on main or closed by a complete reduction subtree."""
    closed = set(existing_proofs) | set(solved_overrides)
    if not reductions_dir.exists():
        return closed
    red_files = list(reductions_dir.glob("*.lean"))
    if not red_files:
        return closed
    by_rid: list[tuple[str, str, Path]] = []
    for path in red_files:
        rid = path.stem
        m = REDUCTION_FILE_RE.match(rid)
        if m:
            by_rid.append((rid, m.group(1), path))
    hyps_cache: dict[str, list[str]] = {}
    small_repo = len(by_rid) <= 200
    changed = True
    while changed:
        changed = False
        for rid, parent_id, path in by_rid:
            if parent_id in closed:
                continue
            if not small_repo and not (f"{rid}.H1" in closed and f"{rid}.H2" in closed):
                continue
            step_ids = hyps_cache.get(rid)
            if step_ids is None:
                try:
                    code = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    step_ids = []
                else:
                    step_ids = [f"{rid}.H{int(hm.group(1))}" for hm in HYPOTHESIS_RE.finditer(code)]
                hyps_cache[rid] = step_ids
            if step_ids and all(sid in closed for sid in step_ids):
                closed.add(parent_id)
                changed = True
    return closed


def _san_reduction(rid: str) -> str:
    return "R_" + re.sub(r"[^A-Za-z0-9]", "_", rid)


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return json.load(f)
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def fetch_open_pr_ids(repo: str = UPSTREAM_REPO) -> set[str]:
    """Fetch problem IDs that already have an open PR upstream."""
    ids: set[str] = set()
    try:
        proc = subprocess.run(
            [
                "gh", "pr", "list",
                "--repo", repo,
                "--state", "open",
                "--limit", "500",
                "--json", "title,files",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return ids
        prs = json.loads(proc.stdout)
        for pr in prs:
            for f in pr.get("files") or []:
                m = PROOF_PATH_RE.match(str(f.get("path", "")))
                if m:
                    ids.add(m.group(1))
            # Also scan title for exact problem IDs in case files list was truncated
            title = str(pr.get("title", ""))
            for token in re.findall(r"[A-Za-z0-9_.-]{4,}", title):
                if "." in token or "-" in token:
                    ids.add(token)
    except Exception:
        pass
    return ids


def fetch_recent_statement_ages(repo_root: Path, max_commits: int = 150, *, include_reductions=False) -> dict[str, float]:
    """Return age in hours for recent candidate files in the checkout."""
    ages: dict[str, float] = {}
    paths = ("statements/", "reductions/") if include_reductions else ("statements/",)
    try:
        proc = subprocess.run(
            [
                "git", "log", f"-n{max_commits}",
                # A shallow boundary appears to add every file in the tree.
                # Only trust additions with a visible parent to compare against.
                "--min-parents=1",
                "--diff-filter=A",
                "--name-only",
                "--pretty=format:@TS@%ct",
                "--", *paths,
            ],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0:
            return ages
        now = time.time()
        cur_ts: float | None = None
        for line in (proc.stdout or "").splitlines():
            s = line.strip()
            if not s:
                continue
            if s.startswith("@TS@"):
                try:
                    cur_ts = float(s[4:])
                except ValueError:
                    cur_ts = None
            elif cur_ts is not None and s.startswith(paths) and s.endswith(".lean"):
                pid = Path(s).stem
                if pid not in ages:
                    ages[pid] = max(0.0, (now - cur_ts) / 3600.0)
    except Exception:
        pass
    return ages
def load_attempt_cache(cache_path: Path) -> dict[str, Any]:
    data = _load_json(cache_path, {})
    return data if isinstance(data, dict) else {}


def is_cached_skip(
    pid: str,
    tier: str,
    cache: dict[str, Any],
    now_ts: float,
    cooldown_days: int = 21,
) -> bool:
    entry = cache.get(pid)
    if not isinstance(entry, dict):
        return False
    status = entry.get("status")
    if status == "solved":
        return True
    tiers = entry.get("failed_tiers") or {}
    if not isinstance(tiers, dict):
        return False
    cooldown_sec = cooldown_days * 86400
    # Dead-end problems (ZFC-independent, genuinely open conjectures, missing Mathlib infra)
    # are skipped by ALL tiers during cooldown so Neon never re-runs Hydrogen's dead ends.
    dead_ts = tiers.get("dead_end")
    if isinstance(dead_ts, (int, float)) and (now_ts - dead_ts) < cooldown_sec:
        return True
    # If this exact tier failed recently, skip
    ts = tiers.get(tier)
    if isinstance(ts, (int, float)) and (now_ts - ts) < cooldown_sec:
        return True
    # If neon already failed recently, don't bother retrying on hydrogen or prepass
    neon_ts = tiers.get("neon")
    if tier in ("hydrogen", "prepass") and isinstance(neon_ts, (int, float)) and (now_ts - neon_ts) < cooldown_sec:
        return True
    return False


def disk_sample(files, recent_ages, limit, seed):
    """Keep recent files first and give older files a chance on each run."""
    files.sort(key=lambda path: (recent_ages.get(path.stem, float("inf")), path.name))
    if seed is None or len(files) <= limit or limit < 3:
        return files[:limit]
    recent_count = limit - limit // 3
    return files[:recent_count] + random.Random(seed).sample(files[recent_count:], limit - recent_count)


def scan_candidates(
    repo_root: Path,
    tier: str = "hydrogen",
    limit: int | None = 30,
    min_points: int = 1,
    max_difficulty: int = 75,
    max_lean_bytes: int = 2500,
    max_open_utility: int = 100,
    kinds: set[str] | None = None,
    skip_gh: bool = False,
    cache_path: Path | None = None,
    cooldown_days: int = 21,
    include_fc_open: bool = False,
    disk_scan_limit: int | None = None,
    sample_seed: int | None = None,
    include_reductions: bool = True,
    requested_ids: set[str] | None = None,
    merged_ages: dict[str, float] | None = None,
    exclude_prefixes: tuple[str, ...] = (),
    include_prefixes: tuple[str, ...] = (),
    known_root_steps_only: bool = False,
) -> list[dict[str, Any]]:
    data_dir = repo_root / "data"
    proofs_dir = repo_root / "proofs"
    drafts_dir = repo_root / ".oma" / "my_drafts"

    curated = _load_json(data_dir / "utility.json", {})
    overrides = _load_json(data_dir / "status_overrides.json", {})
    placeholders = _load_json(data_dir / "placeholders.json", {})

    solved_overrides: set[str] = set()
    if isinstance(overrides, dict):
        for k, v in overrides.items():
            if isinstance(v, dict) and v.get("status") == "solved":
                solved_overrides.add(k)
    elif isinstance(overrides, list):
        for item in overrides:
            if isinstance(item, dict) and item.get("status") == "solved" and item.get("id"):
                solved_overrides.add(str(item["id"]))

    placeholder_ids = set(placeholders.keys()) if isinstance(placeholders, dict) else set()
    existing_proofs = {p.stem for p in proofs_dir.glob("*.lean")} if proofs_dir.exists() else set()
    existing_drafts = {p.stem for p in drafts_dir.glob("*.lean")} if drafts_dir.exists() else set()
    reductions_dir = repo_root / "reductions"
    closed_ids = build_closed_ids(reductions_dir, existing_proofs, solved_overrides)
    open_pr_ids = set() if skip_gh else fetch_open_pr_ids()

    cache = load_attempt_cache(cache_path or (drafts_dir / "attempt_cache.json"))
    if requested_ids is not None:
        recent_ages = {}
    elif disk_scan_limit is None:
        recent_ages = fetch_recent_statement_ages(repo_root)
    else:
        recent_ages = fetch_recent_statement_ages(repo_root, max_commits=24, include_reductions=include_reductions)
    for pid, age in (merged_ages or {}).items():
        recent_ages[pid] = min(age, recent_ages.get(pid, age))
    now_ts = time.time()

    # Collect extra metadata for community-formalized statements
    extra_meta: dict[str, dict[str, Any]] = {}
    for fname in ("extra.json", "extra2.json", "extra3.json.gz"):
        raw = _load_json(data_dir / fname, {})
        probs = raw.get("problems", []) if isinstance(raw, dict) else []
        for p in probs:
            if isinstance(p, dict) and p.get("id"):
                extra_meta[str(p["id"])] = p

    raw_items: dict[str, dict[str, Any]] = {}

    # 1) formal-conjectures catalog
    catalog = _load_json(data_dir / "catalog.json", {})
    for p in catalog.get("problems", []) if isinstance(catalog, dict) else []:
        if not isinstance(p, dict) or not p.get("id"):
            continue
        if p.get("kind") == "unformalized":
            continue
        raw_items[str(p["id"])] = p

    # 2) community-formalized statements
    statements = _load_json(data_dir / "statements.json", {})
    if isinstance(statements, dict):
        for pid, st in statements.items():
            if pid in raw_items or not isinstance(st, dict):
                continue
            meta = dict(extra_meta.get(pid, {}))
            meta["id"] = pid
            meta["kind"] = "open"
            meta["decl"] = st.get("decl", "")
            meta["module"] = st.get("module", "")
            meta["lean"] = st.get("lean", "")
            meta["file"] = st.get("file", f"statements/{pid}.lean")
            if "difficulty" not in meta or meta["difficulty"] is None:
                meta["difficulty"] = 45
            raw_items[pid] = meta

    # 2b) freshly merged statements/*.lean on disk not yet indexed in data/statements.json
    statements_dir = repo_root / "statements"
    if statements_dir.exists():
        new_files = [p for p in statements_dir.glob("*.lean")
                     if p.stem not in raw_items and p.stem not in closed_ids and p.stem not in existing_drafts
                     and (requested_ids is not None or (
                         (not exclude_prefixes or not p.stem.startswith(exclude_prefixes))
                         and (not include_prefixes or p.stem.startswith(include_prefixes))
                     ))]
        if requested_ids is not None:
            new_files = [path for path in new_files if path.stem in requested_ids]
        elif disk_scan_limit is not None:
            if merged_ages is not None:
                fresh = [p for p in new_files if recent_ages.get(p.stem, 25) <= 24]
                older = [p for p in new_files if recent_ages.get(p.stem, 25) > 24]
                new_files = fresh + disk_sample(older, recent_ages, max(0, disk_scan_limit - len(fresh)), sample_seed)
            else:
                new_files = disk_sample(new_files, recent_ages, disk_scan_limit, sample_seed)
        for sfile in new_files:
            pid = sfile.stem
            ssan = "S_" + re.sub(r"[^A-Za-z0-9]", "_", pid)
            meta = dict(extra_meta.get(pid, {}))
            meta["id"] = pid
            meta["kind"] = "open"
            meta["decl"] = f"OMA.{ssan}.main"
            meta["module"] = f"OMAStatements.{ssan}"
            try:
                content = sfile.read_text(encoding="utf-8", errors="replace")
                # Measure the theorem body, not its prose header.
                main = re.search(r"(?m)^theorem\s+main\b", content)
                if main:
                    content = content[main.start():]
                meta["lean"] = content[:4000]
            except OSError:
                meta["lean"] = ""
            meta["file"] = f"statements/{pid}.lean"
            if "difficulty" not in meta or meta["difficulty"] is None:
                meta["difficulty"] = 45
            raw_items[pid] = meta

    # 3) open reduction steps (reductions/<parent>.R<n>.lean -> <parent>.R<n>.H<k>)
    known_ids = {pid for pid, item in raw_items.items() if item.get("kind") == "known"}
    if include_reductions and reductions_dir.exists():
        reduction_files = list(reductions_dir.glob("*.lean"))
        if known_root_steps_only:
            reduction_files = [
                path for path in reduction_files
                if root_problem_id(path.stem) in known_ids
            ]
        if requested_ids is not None:
            wanted = {pid.rpartition(".H")[0] for pid in requested_ids}
            reduction_files = [path for path in reduction_files if path.stem in wanted]
        elif disk_scan_limit is None:
            reduction_files.sort()
        else:
            # Always keep known-root and partially-proved reduction trees ahead of random sampling.
            priority = [
                path for path in reduction_files
                if root_problem_id(path.stem) in known_ids
                or any(f"{path.stem}.H{k}" in closed_ids for k in (1, 2, 3, 4))
            ]
            priority_set = set(priority)
            others = [path for path in reduction_files if path not in priority_set]
            priority.sort()
            reduction_files = priority + disk_sample(others, recent_ages, max(0, disk_scan_limit - len(priority)), sample_seed)
        for rfile in reduction_files:
            rid = rfile.stem
            m = REDUCTION_FILE_RE.match(rid)
            if not m:
                continue
            parent_id = m.group(1)
            root_id = root_problem_id(parent_id)
            # Skip steps of already-closed parents or roots
            if parent_id in closed_ids or root_id in closed_ids:
                continue
            try:
                code = rfile.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            root_meta = raw_items.get(root_id) or extra_meta.get(root_id) or {}
            root_kind = str(root_meta.get("kind", "open")) if root_meta else "open"
            if known_root_steps_only and root_kind != "known":
                continue
            parent_meta = raw_items.get(parent_id) or root_meta
            parent_diff = float(parent_meta.get("difficulty") if parent_meta.get("difficulty") is not None else 55)
            # A reduction step is typically easier than its parent conjecture
            step_diff = max(20, int(round(parent_diff * 0.8)))
            mod_name = "OMAReductions." + _san_reduction(rid)
            ns_name = "OMA." + _san_reduction(rid)
            hyps = list(HYPOTHESIS_RE.finditer(code))
            num_hyps = max(1, len(hyps))
            step_ids = [f"{rid}.H{int(hm.group(1))}" for hm in hyps]
            solved_hyps = sum(1 for sid in step_ids if sid in closed_ids)
            remaining_hyps = max(0, len(step_ids) - solved_hyps)
            for hm in hyps:
                k = int(hm.group(1))
                body = hm.group(2).strip()
                step_id = f"{rid}.H{k}"
                if step_id in raw_items or step_id in closed_ids:
                    continue
                step_meta = dict(parent_meta)
                step_meta["id"] = step_id
                step_meta["parent_id"] = parent_id
                step_meta["root_id"] = root_id
                step_meta["root_kind"] = root_kind
                step_meta["num_hyps"] = num_hyps
                step_meta["solved_hyps"] = solved_hyps
                step_meta["remaining_hyps"] = remaining_hyps
                step_meta["kind"] = "step"
                step_meta["difficulty"] = step_diff
                step_meta["decl"] = f"{ns_name}.H{k}"
                step_meta["lean_target"] = f"{ns_name}.H{k}"
                step_meta["module"] = mod_name
                step_meta["lean"] = f"def H{k} : Prop := {body}"
                step_meta["file"] = f"reductions/{rid}.lean"
                step_meta["title"] = f"Step H{k} of {rid}"
                raw_items[step_id] = step_meta

    candidates: list[dict[str, Any]] = []
    for pid, p in raw_items.items():
        if requested_ids is not None and pid not in requested_ids:
            continue
        if pid in closed_ids or pid in existing_drafts:
            continue
        if pid in placeholder_ids or pid in open_pr_ids:
            continue
        if exclude_prefixes and requested_ids is None and pid.startswith(exclude_prefixes):
            continue
        if include_prefixes and requested_ids is None and not pid.startswith(include_prefixes):
            continue
        if is_cached_skip(pid, tier, cache, now_ts, cooldown_days=cooldown_days):
            continue

        kind = str(p.get("kind", "open"))
        if kinds and kind not in kinds:
            continue
        if kind == "unformalized":
            continue

        diff = float(p.get("difficulty") if p.get("difficulty") is not None else 45)
        if diff > max_difficulty:
            continue

        lean_text = str(p.get("lean", "") or "")
        lean_len = len(lean_text.encode("utf-8"))
        if max_lean_bytes > 0 and lean_len > max_lean_bytes:
            continue

        decl = str(p.get("decl", "") or "")
        module = str(p.get("module", "") or "")
        if not decl or not module:
            continue

        # Steps inherit utility/points from their parent (falling back to root problem)
        score_target = p
        if kind == "step":
            parent_obj = raw_items.get(str(p.get("parent_id", "")))
            root_obj = raw_items.get(str(p.get("root_id", "")))
            if parent_obj and parent_obj.get("kind") != "step":
                score_target = parent_obj
            elif root_obj:
                score_target = root_obj
        u = utility_of(score_target, curated)
        # Skip famous unsolved conjectures (Goldbach, Collatz, prize problems,
        # Wikipedia/OPG/Erdos open conjectures) across both tiers so sweeps focus
        # on newly merged statements/*, proved-root reduction steps, and known results.
        if kind in ("open", "step") and u > max_open_utility:
            continue
        known_root_step = kind == "step" and p.get("root_kind") == "known"
        nested_step = kind == "step" and tier == "neon" and pid.count(".H") >= 2
        closer = kind == "step" and tier == "neon" and int(p.get("solved_hyps") or 0) >= 1 and int(p.get("remaining_hyps") or 99) <= 2
        if tier != "prepass" and kind in ("open", "step") and not known_root_step and not nested_step and not closer and (
            p.get("prize")
            or pid.startswith(("wp-", "wpc-", "opg-", "Erdos", "erdos-"))
            or str(p.get("source", "")).lower() in ("wikipedia", "open problem garden", "millennium prize")
        ):
            continue
        if tier in ("prepass", "hydrogen") and kind == "known" and u > 72:
            continue
        pts = points_v2(score_target, curated)
        if kind == "step":
            # Scale down by depth for nested steps so scores reflect actual step share.
            depth = max(1, pid.count(".H"))
            denom = (int(p.get("num_hyps") or 2) + 1) * (2 ** (depth - 1))
            pts = max(1, int(round(pts / denom)))
        if pts < min_points:
            continue

        file_path = str(p.get("file", ""))
        is_statement = file_path.startswith("statements/") and pid.startswith(("arxiv-", "mse-", "mo-", "oeis-"))
        # Exclude formal-conjectures open research conjectures (Ryser, Reed, Pudlak,
        # BurningNumber, Erdős, etc.) from unattended sweeps unless explicitly requested.
        # Keep community statements/*, known theorems, and reduction steps.
        if kind == "open" and not is_statement and not include_fc_open and tier != "prepass":
            continue
        lean_target = str(p.get("lean_target") or f"type_of% @{decl}")
        rscore = tractability_rank(pts, diff, lean_len, kind, tier=tier, is_statement=is_statement)
        age_hours = recent_ages.get(pid)
        if is_statement and age_hours is not None:
            # Strongly prioritize newly merged statements before other fleets sweep them
            if age_hours <= 24.0:
                rscore *= 2.5
            elif age_hours <= 72.0:
                rscore *= 1.8
            elif age_hours <= 168.0:
                rscore *= 1.3
        # Boost targets explicitly escalated by Hydrogen to Neon
        escalated = False
        cache_entry = cache.get(pid)
        if tier == "neon" and isinstance(cache_entry, dict):
            esc_ts = cache_entry.get("escalate_to_neon")
            if isinstance(esc_ts, (int, float)) and (now_ts - esc_ts) < (cooldown_days * 86400):
                escalated = True
                rscore *= 2.2
        entry = {
            "id": pid,
            "points": pts,
            "utility": u,
            "difficulty": int(round(diff)),
            "kind": kind,
            "lean_len": lean_len,
            "age_hours": round(age_hours, 1) if age_hours is not None else None,
            "escalated": escalated,
            "rank_score": round(rscore, 3),
            "module": module,
            "decl": decl,
            "lean_target": lean_target,
            "file": file_path,
            "title": str(p.get("title", pid))[:120],
            "source": str(p.get("source", "")),
        }
        if kind == "step":
            entry["num_hyps"] = int(p.get("num_hyps") or 1)
            entry["solved_hyps"] = int(p.get("solved_hyps") or 0)
            entry["remaining_hyps"] = int(p.get("remaining_hyps") if p.get("remaining_hyps") is not None else entry["num_hyps"])
            entry["root_id"] = str(p.get("root_id") or root_problem_id(pid))
            entry["root_kind"] = str(p.get("root_kind") or "open")
        candidates.append(entry)

    candidates.sort(key=lambda c: (-c["rank_score"], -c["points"], c["lean_len"], c["id"]))
    return candidates[:limit]


def main() -> int:
    ap = argparse.ArgumentParser(description="Score-weighted OMA problem scanner")
    ap.add_argument("--repo", default=".", help="Path to open-math-agents checkout")
    ap.add_argument("--tier", choices=["prepass", "hydrogen", "neon"], default="hydrogen")
    ap.add_argument("--limit", type=int, default=30)
    ap.add_argument("--min-points", type=int, default=1)
    ap.add_argument("--max-difficulty", type=int, default=75)
    ap.add_argument("--max-lean-bytes", type=int, default=2500)
    ap.add_argument("--max-open-utility", type=int, default=100, help="Skip kind=open targets with utility above this (avoids Goldbach/Collatz brick walls)")
    ap.add_argument("--kinds", default="", help="Comma-separated kinds filter (e.g. open,known)")
    ap.add_argument("--skip-gh", action="store_true", help="Do not query GitHub open PRs")
    ap.add_argument("--cache", default="", help="Override attempt_cache.json path")
    ap.add_argument("--cooldown-days", type=int, default=21)
    ap.add_argument("--include-fc-open", action="store_true", help="Include formal-conjectures open conjectures")
    args = ap.parse_args()

    kinds = {k.strip() for k in args.kinds.split(",") if k.strip()} or None
    cache_path = Path(args.cache) if args.cache else None
    results = scan_candidates(
        repo_root=Path(args.repo).resolve(),
        tier=args.tier,
        limit=args.limit,
        min_points=args.min_points,
        max_difficulty=args.max_difficulty,
        max_lean_bytes=args.max_lean_bytes,
        max_open_utility=args.max_open_utility,
        kinds=kinds,
        skip_gh=args.skip_gh,
        cache_path=cache_path,
        cooldown_days=args.cooldown_days,
        include_fc_open=args.include_fc_open,
    )
    json.dump(results, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
