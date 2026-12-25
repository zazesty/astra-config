#!/usr/bin/env python3
"""cle-pr-watch.py — Poll Center-for-Land-Economics/LVTShift PR #21 and react to updates."""
from __future__ import annotations

import json
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

OWNER_REPO = "Center-for-Land-Economics/LVTShift"
PR_NUMBER = 21
FORK_REPO = "zazesty/LVTShift"
FORK_BRANCH = "feat/wi-pa-adapters-and-lvt-gate"
OUR_LOGIN = "zazesty"

GITHUB_ENV = Path("/root/.local/state/oma-nightly/github.env")
STATE_DIR = Path("/root/.local/state/cle-pr-watch")
STATE_PATH = STATE_DIR / "state.json"
EVENTS_LOG = STATE_DIR / "events.log"
TODOS_SH = Path("/root/astra-config/scripts/standing-todos.sh")


def load_token() -> str:
    if not GITHUB_ENV.is_file():
        return ""
    for line in GITHUB_ENV.read_text(encoding="utf-8").splitlines():
        if line.startswith("OMA_GITHUB_TOKEN="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def gh_req(method: str, url: str, token: str) -> dict | list:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "zaz-astra-cle-pr-watch/0.1",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw.strip() else {}


def log_event(msg: str) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with EVENTS_LOG.open("a", encoding="utf-8") as fh:
        fh.write(f"{ts} {msg}\n")


def main() -> int:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    token = load_token()
    pr = gh_req("GET", f"https://api.github.com/repos/{OWNER_REPO}/pulls/{PR_NUMBER}", token)
    comments = gh_req("GET", f"https://api.github.com/repos/{OWNER_REPO}/issues/{PR_NUMBER}/comments", token)
    reviews = gh_req("GET", f"https://api.github.com/repos/{OWNER_REPO}/pulls/{PR_NUMBER}/reviews", token)

    human_comments = [c for c in comments if (c.get("user") or {}).get("login") != OUR_LOGIN]
    human_reviews = [r for r in reviews if (r.get("user") or {}).get("login") != OUR_LOGIN]

    cur = {
        "state": pr.get("state"),
        "merged": bool(pr.get("merged")),
        "comments": len(human_comments),
        "reviews_count": len(human_reviews),
        "head_sha": (pr.get("head") or {}).get("sha", ""),
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    prev = json.loads(STATE_PATH.read_text(encoding="utf-8")) if STATE_PATH.is_file() else None
    STATE_PATH.write_text(json.dumps(cur, indent=2) + "\n", encoding="utf-8")

    if prev is None:
        log_event(f"baseline recorded: state={cur['state']} merged={cur['merged']} comments={cur['comments']} reviews={cur['reviews_count']}")
        print(json.dumps({"status": "baseline", **cur}))
        return 0

    events = []
    if cur["comments"] > prev.get("comments", 0):
        events.append(f"{cur['comments'] - prev.get('comments', 0)} new comment(s)")
    if cur["reviews_count"] > prev.get("reviews_count", 0):
        events.append(f"{cur['reviews_count'] - prev.get('reviews_count', 0)} new review(s)")
    if cur["state"] != prev.get("state") or cur["merged"] != prev.get("merged"):
        events.append(f"state {prev.get('state')}->{cur['state']} (merged={cur['merged']})")

    if events:
        summary = "; ".join(events)
        log_event(summary)
        if cur["state"] == "open":
            prio = "1" if cur["reviews_count"] > prev.get("reviews_count", 0) else "2"
            subprocess.run([
                str(TODOS_SH), "add",
                f"Respond to CLE LVTShift PR #{PR_NUMBER} maintainer feedback",
                "--author", "cle-pr-watch", "--owner", "either", "--priority", prio,
                "--plain", summary,
                "--next", f"Check https://github.com/{OWNER_REPO}/pull/{PR_NUMBER} and reply/update branch.",
            ], check=False)

    if cur["state"] == "closed":
        try:
            gh_req("DELETE", f"https://api.github.com/repos/{FORK_REPO}/git/refs/heads/{FORK_BRANCH}", token)
            log_event(f"deleted fork branch {FORK_REPO}:{FORK_BRANCH}")
        except urllib.error.HTTPError as e:
            log_event(f"fork branch delete http {e.code}")
        subprocess.run(["systemctl", "disable", "--now", "cle-pr-watch.timer"], check=False)
        log_event("disabled cle-pr-watch.timer (PR closed)")

    print(json.dumps({"status": "ok", "events": events, **cur}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
