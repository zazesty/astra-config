"""Refresh a rolling index of new community statements on upstream main."""
from datetime import datetime, timezone
import subprocess
import shutil
import json
from pathlib import Path
import re
import sys
import time

from proof_presubmit import atomic_store

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oma_proof_history import DEFAULT_MIRROR, ProofHistory, maintain
from submission_checks import github, UPSTREAM
from tidy_superseded_prs import load_token


STATE = Path.home() / ".local/state/oma-nightly"


def additions(mirror, tip, now):
    # First-parent diffs date a merge by its arrival on main, not the topic commit.
    lines = mirror.git("log", "--first-parent", "--diff-merges=first-parent",
                       "--min-parents=1", "--no-renames", "--diff-filter=A",
                       f"--since=@{now - 86400}", "--name-only", "--format=@%ct",
                       tip, "--", "statements/", timeout=40)
    result = {}
    timestamp = None
    for line in lines.splitlines():
        if line.startswith("@"):
            timestamp = int(line[1:])
        match = re.fullmatch(r"statements/([A-Za-z0-9_.-]+)\.lean", line)
        if match and timestamp and 0 <= now - timestamp <= 86400:
            result.setdefault(match[1], timestamp)
    return result


def update(snapshot, read, now, limit=75):
    """Read actual additions, newest first. Resume backfill on subsequent ticks."""
    cutoff = now - 86400
    since = datetime.fromtimestamp(cutoff, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    added = {k: v for k, v in snapshot["added"].items() if v >= cutoff}
    seen = {k: v for k, v in snapshot.get("seen", {}).items() if v >= cutoff}
    deadline = time.monotonic() + 150
    head = "main"
    checked = 0
    for page in range(1, 31):
        rows = read(f"commits?sha={head}&path=statements&since={since}&per_page=100&page={page}")
        if not rows:
            break
        if page == 1:
            head = rows[0]["sha"]
        for row in rows:
            sha = row["sha"]
            stamp = int(datetime.fromisoformat(row["commit"]["committer"]["date"]).timestamp())
            if sha in seen or stamp < cutoff:
                continue
            if stamp <= snapshot.get("seed_until", 0):
                continue
            for part in range(1, 11):
                detail = read(f"commits/{sha}?per_page=100&page={part}")
                files = detail["files"]
                for entry in files:
                    match = re.fullmatch(r"statements/([A-Za-z0-9_.-]+)\.lean", entry["filename"])
                    if match and entry["status"] == "added":
                        pid = match[1]
                        added[pid] = max(added.get(pid, 0), stamp)
                if len(files) < 100:
                    break
            seen[sha] = stamp
            checked += 1
            if checked >= limit or time.monotonic() >= deadline:
                break
        if checked >= limit or time.monotonic() >= deadline or len(rows) < 100:
            break
        if stamp <= snapshot.get("seed_until", 0):
            break
    snapshot.update(as_of=now, added=added, seen=seen, tip=head)
    return checked


def publish(mirror, checked_at):
    if not mirror.tip:
        raise RuntimeError(f"Mirror unavailable: {mirror.status}")
    added = additions(mirror, mirror.tip, checked_at)
    snapshot = dict(added=added, as_of=checked_at, tip=mirror.tip, source="mirror")
    STATE.mkdir(parents=True, exist_ok=True)
    atomic_store(STATE / "merged-statements.json", json.dumps(snapshot).encode())
    print(f"Indexed {len(added)} statements from mirror {mirror.tip[:12]}", flush=True)


def refresh():
    # Never stamp a failed or interrupted sync as fresh. This runs independently
    # of the claims API so either index can advance while the other is down.
    if shutil.disk_usage(DEFAULT_MIRROR.parent).free < 5 * 1024**3:
        raise RuntimeError("Less than 5 GiB free for OMA mirror maintenance")
    checked_at = int(time.time())
    publish(maintain(DEFAULT_MIRROR), checked_at)


def rest_backfill():
    """Explicit recovery only. Never fan out after a scheduled Git failure."""
    STATE.mkdir(parents=True, exist_ok=True)
    path = STATE / "merged-statements.json"
    now = int(time.time())
    try:
        snapshot = json.loads(path.read_text())
    except (OSError, ValueError):
        snapshot = {"added": {}}
        # Bootstrap older hours from local history without a network fetch.
        mirror = ProofHistory(DEFAULT_MIRROR, refresh=False)
        if mirror.tip:
            try:
                snapshot["added"] = additions(mirror, mirror.tip, now)
                snapshot["seed_until"] = int(mirror.git("show", "-s", "--format=%ct", mirror.tip))
            except (OSError, ValueError, subprocess.SubprocessError):
                pass

    if 0 <= now - snapshot.get("as_of", 0) < 3600:
        print("Retaining recent statement snapshot", flush=True)
        return
    token = load_token()

    def read(endpoint):
        status, data = github("GET", f"/repos/{UPSTREAM}/{endpoint}", token, timeout=10)
        if status != 200:
            raise RuntimeError(f"Statement lookup failed (HTTP {status})")
        return data

    checked = update(snapshot, read, now, limit=12)
    snapshot["source"] = "rest"
    atomic_store(path, json.dumps(snapshot).encode())
    print(f"Indexed {len(snapshot['added'])} new statements over 24h, checked {checked} commits", flush=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["--rest-backfill"]:
        rest_backfill()
    elif len(sys.argv) == 1:
        refresh()
    else:
        raise SystemExit("usage: merged_statements.py [--rest-backfill]")
