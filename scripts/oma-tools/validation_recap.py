"""Print the short OMA test recap to the local run log and send via Photon by default."""

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

DRAIN_OPENED = re.compile(r"^\[[^\n]+\] OPENED \S+ -> #(\d+)\b", re.M)
MODEL_START = re.compile(r"^\[([^\]]+)\] Launching (?:agy(?:-gcp)?|codex|hydrogen)\b", re.M)
MODEL_END = re.compile(r"^\[([^\]]+)\] (?:agy(?:-gcp)?|codex|hydrogen) exited with code \d+", re.M)


def model_seconds(text: str) -> float | None:
    starts, ends = MODEL_START.findall(text), MODEL_END.findall(text)
    if not starts or not ends:
        return None
    try:
        seconds = (datetime.fromisoformat(ends[-1]) - datetime.fromisoformat(starts[-1])).total_seconds()
    except (TypeError, ValueError):
        return None
    return seconds if seconds > 0 else None


def published_files(log_path, text):
    """Join this run's submission events to confirmed PRs after pruning."""
    events = log_path.with_name(log_path.name + ".events.jsonl")
    if not events.exists():
        events = log_path.parent / "submission-events.jsonl"
    starts = MODEL_START.findall(text)
    ends = MODEL_END.findall(text)
    if not (starts and ends and events.exists()):
        return None
    try:
        start, end = (datetime.fromisoformat(t).timestamp() for t in (starts[-1], ends[-1]))
        published, branches = set(), set()
        for line in events.read_text().splitlines():
            event = json.loads(line)
            if not start <= datetime.fromisoformat(event["at"]).timestamp() < end + 1:
                continue
            if event.get("branch"):
                branches.add(event["branch"])
            if event.get("status") == "opened" and event.get("url"):
                published.update(event["ids"])
        drain = log_path.parent / "pr-drain.log"
        if drain.exists():
            for line in drain.read_text().splitlines():
                if "] OMA_PUBLISHED " not in line:
                    continue
                at, data = line.split("] OMA_PUBLISHED ", 1)
                if datetime.fromisoformat(at[1:]).timestamp() < start:
                    continue
                row = json.loads(data)
                if row["branch"] in branches:
                    published.update(Path(path).stem for path in row["files"])
        return published
    except (OSError, ValueError, TypeError, KeyError):
        return None


def message(log_path: Path, exit_code: int) -> str:
    text = log_path.read_text(encoding="utf-8", errors="replace")
    timing = {}
    for line in reversed(text.splitlines()):
        if line.startswith("OMA_TIMING "):
            try:
                timing = json.loads(line.removeprefix("OMA_TIMING "))
            except ValueError:
                continue
            break
    vm_deallocated = "power after cleanup: PowerState/deallocated" in text
    if exit_code and "error: Individual quota reached" in text:
        power = "VM deallocated" if vm_deallocated else "check VM power"
        return f"OMA test — solver quota reached. {timing.get('accepted', 'Unknown')} Lean passes. {power}."
    if exit_code == 124 and "OMA_ABORT" in text:
        power = "VM deallocated" if vm_deallocated else "check VM power"
        return f"OMA test — aborted. No confirmed full-problem Lean check within 5 minutes. {power}."
    if exit_code not in (0, 3):
        return f"OMA test — FAILURE. Exit {exit_code}. See {log_path.name}."

    receipts = timing.get("accepted")
    observed = set(DRAIN_OPENED.findall(text))
    observed.update(url.rsplit("/", 1)[-1] for url in timing.get("opened_prs", []))
    prs = len(observed) if observed or "opened_prs" in timing else None
    warmup_failed = "OMA_WARMUP unavailable" in text
    scout_failed = '"status":"preflight_failed"' in text
    status = "SUCCESS" if exit_code == 0 and receipts and prs and vm_deallocated and not (warmup_failed or scout_failed) else "MIXED"
    seconds = model_seconds(text)
    files = published_files(log_path, text)
    if seconds and files is not None:
        rate = len(files) * 3600 / seconds
        if rate < 63 or timing.get("first_check_seconds") is None or timing["first_check_seconds"] > 300:
            status = "MIXED"
        return f"OMA test — {status}. {receipts} Lean passes, {len(files)} published ({rate:.1f}/hour including wrap-up)."
    pace = f"{receipts * 3600 / seconds:.0f} Lean proofs/hour" if seconds and receipts is not None else "Proof rate unavailable"
    visible_prs = f"{prs} {'PR' if prs == 1 else 'PRs'} opened" if prs is not None else "PR count unavailable"
    return f"OMA test — {status}. {pace}, {visible_prs}."


def send_photon(text: str) -> str:
    import post_run_report
    return post_run_report.send_photon(text)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", help="Path to OMA test log")
    parser.add_argument("code", type=int, help="Solver exit code")
    parser.add_argument("--quiet", action="store_true", help="Log only; skip Photon notification")
    args = parser.parse_args(argv)
    text = message(Path(args.log), args.code)
    print(text, flush=True)
    if not args.quiet:
        try:
            status = send_photon(text)
            print(f"OMA_PHOTON {status}", flush=True)
        except Exception as exc:
            print(f"OMA_PHOTON photon_err:{exc}", flush=True)


if __name__ == "__main__":
    main()
