#!/usr/bin/env python3
"""Stage 1 deterministic OMA sweeper ($0 tokens, read-only).

Walks the open Left to Solve review queue paced to GitHub rate limits, pre-warms
local Git proof-history caches and pinned Lean blobs, evaluates deterministic
ReviewReadiness, and writes `/var/lib/oma-eval/sweeper-index.json` partitioning
issues into `ready_for_llm`, `blocked_upstream`, `authorship_pending`, and
`retry_later`.
"""
import argparse
from collections import Counter
import importlib.util
import json
import os
from pathlib import Path
import sys
import time
from urllib.error import URLError

READY_STATUSES = {"confirmable", "objectionable"}
BLOCKED_STATUSES = {
    "closed",
    "held",
    "maintainer_review",
    "form_needs_review",
    "accepted_proof_required",
    "bot_notice_pending",
    "catalogue_unverified",
    "objected",
    "objected_upstream",
    "waiting_minimum_age",
    "awaiting_maintainer_signoff",
    "awaiting_bot",
    "awaiting_upstream_tally",
    "reviewer_conflict",
    "reviewer_already_confirmed",
    "reviewer_objection_open",
    "reviewer_ineligible",
}
AUTHORSHIP_RECHECK_SECONDS = 2 * 3600
RETRY_RECHECK_SECONDS = 15 * 60


def load_evaluator():
    script = Path(__file__).resolve().with_name("oma-eval.py")
    if str(script.parent) not in sys.path:
        sys.path.insert(0, str(script.parent))
    spec = importlib.util.spec_from_file_location("oma_eval", script)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def classify_issue(candidate, packet, readiness):
    """Return (bucket, reason) for a hydrated existing review report."""
    if candidate is None:
        return "blocked_upstream", "excluded"
    if "statement" not in packet and "proof" not in packet:
        return "retry_later", "missing_lean"
    independence = candidate.get("independence")
    status = (readiness or {}).get("status", "unknown")
    if independence != "verified" or status == "authorship_pending":
        return "authorship_pending", independence or status
    if status in READY_STATUSES:
        return "ready_for_llm", status
    if status in BLOCKED_STATUSES:
        return "blocked_upstream", status
    return "retry_later", status


def needs_resweep(existing, row, mirror_tip, now):
    if not existing:
        return True
    if existing.get("updated_at") != row.get("updated_at"):
        return True
    bucket = existing.get("bucket")
    age = now - float(existing.get("swept_at", 0))
    if bucket == "retry_later":
        return age >= RETRY_RECHECK_SECONDS
    if bucket == "authorship_pending":
        return existing.get("mirror_tip") != mirror_tip or age >= AUTHORSHIP_RECHECK_SECONDS
    if bucket == "ready_for_llm":
        # Re-verify ready items periodically (6h) in case comments/votes changed without updated_at shift.
        return age >= 6 * 3600
    # blocked_upstream stays cached until issue updated_at changes (or 24h fallback).
    return age >= 24 * 3600


def sweep(args):
    ev = load_evaluator()
    state = Path(os.environ.get("STATE_DIRECTORY", str(ev.STATE)))
    ev.STATE = state
    index_path = state / "sweeper-index.json"
    existing_index = ev.read_state(index_path, {})
    entries = dict(existing_index.get("issues", {}))

    started = time.monotonic()
    deadline = started + args.seconds
    now = time.time()

    ev.github_reads = ev.GitHubReads()
    ev.proof_history = ev.intake_history(args.mirror)
    ev.pinned_excerpt.cache_clear()
    if hasattr(ev.proof_history, "timeout"):
        ev.proof_history.timeout = args.history_timeout

    try:
        reports, _ = ev.fetch_queue()
        evidence = ev.reviewer_evidence()
        readiness_checker = ev.ReviewReadiness(
            ev.REPO, ev.REVIEWER, ev.get_json, ev.read_readiness_file, evidence
        )
        mirror_tip = getattr(ev.proof_history, "tip", None)
        open_ids = {row["id"] for row in reports}
        # Prune closed/gone issues from the index.
        entries = {k: v for k, v in entries.items() if k in open_ids}

        swept = 0
        skipped_fresh = 0
        rate_limited = False

        # Prioritize unseen issues first, then stale ready/retry/authorship, then blocked.
        def sort_key(row):
            cur = entries.get(row["id"])
            if cur is None:
                return (0, 0)
            order = {"retry_later": 1, "authorship_pending": 2, "ready_for_llm": 3, "blocked_upstream": 4}
            return (order.get(cur.get("bucket"), 5), float(cur.get("swept_at", 0)))

        for row in sorted(reports, key=sort_key):
            if swept >= args.limit or time.monotonic() >= deadline:
                break
            clock = time.monotonic()
            if any(until > clock for until in ev.github_reads.bucket_until.values()):
                rate_limited = True
                break
            identifier = row["id"]
            if not args.force and not needs_resweep(entries.get(identifier), row, mirror_tip, now):
                skipped_fresh += 1
                continue
            try:
                candidate = ev.hydrate(row)
                if candidate is None:
                    bucket, reason = "blocked_upstream", "excluded"
                    readiness = {"status": "excluded"}
                    independence = "excluded"
                else:
                    packet = ev.evidence_packet(candidate)
                    if candidate.get("proof_exists_on_main") or "statement" in packet:
                        candidate["catalogued"] = True
                    readiness = readiness_checker.assess(candidate)
                    bucket, reason = classify_issue(candidate, packet, readiness)
                    independence = candidate.get("independence", "unknown")
            except (URLError, TimeoutError) as exc:
                if isinstance(exc, ev.FetchPaused):
                    rate_limited = True
                    break
                bucket, reason = "retry_later", f"fetch_error:{type(exc).__name__}"
                readiness = {"status": "fetch_error"}
                independence = "unknown"

            entries[identifier] = {
                "id": identifier,
                "number": row.get("number"),
                "problem": row.get("problem"),
                "updated_at": row.get("updated_at"),
                "bucket": bucket,
                "reason": reason,
                "readiness_status": readiness.get("status"),
                "independence": independence,
                "mirror_tip": mirror_tip,
                "swept_at": time.time(),
            }
            swept += 1

        counts = dict(Counter(e["bucket"] for e in entries.values()))
        payload = {
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "mirror_tip": mirror_tip,
            "open_reports": len(reports),
            "indexed": len(entries),
            "counts": counts,
            "last_pass": {
                "swept": swept,
                "skipped_fresh": skipped_fresh,
                "rate_limited": rate_limited,
                "seconds": round(time.monotonic() - started, 1),
            },
            "issues": entries,
        }
        ev.write_atomic(index_path, json.dumps(payload, indent=2))
        print(json.dumps({
            "sweeper": "ok",
            "open_reports": len(reports),
            "indexed": len(entries),
            "counts": counts,
            **payload["last_pass"],
        }), flush=True)
    finally:
        ev.github_reads = None
        ev.proof_history = None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=60, help="Max issues to sweep per pass")
    parser.add_argument("--seconds", type=int, default=600, help="Max wall time per pass")
    parser.add_argument("--history-timeout", type=int, default=120, help="Cold Git proof-history timeout")
    parser.add_argument("--mirror", type=Path, default=Path("/var/lib/oma-proof-history/main.git"))
    parser.add_argument("--force", action="store_true", help="Ignore freshness and resweep")
    sweep(parser.parse_args())


if __name__ == "__main__":
    main()
