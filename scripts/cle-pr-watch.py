#!/usr/bin/env python3
"""cle-pr-watch.py — Poll all watched Center-for-Land-Economics/LVTShift PRs and auto-rework on feedback."""
from __future__ import annotations

import datetime as dt
import json
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

OWNER_REPO = "Center-for-Land-Economics/LVTShift"
FORK_REPO = "zazesty/LVTShift"
OUR_LOGIN = "zazesty"

GITHUB_ENV = Path("/root/.local/state/oma-nightly/github.env")
STATE_DIR = Path("/root/.local/state/cle-pr-watch")
PRS_PATH = STATE_DIR / "prs.json"
STATE_PATH = STATE_DIR / "state.json"
EVENTS_LOG = STATE_DIR / "events.log"
TODOS_SH = Path("/root/astra-config/scripts/standing-todos.sh")
REWORK_SH = Path("/root/astra-config/scripts/cle-pr-rework.sh")
NOTIFY_EMAIL = Path("/root/astra-config/scripts/notify-email.sh")
JAN20_DEADLINE = "2027-01-20"

DEFAULT_PRS = [{"number": 21, "branch": "feat/wi-pa-adapters-and-lvt-gate"}]


def load_token() -> str:
    if not GITHUB_ENV.is_file():
        return ""
    for line in GITHUB_ENV.read_text(encoding="utf-8").splitlines():
        if line.startswith("OMA_GITHUB_TOKEN="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def gh_req(method: str, url: str, token: str) -> dict | list:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "zaz-astra-cle-pr-watch/0.2"}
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


def send_email(subject: str, body: str) -> bool:
    if not NOTIFY_EMAIL.is_file():
        log_event(f"notify-email missing; skipped: {subject}")
        return False
    res = subprocess.run([str(NOTIFY_EMAIL), subject], input=body, text=True, check=False)
    ok = res.returncode == 0
    log_event(f"email ({'ok' if ok else f'rc={res.returncode}'}): {subject}")
    return ok


def check_milestone_emails(new_map: dict, meta: dict, today_pt: str | None = None) -> None:
    """Send one-shot email on first merged CLE PR, or Jan 20 fallback if none merged."""
    merged_nums = [k for k, v in new_map.items() if v.get("merged")]
    if merged_nums and not meta.get("cleared_notified"):
        nums_str = ", ".join(f"#{n}" for n in sorted(merged_nums, key=int))
        first = sorted(merged_nums, key=int)[0]
        subj = f"CLE PR {nums_str} merged — enable auto CLE runs"
        body = (
            f"CLE LVTShift PR {nums_str} cleared (https://github.com/{OWNER_REPO}/pull/{first}).\n"
            "Reminder: set up automatic CLE runs prioritized over Miri."
        )
        if send_email(subj, body):
            meta["cleared_notified"] = True
            meta["cleared_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        return

    today = today_pt or dt.datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")
    if not merged_nums and not meta.get("cleared_notified") and not meta.get("jan20_notified") and today >= JAN20_DEADLINE:
        open_nums = ", ".join(f"#{n}" for n in sorted(new_map.keys(), key=int))
        subj = "CLE PRs still open (Jan 20) — reach out for direction"
        body = (
            f"None of our watched CLE LVTShift PRs ({open_nums}) have merged by {JAN20_DEADLINE}.\n"
            f"Reminder: contact a human at CLE (e.g. @gregmiller00) to ask for direction."
        )
        if send_email(subj, body):
            meta["jan20_notified"] = True
            meta["jan20_notified_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def load_watched_prs() -> list[dict]:
    if PRS_PATH.is_file():
        try:
            data = json.loads(PRS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list) and data:
                return data
        except Exception:
            pass
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    PRS_PATH.write_text(json.dumps(DEFAULT_PRS, indent=2) + "\n", encoding="utf-8")
    return list(DEFAULT_PRS)


def main() -> int:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    token = load_token()
    watched = load_watched_prs()
    all_prev = json.loads(STATE_PATH.read_text(encoding="utf-8")) if STATE_PATH.is_file() else {}
    if "state" in all_prev and "prs" not in all_prev:
        all_prev = {"prs": {"21": all_prev}}
    prev_map = all_prev.get("prs", {})
    meta = dict(all_prev.get("meta") or {})
    new_map = dict(prev_map)
    summary_out = []

    for entry in watched:
        num = int(entry["number"])
        branch = str(entry["branch"])
        k = str(num)
        pr = gh_req("GET", f"https://api.github.com/repos/{OWNER_REPO}/pulls/{num}", token)
        comments = gh_req("GET", f"https://api.github.com/repos/{OWNER_REPO}/issues/{num}/comments", token)
        reviews = gh_req("GET", f"https://api.github.com/repos/{OWNER_REPO}/pulls/{num}/reviews", token)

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
        prev = prev_map.get(k)
        new_map[k] = cur

        if prev is None:
            log_event(f"PR #{num} baseline: state={cur['state']} comments={cur['comments']} reviews={cur['reviews_count']}")
            summary_out.append({"pr": num, "status": "baseline", **cur})
            continue

        events = []
        if cur["comments"] > prev.get("comments", 0):
            events.append(f"{cur['comments'] - prev.get('comments', 0)} new comment(s)")
        if cur["reviews_count"] > prev.get("reviews_count", 0):
            events.append(f"{cur['reviews_count'] - prev.get('reviews_count', 0)} new review(s)")
        if cur["state"] != prev.get("state") or cur["merged"] != prev.get("merged"):
            events.append(f"state {prev.get('state')}->{cur['state']} (merged={cur['merged']})")

        if events:
            msg = f"PR #{num}: " + "; ".join(events)
            log_event(msg)
            if cur["state"] == "open":
                if REWORK_SH.is_file():
                    subprocess.run([str(REWORK_SH), str(num), branch], check=False)
                    log_event(f"PR #{num}: launched detached auto-rework")
                prio = "1" if cur["reviews_count"] > prev.get("reviews_count", 0) else "2"
                subprocess.run([
                    str(TODOS_SH), "add",
                    f"Verify auto-reworked CLE LVTShift PR #{num}",
                    "--author", "cle-pr-watch", "--owner", "either", "--priority", prio,
                    "--plain", msg,
                    "--next", f"Check https://github.com/{OWNER_REPO}/pull/{num}",
                ], check=False)

        if cur["state"] == "closed" and prev.get("state") != "closed":
            try:
                gh_req("DELETE", f"https://api.github.com/repos/{FORK_REPO}/git/refs/heads/{branch}", token)
                log_event(f"PR #{num}: deleted fork branch {branch}")
            except urllib.error.HTTPError as e:
                log_event(f"PR #{num}: fork branch delete http {e.code}")

        summary_out.append({"pr": num, "events": events, **cur})

    check_milestone_emails(new_map, meta)
    STATE_PATH.write_text(json.dumps({"prs": new_map, "meta": meta}, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary_out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
