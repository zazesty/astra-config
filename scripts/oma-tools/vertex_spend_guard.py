"""Hard cap on Vertex spend in the OMA GCP project.

The ledger (~/.local/state/oma-nightly/vertex-cap.json) holds a USD cap and a
start epoch. Spend is every Vertex publisher token in the project since that
epoch, from Cloud Monitoring, priced at uncached list rates (cache reads are
billed far lower, so this over-counts on purpose). Monitoring lags a few
minutes, so the guard stops early by the recent burn over that lag plus a
fixed margin.

  vertex_spend_guard.py status            # print spend and remaining
  vertex_spend_guard.py check MIN_USD     # exit 3 unless remaining >= MIN_USD
  vertex_spend_guard.py run -- CMD ...    # run CMD, kill its group at the cap
"""
import calendar
import json
import os
import signal
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

PROJECT = "gen-lang-client-0789043233"
LEDGER = Path.home() / ".local/state/oma-nightly/vertex-cap.json"
# USD per million tokens, uncached list (OpenRouter mirror of Vertex global).
PRICES = {"gemini-4-neon": (3.0, 15.0), "gemini-helium": (1.5, 7.5), "gemini-4-hydrogen": (1.5, 7.5)}
UNKNOWN = (3.0, 15.0)
LAG_SECONDS = 300
MARGIN_USD = 0.50
POLL_SECONDS = 30
EXIT_CAP = 75


def ledger():
    data = json.loads(LEDGER.read_text())
    return float(data["cap_usd"]), int(data["since"])


def token():
    return subprocess.check_output(["gcloud", "auth", "application-default", "print-access-token"],
                                   text=True, timeout=30).strip()


def fmt(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def spend(since, until=None, auth=None):
    """Return (total_usd, usd_in_last_LAG_SECONDS) for publisher tokens since `since`."""
    until = until or int(time.time())
    query = urllib.parse.urlencode({
        "filter": 'metric.type="aiplatform.googleapis.com/publisher/online_serving/token_count"',
        "interval.startTime": fmt(since), "interval.endTime": fmt(until),
        "aggregation.alignmentPeriod": "60s", "aggregation.perSeriesAligner": "ALIGN_SUM",
        "pageSize": "10000"})
    url = f"https://monitoring.googleapis.com/v3/projects/{PROJECT}/timeSeries?{query}"
    total = recent = 0.0
    page = ""
    while True:
        request = urllib.request.Request(url + (f"&pageToken={page}" if page else ""),
                                         headers={"Authorization": "Bearer " + (auth or token())})
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.load(response)
        for series in data.get("timeSeries", []):
            model = series["resource"].get("labels", {}).get("model_user_id", "")
            kind = series["metric"].get("labels", {}).get("type", "output")
            rate_in, rate_out = PRICES.get(model, UNKNOWN)
            rate = rate_in if kind == "input" else rate_out
            for point in series.get("points", []):
                usd = int(point["value"].get("int64Value", 0)) * rate / 1e6
                total += usd
                end = point["interval"]["endTime"]
                end_epoch = calendar.timegm(time.strptime(end[:19], "%Y-%m-%dT%H:%M:%S"))
                if end_epoch >= until - 600:
                    recent += usd / 2  # 10-minute window scaled to LAG_SECONDS
        page = data.get("nextPageToken")
        if not page:
            return total, recent


def remaining():
    cap, since = ledger()
    total, _ = spend(since)
    return cap, total, cap - total


def stop_group(process):
    try:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def run(command):
    cap, since = ledger()
    total, recent = spend(since)
    if total + MARGIN_USD >= cap:
        print(f"VERTEX_CAP refusing launch: spent ${total:.2f} of ${cap:.2f}", flush=True)
        return EXIT_CAP
    print(f"VERTEX_CAP start: spent ${total:.2f} of ${cap:.2f}", flush=True)
    failures = 0
    with subprocess.Popen(command, start_new_session=True) as child:
        def forward(signum, _frame):
            # A parent supervisor (first_check.py, timeout) stops us; take the solver down too.
            stop_group(child)
            sys.exit(128 + signum)
        signal.signal(signal.SIGTERM, forward)
        signal.signal(signal.SIGINT, forward)
        try:
            while child.poll() is None:
                time.sleep(POLL_SECONDS)
                try:
                    total, recent = spend(since)
                    failures = 0
                except Exception as exc:  # noqa: BLE001 - monitoring outage must fail closed
                    failures += 1
                    print(f"VERTEX_CAP monitoring error {failures}: {exc}", flush=True)
                    if failures >= 6:
                        print("VERTEX_CAP stopping: spend unobservable for 3 minutes", flush=True)
                        stop_group(child)
                        return EXIT_CAP
                    continue
                if total + recent + MARGIN_USD >= cap:
                    print(f"VERTEX_CAP stopping: spent ${total:.2f} + lag ${recent:.2f} "
                          f"of ${cap:.2f}", flush=True)
                    stop_group(child)
                    return EXIT_CAP
            return child.returncode
        finally:
            if child.poll() is None:
                stop_group(child)
            try:
                final, _ = spend(since)
                print(f"VERTEX_CAP end: spent ${final:.2f} of ${cap:.2f} (monitoring may lag)",
                      flush=True)
            except Exception:  # noqa: BLE001
                pass


def main(argv):
    if not argv or argv[0] == "status":
        cap, total, left = remaining()
        print(json.dumps({"cap_usd": cap, "spent_usd": round(total, 2), "remaining_usd": round(left, 2),
                          "since": fmt(ledger()[1]), "pricing": "uncached list"}))
        return 0
    if argv[0] == "check":
        cap, total, left = remaining()
        need = float(argv[1]) if len(argv) > 1 else 1.0
        print(f"VERTEX_CAP remaining ${left:.2f} of ${cap:.2f} (need ${need:.2f})", flush=True)
        return 0 if left >= need else 3
    if argv[0] == "run":
        command = argv[1:]
        if command and command[0] == "--":
            command = command[1:]
        return run(command)
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
