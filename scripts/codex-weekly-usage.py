#!/usr/bin/env python3
"""Email a weekly Plus usage calibration using the signed-in Codex meter."""

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import selectors
import subprocess
import time
from zoneinfo import ZoneInfo

SCRIPTS = Path(__file__).resolve().parent
PACIFIC = ZoneInfo("America/Los_Angeles")
WEEKLY_MINUTES = 10080
METRICS = Path("/var/lib/oma-eval/metrics.jsonl")


def rate_limits():
    command = [str(SCRIPTS / "codex-wrapper.sh"), "app-server"]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process, selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        buffer = b""
        deadline = time.monotonic() + 20

        def request(method, request_id=None, params=None):
            message = {"jsonrpc": "2.0", "method": method}
            if request_id is not None:
                message["id"] = request_id
            if params is not None:
                message["params"] = params
            process.stdin.write(json.dumps(message).encode() + b"\n")
            process.stdin.flush()

        def receive(request_id):
            nonlocal buffer
            while True:
                if b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    message = json.loads(line)
                    if message.get("id") == request_id:
                        if "error" in message:
                            raise RuntimeError("Codex account usage endpoint returned an error")
                        return message["result"]
                    continue
                if not selector.select(max(0, deadline - time.monotonic())):
                    raise TimeoutError("Codex account usage lookup timed out")
                data = os.read(process.stdout.fileno(), 65536)
                if not data:
                    raise RuntimeError("Codex account usage endpoint closed")
                buffer += data

        try:
            request("initialize", 1, {"clientInfo": {"name": "astra-weekly-usage", "version": "1.0"}})
            receive(1)
            request("initialized")
            request("account/rateLimits/read", 2)
            return receive(2)["rateLimits"]
        finally:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()


def verifier_metrics(now):
    runs = []
    if METRICS.is_file():
        with METRICS.open() as stream:
            for line in stream:
                try:
                    run = json.loads(line)
                    when = dt.datetime.strptime(run["run"], "%Y-%m-%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc)
                    if now - dt.timedelta(days=7) <= when <= now and "reviewed" in run:
                        runs.append(run)
                except (ValueError, KeyError, TypeError):
                    continue
    return (len(runs), sum(run["reviewed"] for run in runs),
            sum(run.get("substantive", 0) for run in runs))


def report(now, minimum_free, limits, metrics):
    subject = "ChatGPT Plus / Codex weekly usage"
    lines = ["Weekly allowance", ""]
    weekly = next((window for window in (limits.get("primary"), limits.get("secondary"))
                   if isinstance(window, dict) and window.get("windowDurationMins") == WEEKLY_MINUTES), None)
    used = weekly.get("usedPercent") if weekly else None
    if limits.get("planType") == "plus" and type(used) in (int, float) and 0 <= used <= 100:
        remaining = 100 - used
        lines.append(f"{remaining:g}% remaining ({used:g}% used) on the Plus weekly allowance.")
        if reset := weekly.get("resetsAt"):
            reset_at = dt.datetime.fromtimestamp(reset, tz=PACIFIC).strftime("%a %b %d at %I:%M %p %Z")
            lines.append(f"Next reset {reset_at}.")
        if remaining > minimum_free:
            lines.append(f"Great — more than {minimum_free}% remains. Keep the current cadence.")
        else:
            subject += " [LOW HEADROOM]"
            lines.append(f"Alter the cadence — {minimum_free}% or less remains. Defer optional troubleshooting "
                         "or shorten the verifier until the allowance resets.")
    else:
        subject += " [CHECK USAGE]"
        lines.append("A current Plus weekly percentage was unavailable. Check ChatGPT Settings → Usage.")
    count, reviewed, substantive = metrics
    lines.extend([
        "", "Left to Solve verifier in the last seven days",
        f"{count} completed runs, {reviewed} reviews, {substantive} with substantive evidence.",
        "The usage meter also includes other activity on the same ChatGPT allowance.",
        "", f"If more than {minimum_free}% remains, great. At {minimum_free}% or less, alter the cadence.",
        "Usage dashboard https://chatgpt.com/codex/settings/usage",
    ])
    return subject, "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--minimum-free", type=int, default=15, choices=range(1, 100), metavar="PERCENT")
    parser.add_argument("--not-before", type=dt.date.fromisoformat)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    now = dt.datetime.now(PACIFIC)
    if args.not_before and now.date() < args.not_before:
        return 0
    try:
        limits = rate_limits()
    except (OSError, KeyError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Usage meter unavailable ({type(error).__name__})", flush=True)
        limits = {}
    subject, body = report(now, args.minimum_free, limits, verifier_metrics(now))
    if args.dry_run:
        print(subject + "\n\n" + body)
        return 0
    result = subprocess.run([str(SCRIPTS / "notify-email.sh"), subject], input=body, text=True,
                            capture_output=True, timeout=30)
    if result.returncode or "notify-email: sent (" not in result.stdout:
        print(result.stderr.strip() or "Weekly usage email was not accepted by the notifier")
        return 1
    print("Weekly usage email sent")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
