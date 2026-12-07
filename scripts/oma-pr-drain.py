#!/usr/bin/env python3
"""Drain queued open-math-agents PRs from zaz-astra without booting lean-dev.

Queue file: ~/.local/state/oma-nightly/pending-prs.jsonl
Log file:   ~/.local/state/oma-nightly/pr-drain.log
Lock file:  /run/lock/oma-pr-drain.lock

Each JSONL entry needs at least {"id": "<problem-id>"}; optional fields:
  branch (default: "oma/<id>"), head (default: "zazesty:<branch>"),
  base (default: "main"), title (default: "<id>"),
  file (default: "proofs/<id>.lean"), body (default: standard antigravity credit).

Usage:
  oma-pr-drain.py [--merge PATH] [--dry-run] [--max-per-run N]
"""
import argparse
import datetime as dt
import fcntl
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

UPSTREAM_REPO = "lefttosolve2/open-math-agents"
FORK_OWNER = "zazesty"
STATE_DIR = os.path.expanduser("~/.local/state/oma-nightly")
QUEUE_PATH = os.path.join(STATE_DIR, "pending-prs.jsonl")
LOG_PATH = os.path.join(STATE_DIR, "pr-drain.log")
TOKEN_ENV_PATH = os.path.join(STATE_DIR, "github.env")
LOCK_PATH = "/run/lock/oma-pr-drain.lock"
MAX_AGE_HOURS = 48
MAX_ATTEMPTS = 96


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def log(msg: str) -> None:
    line = f"[{now_iso()}] {msg}"
    print(line, flush=True)
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(LOG_PATH, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def load_token() -> str:
    for env_key in ("OMA_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return val
    if os.path.exists(TOKEN_ENV_PATH):
        with open(TOKEN_ENV_PATH, encoding="utf-8") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if k.startswith("export "):
                    k = k[7:].strip()
                if k in ("OMA_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
                    v = v.strip().strip('"').strip("'")
                    if v:
                        return v
    cred_path = os.path.expanduser("~/.git-credentials")
    if os.path.exists(cred_path):
        with open(cred_path, encoding="utf-8") as fh:
            for line in fh:
                m = re.search(r"https://[^:]+:([^@]+)@github\.com", line.strip())
                if m:
                    return m.group(1)
    raise RuntimeError(f"No GitHub token found in env, {TOKEN_ENV_PATH}, or ~/.git-credentials")


def normalize_entry(raw: dict) -> dict | None:
    pid = str(raw.get("id", "")).strip()
    if not pid:
        return None
    branch = str(raw.get("branch", "")).strip() or f"oma/{pid}"
    head = str(raw.get("head", "")).strip() or f"{FORK_OWNER}:{branch}"
    base = str(raw.get("base", "")).strip() or "main"
    title = str(raw.get("title", "")).strip() or pid
    raw_files = raw.get("files")
    if isinstance(raw_files, list) and raw_files:
        files = [str(f).strip() for f in raw_files if str(f).strip()]
    else:
        fpath = str(raw.get("file", "")).strip() or f"proofs/{pid}.lean"
        files = [fpath]
    is_batch = len(files) > 1 or title.startswith("[batch]")
    default_body = (
        f"Lease: none\n"
        f"Agent: antigravity\n"
        f"Model: Gemini 4 Neon\n"
        f"Credit: @{FORK_OWNER}\n\n"
        + (f"Files: {', '.join(files)}\n" if is_batch else f"Problem: https://lefttosolve.com/p/{pid}\n")
        + "Checked locally with tools/oma.sh check (ACCEPTED)."
    )
    body = str(raw.get("body", "")).strip() or default_body
    return {
        "id": pid,
        "head": head,
        "base": base,
        "title": title,
        "files": files,
        "is_batch": is_batch,
        "body": body,
        "queued_at": raw.get("queued_at") or now_iso(),
        "attempts": int(raw.get("attempts", 0)),
    }


def read_jsonl(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    out: list[dict] = []
    with open(path, encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                log(f"WARN: skipping malformed JSON in {path}:{lineno}")
                continue
            norm = normalize_entry(obj)
            if norm:
                out.append(norm)
    return out


def write_jsonl_atomic(path: str, items: list[dict]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for item in items:
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def dedup_entries(existing: list[dict], incoming: list[dict]) -> list[dict]:
    by_id: dict[str, dict] = {}
    order: list[str] = []
    for item in existing + incoming:
        pid = item["id"]
        if pid not in by_id:
            by_id[pid] = item
            order.append(pid)
    return [by_id[pid] for pid in order]


def gh_request(method: str, path: str, token: str, payload: dict | None = None):
    url = f"https://api.github.com{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "User-Agent": "astra-oma-pr-drain",
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            body = {"raw": raw[:300]}
        return exc.code, body
    except Exception as exc:
        return 0, {"error": str(exc)}


def is_expired(item: dict) -> bool:
    if item.get("attempts", 0) >= MAX_ATTEMPTS:
        return True
    try:
        q_dt = dt.datetime.fromisoformat(item["queued_at"])
        age_h = (dt.datetime.now().astimezone() - q_dt).total_seconds() / 3600.0
        return age_h > MAX_AGE_HOURS
    except Exception:
        return False


def drain(items: list[dict], token: str, dry_run: bool, max_per_run: int) -> list[dict]:
    remaining: list[dict] = []
    processed = 0
    rate_limited = False

    for item in items:
        pid = item["id"]
        if rate_limited or processed >= max_per_run:
            remaining.append(item)
            continue

        if is_expired(item):
            log(f"DROP_EXPIRED {pid} (attempts={item.get('attempts')}, queued_at={item.get('queued_at')})")
            continue

        processed += 1

        # 1. Check if we already have a PR for this head branch
        q_head = urllib.parse.quote(item["head"], safe=":")
        st, data = gh_request("GET", f"/repos/{UPSTREAM_REPO}/pulls?head={q_head}&state=all", token)
        if st == 200 and isinstance(data, list) and len(data) > 0:
            pr = data[0]
            log(f"ALREADY_OPENED {pid} -> #{pr.get('number')} ({pr.get('state')})")
            continue
        if st in (0, 403, 429) or st >= 500:
            log(f"RETRY_LATER {pid}: pulls lookup returned HTTP {st}")
            item["attempts"] = item.get("attempts", 0) + 1
            remaining.append(item)
            if st in (403, 429):
                rate_limited = True
            continue

        # 2. Check if any target file already exists on upstream/main
        on_main_hit = None
        transient_err = None
        for fpath in item["files"]:
            q_file = urllib.parse.quote(fpath, safe="/")
            st, _ = gh_request("GET", f"/repos/{UPSTREAM_REPO}/contents/{q_file}?ref={item['base']}", token)
            if st == 200:
                on_main_hit = fpath
                break
            if st != 404:
                transient_err = (fpath, st)
                break
        if on_main_hit:
            tag = "DROP_BATCH_CONFLICT" if item.get("is_batch") else "DROP_ON_MAIN"
            log(f"{tag} {pid}: {on_main_hit} already exists on {UPSTREAM_REPO}:{item['base']}")
            continue
        if transient_err:
            fpath, st = transient_err
            log(f"RETRY_LATER {pid}: contents check for {fpath} returned HTTP {st}")
            item["attempts"] = item.get("attempts", 0) + 1
            remaining.append(item)
            if st in (403, 429):
                rate_limited = True
            continue

        # 3. For single-file PRs, check if another contributor already has an exact-title open PR
        if not item.get("is_batch"):
            q_search = urllib.parse.quote(f'repo:{UPSTREAM_REPO} is:pr is:open "{pid}" in:title')
            st, sdata = gh_request("GET", f"/search/issues?q={q_search}&per_page=10", token)
            if st == 200 and isinstance(sdata, dict):
                exact = [
                    it for it in sdata.get("items", [])
                    if it.get("title", "").strip() == pid
                ]
                if exact:
                    log(f"DROP_CLAIMED {pid}: exact-title open PR #{exact[0].get('number')} by {exact[0].get('user', {}).get('login')}")
                    continue
            elif st in (0, 403, 429) or st >= 500:
                log(f"RETRY_LATER {pid}: search returned HTTP {st}")
                item["attempts"] = item.get("attempts", 0) + 1
                remaining.append(item)
                if st in (403, 429):
                    rate_limited = True
                continue

        if dry_run:
            log(f"DRY_RUN_WOULD_OPEN {pid} ({item['head']} -> {item['base']})")
            remaining.append(item)
            continue

        # 4. Open PR serially with gentle spacing
        st, pdata = gh_request(
            "POST",
            f"/repos/{UPSTREAM_REPO}/pulls",
            token,
            payload={
                "title": item["title"],
                "head": item["head"],
                "base": item["base"],
                "body": item["body"],
            },
        )
        if st == 201:
            log(f"OPENED {pid} -> #{pdata.get('number')} {pdata.get('html_url')}")
            time.sleep(2.0)
            continue
        if st == 422:
            msg = json.dumps(pdata)[:240]
            log(f"DROP_422 {pid}: {msg}")
            continue

        # Transient error (502/503/504/429/403/network)
        msg = json.dumps(pdata)[:200]
        log(f"RETRY_LATER {pid}: POST /pulls HTTP {st} ({msg})")
        item["attempts"] = item.get("attempts", 0) + 1
        remaining.append(item)
        if st in (403, 429):
            rate_limited = True
        else:
            time.sleep(3.0)

    return remaining


def main() -> int:
    ap = argparse.ArgumentParser(description="Drain queued OMA PRs on zaz-astra")
    ap.add_argument("--merge", help="Path to a JSONL file to merge into the queue before draining")
    ap.add_argument("--merge-only", action="store_true", help="Only merge --merge into the queue and exit (no API calls)")
    ap.add_argument("--dry-run", action="store_true", help="Inspect queue without opening PRs or modifying queue")
    ap.add_argument("--max-per-run", type=int, default=20, help="Max items to attempt per tick (default: 20)")
    args = ap.parse_args()

    os.makedirs(os.path.dirname(LOCK_PATH), exist_ok=True)
    lock_fh = open(LOCK_PATH, "w", encoding="utf-8")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0

    existing = read_jsonl(QUEUE_PATH)
    merged = existing
    if args.merge:
        incoming = read_jsonl(args.merge)
        if incoming:
            merged = dedup_entries(existing, incoming)
            if not args.dry_run:
                write_jsonl_atomic(QUEUE_PATH, merged)
            log(f"MERGED {len(incoming)} entries from {args.merge} (queue size: {len(merged)})")

    if args.merge_only or not merged:
        return 0

    token = load_token()
    remaining = drain(merged, token, dry_run=args.dry_run, max_per_run=args.max_per_run)
    if not args.dry_run:
        write_jsonl_atomic(QUEUE_PATH, remaining)
    log(f"TICK_DONE processed={min(len(merged), args.max_per_run)} remaining={len(remaining)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
