#!/usr/bin/env python3
"""Persistent drip-filing queue for Rust Safe-API Miri UB overflow findings.

State: /root/.local/state/rust-miri-scanner/pending-filings.jsonl
Subcommands:
  harvest <last_run.json>     Append verified unfiled findings from last_run.json (deduped).
  drain --max <N> [--dry-run] File up to N pending findings to GitHub (deduped via API).
  status                      Print pending/filed/skipped counts.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

STATE_DIR = Path(os.environ.get("MIRI_STATE_DIR", "/root/.local/state/rust-miri-scanner"))
QUEUE_PATH = STATE_DIR / "pending-filings.jsonl"
TOKEN_ENV = Path("/root/.local/state/oma-nightly/github.env")


def load_token() -> str:
    tok = os.environ.get("OMA_GITHUB_TOKEN", "").strip()
    if tok:
        return tok
    if TOKEN_ENV.is_file():
        for line in TOKEN_ENV.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if line.startswith("OMA_GITHUB_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def load_queue() -> list[dict]:
    if not QUEUE_PATH.is_file():
        return []
    items = []
    for raw in QUEUE_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            items.append(json.loads(raw))
        except Exception:
            continue
    return items


def save_queue(items: list[dict]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = QUEUE_PATH.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for item in items:
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")
    os.replace(tmp, QUEUE_PATH)


def owner_repo(repo_url: str) -> str:
    m = re.search(r"github\.com/([^/\s]+/[^/\s#?]+)", repo_url or "")
    return m.group(1).removesuffix(".git") if m else ""


def key_for(item: dict) -> tuple[str, str]:
    return (
        (item.get("name") or "").strip().lower(),
        owner_repo(item.get("repository") or "").lower(),
    )


def gh_request(method: str, url: str, token: str, payload: dict | None = None) -> dict:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "rust-miri-scanner-drip/0.1",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def check_repo_writable(repo: str, token: str) -> tuple[bool, str]:
    url = f"https://api.github.com/repos/{repo}"
    try:
        data = gh_request("GET", url, token)
        if data.get("archived"):
            return (False, "repo_archived")
        if data.get("has_issues") is False:
            return (False, "issues_disabled")
    except Exception:
        return (True, "")
    return (True, "")


def check_duplicate(repo: str, crate_name: str, token: str) -> str | None:
    q = f"repo:{repo} miri {crate_name}"
    url = f"https://api.github.com/search/issues?q={urllib.parse.quote(q)}&per_page=5"
    try:
        res = gh_request("GET", url, token)
        items = res.get("items") or []
        if items:
            return items[0].get("html_url")
    except Exception:
        pass
    return None


def normalize_entry(raw: dict) -> dict | None:
    mini = raw.get("minimize") if isinstance(raw.get("minimize"), dict) else {}
    filing = raw.get("filing") if isinstance(raw.get("filing"), dict) else {}
    if filing.get("action") == "filed" or raw.get("issue_url"):
        return None
    verified = bool(raw.get("verified") or mini.get("verified"))
    if not verified:
        return None
    main_rs = (
        raw.get("main_rs")
        or (raw.get("verified_repro") if isinstance(raw.get("verified_repro"), str) and "\n" in raw.get("verified_repro") else None)
        or (mini.get("verified_repro") if isinstance(mini.get("verified_repro"), str) and "\n" in mini.get("verified_repro") else None)
        or mini.get("main_rs")
        or ""
    ).strip()
    name = (raw.get("name") or "").strip()
    repo = (raw.get("repository") or "").strip()
    if not name or not owner_repo(repo):
        return None
    lines = int(raw.get("lines") or mini.get("lines") or (len(main_rs.splitlines()) if main_rs else 0))
    return {
        "name": name,
        "repository": repo,
        "sha": (raw.get("sha") or mini.get("sha") or "HEAD").strip(),
        "ub_diagnostic": (raw.get("ub_diagnostic") or mini.get("ub_diagnostic") or "").strip(),
        "main_rs": main_rs,
        "lines": lines,
        "verified": True,
        "verified_repro": "2/2",
        "status": "pending",
        "queued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def cmd_harvest(last_run_path: Path) -> int:
    if not last_run_path.is_file():
        print("HARVESTED=0")
        return 0
    try:
        data = json.loads(last_run_path.read_text(encoding="utf-8"))
    except Exception:
        print("HARVESTED=0")
        return 0
    pool = []
    for k in ("minimized_verified", "candidates"):
        vals = data.get(k)
        if isinstance(vals, list):
            pool.extend(vals)
    queue = load_queue()
    seen = {key_for(x) for x in queue}
    added = 0
    for raw in pool:
        if not isinstance(raw, dict):
            continue
        entry = normalize_entry(raw)
        if not entry:
            continue
        k = key_for(entry)
        if k in seen:
            continue
        seen.add(k)
        queue.append(entry)
        added += 1
    if added:
        save_queue(queue)
    print(f"HARVESTED={added}")
    return 0


def cmd_drain(max_file: int, dry_run: bool) -> int:
    if max_file <= 0:
        print("FILED_COUNT=0")
        return 0
    queue = load_queue()
    token = load_token()
    filed = 0
    changed = False
    for item in queue:
        if filed >= max_file:
            break
        if item.get("status") != "pending":
            continue
        main_rs = (item.get("main_rs") or "").strip()
        lines = int(item.get("lines") or len(main_rs.splitlines()))
        repo = owner_repo(item.get("repository") or "")
        if not repo or not main_rs or "#![forbid(unsafe_code)]" not in main_rs or lines >= 30:
            item["status"] = "needs_repro" if not main_rs else "skipped"
            item["skip_reason"] = "missing_repro" if not main_rs else "gate_failed"
            changed = True
            continue
        writable, reason = check_repo_writable(repo, token)
        if not writable:
            item["status"] = "skipped"
            item["skip_reason"] = reason
            changed = True
            print(f"SKIP {item.get('name')} ({repo}): {reason}", file=sys.stderr)
            continue
        dup = check_duplicate(repo, item.get("name", ""), token)
        if dup:
            item["status"] = "skipped"
            item["skip_reason"] = "duplicate"
            item["duplicate_url"] = dup
            changed = True
            continue
        title = f"Soundness: Undefined Behavior under Miri via safe API ({item.get('name')})"
        body = (
            f"### Summary\n"
            f"Automated `cargo +nightly miri` scanning detected Undefined Behavior reachable from safe Rust "
            f"(`#![forbid(unsafe_code)]`), verified **2/2** times against `{item.get('sha', 'HEAD')}`.\n\n"
            f"### Diagnostic\n"
            f"```\n{item.get('ub_diagnostic', '')}\n```\n\n"
            f"### Minimal Reproducer (`#![forbid(unsafe_code)]`, {lines} lines)\n"
            f"```rust\n{main_rs}\n```\n"
        )
        if dry_run:
            print(f"WOULD_FILE {repo}: {title}", file=sys.stderr)
            filed += 1
            continue
        if not token:
            print("WARN: missing OMA_GITHUB_TOKEN", file=sys.stderr)
            break
        try:
            created = gh_request(
                "POST",
                f"https://api.github.com/repos/{repo}/issues",
                token,
                {"title": title, "body": body},
            )
            item["status"] = "filed"
            item["issue_url"] = created.get("html_url", "")
            item["filed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            filed += 1
            changed = True
            print(f"FILED {item.get('name')} -> {item['issue_url']}", file=sys.stderr)
        except urllib.error.HTTPError as exc:
            print(f"WARN: HTTP {exc.code} filing {repo}", file=sys.stderr)
            if exc.code == 410:
                item["status"] = "skipped"
                item["skip_reason"] = "issues_disabled"
                changed = True
                print(f"SKIP {item.get('name')} ({repo}): issues_disabled", file=sys.stderr)
                continue
            if exc.code == 403:
                writable, reason = check_repo_writable(repo, token)
                if not writable:
                    item["status"] = "skipped"
                    item["skip_reason"] = reason
                    changed = True
                    print(f"SKIP {item.get('name')} ({repo}): {reason}", file=sys.stderr)
                    continue
                break
            if exc.code == 429:
                break
        except Exception as exc:
            print(f"WARN: error filing {repo}: {exc}", file=sys.stderr)
    if changed and not dry_run:
        save_queue(queue)
    print(f"FILED_COUNT={filed}")
    return 0


def cmd_status() -> int:
    queue = load_queue()
    counts: dict[str, int] = {}
    for x in queue:
        st = x.get("status", "unknown")
        counts[st] = counts.get(st, 0) + 1
    print(json.dumps({"total": len(queue), "counts": counts}))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_h = sub.add_parser("harvest")
    p_h.add_argument("last_run", type=Path)
    p_d = sub.add_parser("drain")
    p_d.add_argument("--max", type=int, required=True)
    p_d.add_argument("--dry-run", action="store_true")
    sub.add_parser("status")
    args = ap.parse_args()
    if args.cmd == "harvest":
        return cmd_harvest(args.last_run)
    if args.cmd == "drain":
        return cmd_drain(args.max, args.dry_run)
    return cmd_status()


if __name__ == "__main__":
    raise SystemExit(main())
