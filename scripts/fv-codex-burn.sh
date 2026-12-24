#!/usr/bin/env bash
# fv-codex-burn.sh — Run fv-nightly.sh with Codex in a detached loop until Plus weekly quota <= TARGET_REMAINING%.
set -euo pipefail

export PATH="/root/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export HOME="/root"

TARGET_REMAINING="${TARGET_REMAINING:-5}"
CODEX_CUTOFF_DATE="${CODEX_CUTOFF_DATE:-2027-01-11}"
MAX_CONSECUTIVE_FAILS="${MAX_CONSECUTIVE_FAILS:-3}"
LOG_DIR="$HOME/.local/state/fv-nightly"
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/codex-burn-$(date +%F-%H%M).log"
exec >>"$LOG" 2>&1

notify_photon() {
    local msg="$1"
    if [[ -x /root/astra-config/scripts/notify-photon.sh ]]; then
        /root/astra-config/scripts/notify-photon.sh "$msg" >/dev/null 2>&1 || true
    elif [[ -x /root/astra-config/budget-bot/send-photon.sh ]]; then
        /root/astra-config/budget-bot/send-photon.sh "$msg" >/dev/null 2>&1 || true
    fi
}

read_codex_quota() {
    /usr/bin/python3 - <<'PY'
import importlib.util, json, time
spec = importlib.util.spec_from_file_location("cwu", "/root/astra-config/scripts/codex-weekly-usage.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
limits = mod.rate_limits()
weekly = None
primary = None
for w in (limits.get("primary"), limits.get("secondary")):
    if not isinstance(w, dict):
        continue
    if w.get("windowDurationMins") == 10080:
        weekly = w
    else:
        primary = w
w_rem = 100.0 - float(weekly["usedPercent"]) if weekly and weekly.get("usedPercent") is not None else -1.0
p_rem = 100.0 - float(primary["usedPercent"]) if primary and primary.get("usedPercent") is not None else 100.0
p_reset = int(primary.get("resetsAt") or 0) if primary else 0
print(json.dumps({"weekly_remaining": round(w_rem, 2), "primary_remaining": round(p_rem, 2), "primary_reset": p_reset}))
PY
}

TOTAL_RUNS=0
CONSECUTIVE_FAILS=0
FINISH_REASON="unknown"

cleanup() {
    local rc=$?
    echo "[$(date -Is)] fv-codex-burn exiting (rc=$rc, runs=$TOTAL_RUNS, reason=$FINISH_REASON)"
    notify_photon "fv-codex-burn finished (${FINISH_REASON}) after ${TOTAL_RUNS} run(s). Log: ${LOG}"
}
trap cleanup EXIT

echo "================================================================"
echo "[$(date -Is)] Starting fv-codex-burn (target weekly remaining <= ${TARGET_REMAINING}%)"

while true; do
    TODAY_PT="$(TZ=America/Los_Angeles date +%F)"
    if [[ "$TODAY_PT" > "$CODEX_CUTOFF_DATE" ]]; then
        FINISH_REASON="cutoff_reached_${CODEX_CUTOFF_DATE}"
        echo "[$(date -Is)] Hard cutoff date ${CODEX_CUTOFF_DATE} passed (today=${TODAY_PT}). Stopping."
        exit 0
    fi

    QJSON="$(read_codex_quota || echo '{"weekly_remaining": -1, "primary_remaining": 100, "primary_reset": 0}')"
    W_REM="$(printf '%s' "$QJSON" | /usr/bin/python3 -c 'import json,sys; print(json.load(sys.stdin)["weekly_remaining"])')"
    P_REM="$(printf '%s' "$QJSON" | /usr/bin/python3 -c 'import json,sys; print(json.load(sys.stdin)["primary_remaining"])')"
    P_RESET="$(printf '%s' "$QJSON" | /usr/bin/python3 -c 'import json,sys; print(json.load(sys.stdin)["primary_reset"])')"

    echo "[$(date -Is)] Codex quota: weekly_remaining=${W_REM}% primary_remaining=${P_REM}%"

    if /usr/bin/python3 -c "import sys; sys.exit(0 if float(sys.argv[1]) < 0 else 1)" "$W_REM"; then
        FINISH_REASON="quota_read_failed"
        echo "[$(date -Is)] ERROR: Could not read Codex weekly quota; aborting."
        exit 1
    fi

    if /usr/bin/python3 -c "import sys; sys.exit(0 if float(sys.argv[1]) <= float(sys.argv[2]) else 1)" "$W_REM" "$TARGET_REMAINING"; then
        FINISH_REASON="target_reached_${W_REM}pct_left"
        echo "[$(date -Is)] Target reached (${W_REM}% <= ${TARGET_REMAINING}%). Done!"
        exit 0
    fi

    # If the 5-hour rolling window is nearly exhausted (<= 3% left), sleep until it resets.
    if /usr/bin/python3 -c "import sys; sys.exit(0 if float(sys.argv[1]) <= 3.0 else 1)" "$P_REM"; then
        NOW="$(date +%s)"
        SLEEP_SEC=$(( P_RESET - NOW + 90 ))
        if [[ "$SLEEP_SEC" -lt 120 ]]; then SLEEP_SEC=300; fi
        if [[ "$SLEEP_SEC" -gt 18600 ]]; then SLEEP_SEC=18600; fi
        echo "[$(date -Is)] 5-hour window near cap (${P_REM}% left); sleeping ${SLEEP_SEC}s until reset..."
        sleep "$SLEEP_SEC"
        continue
    fi

    if ! flock -n /run/lock/fv-nightly.lock true 2>/dev/null; then
        echo "[$(date -Is)] /run/lock/fv-nightly.lock is held; waiting 60s before retry..."
        sleep 60
        continue
    fi

    TOTAL_RUNS=$((TOTAL_RUNS + 1))
    echo "[$(date -Is)] Starting fv-nightly run #${TOTAL_RUNS} (runner=codex)..."
    set +e
    /root/astra-config/scripts/fv-nightly.sh --runner codex
    RC=$?
    set -e
    echo "[$(date -Is)] fv-nightly run #${TOTAL_RUNS} exited with rc=${RC}"

    if [[ "$RC" -ne 0 && "$RC" -ne 124 ]]; then
        CONSECUTIVE_FAILS=$((CONSECUTIVE_FAILS + 1))
        if [[ "$CONSECUTIVE_FAILS" -ge "$MAX_CONSECUTIVE_FAILS" ]]; then
            FINISH_REASON="aborted_${CONSECUTIVE_FAILS}_consecutive_failures"
            echo "[$(date -Is)] Stopping after ${CONSECUTIVE_FAILS} consecutive failures."
            exit 1
        fi
    else
        CONSECUTIVE_FAILS=0
    fi

    sleep 30
done
