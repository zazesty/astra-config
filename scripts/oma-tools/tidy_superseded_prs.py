#!/usr/bin/env python3
"""Close open zazesty OMA PRs whose proof files are all already on upstream main.

Part of "keep workspace tidy" for Left to Solve:
  - Prevents dead single-problem PRs from lingering under Sent/Rejected.
  - Prevents fully-superseded [batch] PRs from consuming oldest-first author turns
    in upstream's batch_pr.sh fair-share loop ahead of live batches.

Safety rails:
  - Inspects only open PRs authored by HANDLE on UPSTREAM older than min_age_hours.
  - Skips PRs that look like intentional shorter-proof replacements.
  - Fetches actual PR files; requires non-empty < 100 files, ALL matching proofs/*.lean.
  - Verifies EVERY file against live upstream/main via GitHub Contents API (200).
    Any 404 keeps the PR open immediately; any other status fails closed on that PR.
  - Deletes the closed PR's fork branch on HANDLE/open-math-agents (never main/master).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from submission_checks import PROOF, UPSTREAM, github

HANDLE = "zazesty"
FORK_REPO = f"{HANDLE}/open-math-agents"
TOKEN_ENV_FILE = Path.home() / ".local" / "state" / "oma-nightly" / "github.env"
PROTECTED_BRANCHES = frozenset({"main", "master"})
REPLACEMENT_RE = re.compile(r"\b(shorter|golf|shorten|replace|replacement)\b", re.I)


def load_token(env_file: Path = TOKEN_ENV_FILE) -> str:
    for key in ("GH_TOKEN", "GITHUB_TOKEN"):
        val = (os.environ.get(key) or "").strip()
        if val:
            return val
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if any(tok in k.upper() for tok in ("TOKEN", "GH_", "GITHUB")):
                cleaned = v.strip().strip("\"'")
                if cleaned:
                    return cleaned
    raise RuntimeError(f"No GitHub token found in environment or {env_file}")


def _parse_iso(ts: str) -> dt.datetime:
    return dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))


def list_open_prs(
    api: Callable[[str, str, dict | None], tuple[int, Any]],
    handle: str = HANDLE,
) -> list[dict[str, Any]]:
    pulls: list[dict[str, Any]] = []
    seen: set[int] = set()
    query = urllib.parse.urlencode({
        "q": f"repo:{UPSTREAM} is:pr is:open author:{handle}",
        "per_page": 100,
        "sort": "created",
        "order": "asc",
    })
    for page in range(1, 11):
        status, data = api("GET", f"/search/issues?{query}&page={page}", None)
        if status != 200 or not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise RuntimeError(f"open PR search failed (HTTP {status})")
        if data.get("incomplete_results"):
            raise RuntimeError("incomplete GitHub open PR search")
        items = data["items"]
        for item in items:
            num = item.get("number")
            if isinstance(num, int) and num not in seen:
                seen.add(num)
                pulls.append(item)
        total = data.get("total_count", len(pulls))
        if len(items) < 100 or len(pulls) >= total:
            break
    return pulls


def _pr_files(
    api: Callable[[str, str, dict | None], tuple[int, Any]],
    number: int,
) -> list[str] | None:
    status, data = api("GET", f"/repos/{UPSTREAM}/pulls/{number}/files?per_page=100", None)
    if status != 200 or not isinstance(data, list):
        return None
    if not data or len(data) >= 100:
        return None
    return [row["filename"] for row in data if isinstance(row, dict) and isinstance(row.get("filename"), str)]


def tidy_open_prs(
    token: str | None = None,
    *,
    dry_run: bool = False,
    min_age_hours: float = 6.0,
    handle: str = HANDLE,
    now: dt.datetime | None = None,
    api_call: Callable[[str, str, dict | None], tuple[int, Any]] | None = None,
    sleep_seconds: float = 0.05,
) -> dict[str, Any]:
    if api_call is None:
        tok = token or load_token()

        def api_call(method: str, path: str, payload: dict | None = None) -> tuple[int, Any]:
            return github(method, path, tok, payload)

    current = now or dt.datetime.now(dt.timezone.utc)
    cutoff = current - dt.timedelta(hours=min_age_hours)

    summary: dict[str, Any] = {
        "dry_run": dry_run,
        "checked_open_prs": 0,
        "closed": [],
        "branches_deleted": 0,
        "kept_live": 0,
        "skipped": 0,
        "errors": [],
    }

    pulls = list_open_prs(api_call, handle=handle)
    summary["checked_open_prs"] = len(pulls)

    for pr in pulls:
        number = pr["number"]
        title = pr.get("title") or ""
        body = pr.get("body") or ""
        created_raw = pr.get("created_at") or ""

        try:
            created = _parse_iso(created_raw)
        except ValueError:
            summary["skipped"] += 1
            continue

        if created > cutoff:
            summary["skipped"] += 1
            continue

        if REPLACEMENT_RE.search(title) or REPLACEMENT_RE.search(body):
            summary["skipped"] += 1
            continue

        files = _pr_files(api_call, number)
        if not files or not all(PROOF.fullmatch(path) for path in files):
            summary["skipped"] += 1
            continue

        all_on_main = True
        lookup_err = False
        for path in files:
            url = f"/repos/{UPSTREAM}/contents/{urllib.parse.quote(path)}?ref=main"
            status, _ = api_call("GET", url, None)
            if status == 200:
                continue
            if status == 404:
                all_on_main = False
                break
            summary["errors"].append(f"PR #{number} lookup failed for {path} (HTTP {status})")
            lookup_err = True
            break

        if lookup_err:
            continue
        if not all_on_main:
            summary["kept_live"] += 1
            continue

        entry = {"pr": number, "title": title, "files": len(files)}
        if dry_run:
            summary["closed"].append(entry)
            continue

        status, res = api_call("PATCH", f"/repos/{UPSTREAM}/pulls/{number}", {"state": "closed"})
        if status != 200 or not isinstance(res, dict):
            summary["errors"].append(f"PR #{number} close failed (HTTP {status})")
            continue
        summary["closed"].append(entry)

        head = res.get("head") or {}
        head_repo = (head.get("repo") or {}).get("full_name") or ""
        head_ref = head.get("ref") or ""
        if head_repo.lower() == f"{handle}/open-math-agents".lower() and head_ref and head_ref not in PROTECTED_BRANCHES:
            ref_path = f"/repos/{head_repo}/git/refs/heads/{urllib.parse.quote(head_ref, safe='')}"
            d_status, _ = api_call("DELETE", ref_path, None)
            if d_status in (200, 204):
                summary["branches_deleted"] += 1
            elif d_status not in (404, 422):
                summary["errors"].append(f"PR #{number} branch {head_ref} delete failed (HTTP {d_status})")

        if sleep_seconds > 0:
            time.sleep(sleep_seconds)

    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description="Close fully-superseded open OMA proof PRs")
    ap.add_argument("--dry-run", action="store_true", help="Report PRs that would be closed without modifying GitHub")
    ap.add_argument("--min-age-hours", type=float, default=6.0, help="Minimum PR age in hours before eligible (default 6)")
    args = ap.parse_args()

    result = tidy_open_prs(dry_run=args.dry_run, min_age_hours=args.min_age_hours)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
