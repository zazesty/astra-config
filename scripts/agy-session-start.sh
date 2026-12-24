#!/usr/bin/env bash
# Antigravity SessionStart hook — silent-when-green box radar.
# Emits strict SessionStart protojson on stdout; always exits 0 so it never blocks startup.
set -uo pipefail

cat >/dev/null || true

/usr/bin/python3 - <<'PY'
import datetime as dt
import json
import os
import subprocess
from pathlib import Path

signals = []

drift_alert = Path(os.environ.get("ASTRA_DRIFT_ALERT", "/root/.astra-drift.alert"))
if drift_alert.is_file():
    text = drift_alert.read_text(encoding="utf-8", errors="replace").strip()
    if text:
        signals.append("DRIFT ALERT:\n" + text)

restart_alert = Path(os.environ.get("GROK_RESTART_ALERT", "/root/.grok-mcp-restart.alert"))
if restart_alert.is_file():
    text = restart_alert.read_text(encoding="utf-8", errors="replace").strip()
    if text:
        signals.append("MCP RESTART ALERT:\n" + text)

try:
    proc = subprocess.run(
        ["systemctl", "--failed", "--no-legend", "--plain"],
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
    )
    failed = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    if failed:
        signals.append("FAILED SYSTEMD UNITS:\n" + "\n".join(failed))
except Exception:
    pass

runs_path = Path(os.environ.get("FV_RUNS_JSONL", "/root/.local/state/fv-nightly/runs.jsonl"))
if runs_path.is_file():
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=24)
    recent_issues = []
    for raw in runs_path.read_text(encoding="utf-8", errors="replace").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            row = json.loads(raw)
            ts_str = str(row.get("ts") or "")
            ts = dt.datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            if ts < cutoff:
                continue
            status = str(row.get("status") or "")
            summary = str(row.get("summary") or "")
            if status != "ok" or "blocked" in summary.lower():
                recent_issues.append(f"- {ts_str[:16]} status={status}: {summary[:140]}")
        except Exception:
            continue
    if recent_issues:
        signals.append("RECENT FV-NIGHTLY ISSUES (24h):\n" + "\n".join(recent_issues[-2:]))

if not signals:
    print("{}")
else:
    msg = (
        "[Astra SessionStart Radar — actionable box signals]\n\n"
        + "\n\n".join(signals)
        + "\n\nNote: auto-sweep free kaizen (§1b) when safe and offer 1–2 concise high-leverage follow-ups."
    )
    print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}))
PY

exit 0
