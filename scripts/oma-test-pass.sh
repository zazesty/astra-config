#!/usr/bin/env bash
# oma-test-pass.sh — Detached 1-hour live test pass for oma-nightly/oma-tools.
#
# Self-detaches into a transient systemd unit via systemd-run if invoked from
# an interactive shell/CLI (so SSH drops or CLI exits cannot kill the run or
# drop its completion callback).
#
# Usage:
#   oma-test-pass.sh [--minutes 60] [--hydrogen-minutes 28] [--notify-hermes]
set -euo pipefail

TOTAL_MIN=60
HYDROGEN_MIN=28
NOTIFY_HERMES=0

while [ $# -gt 0 ]; do
    case "$1" in
        --minutes) TOTAL_MIN="$2"; shift 2 ;;
        --hydrogen-minutes) HYDROGEN_MIN="$2"; shift 2 ;;
        --notify-hermes) NOTIFY_HERMES=1; shift ;;
        *) echo "Unknown arg: $1" >&2; exit 2 ;;
    esac
done

# Self-detach into systemd if not already inside a systemd unit
if [ -z "${INVOCATION_ID:-}" ]; then
    UNIT="oma-test-pass-$(date +%Y%m%d-%H%M%S)"
    ARGS=(--minutes "$TOTAL_MIN" --hydrogen-minutes "$HYDROGEN_MIN")
    if [ "$NOTIFY_HERMES" -eq 1 ]; then
        ARGS+=(--notify-hermes)
    fi
    systemd-run \
        --unit="$UNIT" \
        --description="Detached OMA ${TOTAL_MIN}m live test pass" \
        --property=TimeoutStartSec=infinity \
        --collect \
        /bin/bash /root/astra-config/scripts/oma-test-pass.sh "${ARGS[@]}"
    echo "Detached as systemd unit: $UNIT (check: systemctl status $UNIT)"
    exit 0
fi

export PATH="/root/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export HOME="/root"

VM_NAME="lean-dev"
VM_RG="RG-LEAN-DEV"
LOG_DIR="$HOME/.local/state/oma-nightly"
LOCK_FILE="/run/lock/oma-nightly.lock"
DRAIN_SCRIPT="/root/astra-config/scripts/oma-pr-drain.py"
LOG="$LOG_DIR/test-$(date +%F-%H%M%S).log"

mkdir -p "$LOG_DIR" /run/lock
exec >>"$LOG" 2>&1

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "[$(date -Is)] Another oma-nightly run is already active; exiting."
    exit 1
fi

echo "================================================================"
echo "[$(date -Is)] Starting detached ${TOTAL_MIN}m live test pass (unit=${UNIT:-systemd}, log=$LOG)"

VM_STARTED=0
AGY_RC=1

send_hermes_result() {
    if [ "$NOTIFY_HERMES" -ne 1 ]; then
        return 0
    fi
    /usr/bin/python3 - "$LOG" "$AGY_RC" <<'PY' || true
import re, sys, urllib.request
from pathlib import Path

log_path = Path(sys.argv[1])
agy_rc = int(sys.argv[2])
text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""

has_summary = bool(re.search(r"SUMMARY:\s*total_solved=\d+", text))
has_traceback = "Traceback (most recent call last)" in text
has_ssh_err = "ERROR: SSH to lean-dev did not come up" in text
has_scan_fail = ("WARN: scanner (hydrogen) failed" in text) or ("WARN: scanner (neon) failed" in text)

success = (agy_rc == 0) and has_summary and (not has_traceback) and (not has_ssh_err) and (not has_scan_fail)

rank = None
if success:
    try:
        req = urllib.request.Request(
            "https://lefttosolve.com/contributors",
            headers={"User-Agent": "astra-oma-test-pass"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            html = resp.read().decode("utf-8", errors="replace")
        m = re.search(r'\\?"rank\\?"\s*:\s*(\d+)\s*,\s*\\?"handle\\?"\s*:\s*\\?"zazesty\\?"', html, re.I)
        if m:
            rank = m.group(1)
    except Exception as e:
        print(f"[hermes] rank fetch error: {e}", flush=True)

if success and rank:
    m_sum = re.search(r"SUMMARY:\s*(.+)$", text, re.M)
    summary = m_sum.group(1).strip() if m_sum else ""
    msg = f"OMA test done ({summary}) | rank {rank}/500"
elif success:
    msg = "OMA test done (rank unavailable)"
else:
    msg = "OMA test failed — check log"

sys.path.insert(0, "/root/astra-config/budget-bot")
from budget_bot.photon_asks import send_photon_text
ok, detail = send_photon_text(msg)
print(f"[hermes] sent={ok} detail={detail} msg={msg!r}", flush=True)
PY
}

cleanup() {
    local rc=$?
    if [ "$VM_STARTED" -eq 1 ]; then
        local pulled="$LOG_DIR/pulled_pending_prs.jsonl"
        rm -f "$pulled"
        if scp -q -o ConnectTimeout=10 -o BatchMode=yes \
            "$VM_NAME:~/open-math-agents/.oma/my_drafts/pending_prs.jsonl" "$pulled" 2>/dev/null; then
            if [ -s "$pulled" ]; then
                echo "[$(date -Is)] Pulled pending_prs.jsonl from $VM_NAME; merging into zaz-astra queue..."
                if /usr/bin/python3 "$DRAIN_SCRIPT" --merge "$pulled" --merge-only; then
                    ssh -o ConnectTimeout=10 -o BatchMode=yes "$VM_NAME" \
                        'rm -f ~/open-math-agents/.oma/my_drafts/pending_prs.jsonl' 2>/dev/null || true
                fi
            fi
            rm -f "$pulled"
        fi
    fi
    echo "[$(date -Is)] Cleanup triggered (exit=$rc, agy_rc=$AGY_RC); deallocating $VM_NAME..."
    if ! az vm deallocate --name "$VM_NAME" --resource-group "$VM_RG" >/dev/null 2>&1; then
        az vm deallocate --name "$VM_NAME" --resource-group "$VM_RG" --no-wait >/dev/null 2>&1 || true
    fi
    echo "[$(date -Is)] Deallocate complete. Running immediate off-VM PR drain..."
    /usr/bin/python3 "$DRAIN_SCRIPT" || true
    echo "[$(date -Is)] Sending Hermes completion message..."
    send_hermes_result
    echo "[$(date -Is)] Detached test pass finished."
}
trap cleanup EXIT

echo "[$(date -Is)] Booting Azure VM $VM_NAME ($VM_RG)..."
az vm start --name "$VM_NAME" --resource-group "$VM_RG" >/dev/null
VM_STARTED=1

SSH_OK=0
for i in $(seq 1 24); do
    if ssh -o ConnectTimeout=5 -o BatchMode=yes "$VM_NAME" 'true' 2>/dev/null; then
        SSH_OK=1
        break
    fi
    sleep 5
done
if [ "$SSH_OK" -ne 1 ]; then
    echo "[$(date -Is)] ERROR: SSH to $VM_NAME did not come up within 120s."
    exit 1
fi
echo "[$(date -Is)] SSH ready on $VM_NAME."

GH_ENV_PATH="$LOG_DIR/github.env"
VM_GH_TOKEN=$(ssh -o ConnectTimeout=10 -o BatchMode=yes "$VM_NAME" 'gh auth token 2>/dev/null || true' 2>/dev/null | tr -d '\r\n' || true)
if [ -n "$VM_GH_TOKEN" ] && [[ ! "$VM_GH_TOKEN" =~ [[:space:]] ]]; then
    CUR_GH_TOKEN=""
    if [ -f "$GH_ENV_PATH" ]; then
        CUR_GH_TOKEN=$(sed -n 's/^OMA_GITHUB_TOKEN=//p' "$GH_ENV_PATH" 2>/dev/null | head -n1 || true)
    fi
    if [ "$VM_GH_TOKEN" != "$CUR_GH_TOKEN" ]; then
        (
            umask 077
            TMP_ENV="$GH_ENV_PATH.tmp.$$"
            printf 'OMA_GITHUB_TOKEN=%s\n' "$VM_GH_TOKEN" >"$TMP_ENV"
            chmod 600 "$TMP_ENV"
            mv -f "$TMP_ENV" "$GH_ENV_PATH"
        )
        echo "[$(date -Is)] Synced GitHub OAuth token from $VM_NAME to github.env."
    fi
fi
unset VM_GH_TOKEN CUR_GH_TOKEN

OUTER_MIN=$((TOTAL_MIN + 25))
echo "[$(date -Is)] Launching oma-tools/orchestrate.py (${TOTAL_MIN}m active: prepass -> Hydrogen ${HYDROGEN_MIN}m -> Neon, ${OUTER_MIN}m outer timeout)..."
set +e
timeout "${OUTER_MIN}m" /usr/bin/python3 /root/astra-config/scripts/oma-tools/orchestrate.py \
    --total-active-minutes "$TOTAL_MIN" \
    --hydrogen-minutes "$HYDROGEN_MIN" \
    --prepass-targets 15 \
    --prepass-seconds 120 \
    --hydrogen-model gemini-4-hydrogen-medium \
    --neon-model gemini-4-neon-medium \
    --hydrogen-cap-min 8 \
    --neon-cap-min 10 \
    --hydrogen-batch-size 6 \
    --neon-batch-size 5 \
    --neon-min-points 20
AGY_RC=$?
set -e
echo "[$(date -Is)] oma-tools orchestrator exited with code $AGY_RC."
exit "$AGY_RC"
