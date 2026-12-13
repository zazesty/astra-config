"""Persist open OMA proof claims on the host. Only positive matches exclude work."""
import argparse
import fcntl
import json
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

from proof_presubmit import atomic_store
from submission_checks import TOKENS, PROOF, UPSTREAM, github
from tidy_superseded_prs import load_token

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import oma_graphql

STATE = Path.home() / ".local/state/oma-nightly"
SNAPSHOT = STATE / "open-claims.json"
PAGE = """
query($owner:String!, $repo:String!, $after:String, $states:[PullRequestState!], $order:IssueOrderField!) {
  rateLimit { remaining }
  repository(owner:$owner, name:$repo) {
    pullRequests(first:100, after:$after, states:$states, orderBy:{field:$order,direction:DESC}) {
      nodes { number updatedAt state title body }
      pageInfo { endCursor hasNextPage }
    }
  }
}
"""
RECONCILE = 7 * 86400


def updated_at(row):
    return int(datetime.fromisoformat(row["updatedAt"].replace("Z", "+00:00")).timestamp())


def fetch_page(token, cursor, full):
    if oma_graphql.remaining():
        raise RuntimeError("Shared GitHub GraphQL cooldown active")
    owner, repo = UPSTREAM.split("/")
    variables = dict(owner=owner, repo=repo, after=cursor, states=["OPEN"] if full else None,
                     order="CREATED_AT" if full else "UPDATED_AT")
    status, response = github("POST", "/graphql", token, {"query": PAGE, "variables": variables}, timeout=15)
    if status == 429 or (isinstance(response, dict) and any(
            err.get("type") == "RATE_LIMITED" for err in response.get("errors") or [])):
        oma_graphql.pause(60)
        raise RuntimeError("GitHub throttled the claim index")
    if status != 200 or not isinstance(response, dict) or response.get("errors"):
        raise RuntimeError(f"GitHub claim refresh failed (HTTP {status})")
    data = response["data"]
    if data["rateLimit"]["remaining"] < 500:
        raise RuntimeError("Preserving GitHub quota for live checks")
    return data["repository"]["pullRequests"]


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS pulls (
            number INTEGER PRIMARY KEY, updated INTEGER, seen INTEGER, ids TEXT
        );
        CREATE TABLE IF NOT EXISTS progress (
            id INTEGER PRIMARY KEY, since INTEGER, started INTEGER, cursor TEXT, complete INTEGER
        );
        INSERT OR IGNORE INTO progress VALUES (1, 0, 0, NULL, 0);
    """)


def store_page(db, nodes, generation):
    for row in nodes:
        updated = updated_at(row)
        ids = set()
        if row["state"] == "OPEN":
            # Match the same title tokens and explicit body paths as live search.
            ids.update(TOKENS.findall(row["title"]))
            ids.update(PROOF.findall(row["body"] or ""))
        db.execute("""INSERT INTO pulls VALUES (?,?,?,?)
                      ON CONFLICT(number) DO UPDATE SET updated=excluded.updated,
                      seen=excluded.seen, ids=excluded.ids WHERE excluded.updated >= pulls.updated""",
                   (row["number"], updated, generation, json.dumps(sorted(ids))))


def refresh(db, fetch, deadline):
    since, started, cursor, complete = db.execute(
        "SELECT since, started, cursor, complete FROM progress").fetchone()
    now = int(time.time())
    # After a long outage a fresh open-only scan is cheaper than replaying all
    # closed PRs. Keep the old snapshot until the first new page succeeds.
    restart = since and now - since > 86400
    if since and not restart:
        # Re-read a short overlap for equal timestamps and changes during pagination.
        after = None
        while True:
            page = fetch(after, False)
            nodes = page["nodes"]
            with db:
                store_page(db, nodes, started)
            if not page["pageInfo"]["hasNextPage"] or (nodes and updated_at(nodes[-1]) < since - 120):
                break
            following = page["pageInfo"]["endCursor"]
            if not following or following == after or time.monotonic() >= deadline:
                raise RuntimeError("Incomplete incremental claim scan")
            after = following
        with db:
            db.execute("UPDATE progress SET since=?", (now,))
        if not cursor and complete and now - complete < RECONCILE:
            return
    if restart:
        cursor = None
    if not cursor:
        started = now
    while time.monotonic() < deadline:
        page = fetch(cursor, True)
        info = page["pageInfo"]
        following = info["endCursor"] if info["hasNextPage"] else None
        if info["hasNextPage"] and (not following or following == cursor):
            raise RuntimeError("Invalid open PR cursor")
        with db:
            store_page(db, page["nodes"], started)
            db.execute("UPDATE progress SET since=?, started=?, cursor=?", (now, started, following))
            if not following:
                db.execute("DELETE FROM pulls WHERE (seen < ? AND updated < ?) OR ids='[]'", (started, started))
                db.execute("UPDATE progress SET complete=?", (int(time.time()),))
                return
        cursor = following


def export(db, path):
    since, complete = db.execute("SELECT since, complete FROM progress").fetchone()
    claims = {}
    count = 0
    for number, ids in db.execute("SELECT number, ids FROM pulls WHERE ids != '[]'"):
        count += 1
        for pid in json.loads(ids):
            if any(c.isdigit() for c in pid) or "." in pid or "-" in pid or "_" in pid:
                claims[pid.lower()] = number
    snapshot = dict(as_of=since, last_full=complete, pulls=count, claims=claims)
    atomic_store(path, json.dumps(snapshot, separators=(",", ":")).encode())
    print(f"Indexed {count} PRs, {len(claims)} title/path keys, last full scan {complete}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=235)
    args = parser.parse_args()
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "claims.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        token = load_token()
        db = sqlite3.connect(STATE / "claims.sqlite")
        initialize(db)
        try:
            refresh(db, lambda cursor, full: fetch_page(token, cursor, full),
                    time.monotonic() + args.seconds)
        finally:
            export(db, SNAPSHOT)
            db.close()


if __name__ == "__main__":
    main()
