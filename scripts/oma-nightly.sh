#!/usr/bin/env bash
# oma-nightly.sh — Unattended nightly open-math-agents run on Azure VM lean-dev
#
# Schedule: 00:30 PT daily (02:30 CT in northcentralus / 08:30 UTC — off-peak for
# both Azure northcentralus and global GitHub traffic).
# Timing budget:
#   - 2h30m active problem-solving (00:30 -> 03:00 PT)
#   - 1h00m wrap-up buffer (--print-timeout 3h30m -> 04:00 PT)
#   - 3h45m outer timeout (04:15 PT) + EXIT trap deallocates lean-dev
#   - 05:00 PT existing Azure auto-shutdown (shutdown-computevm-lean-dev) as dead-man's switch
#
# Output: local log only (~/.local/state/oma-nightly/YYYY-MM-DD.log). No email / Pushover.
set -euo pipefail

export PATH="/root/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export HOME="/root"

VM_NAME="lean-dev"
VM_RG="RG-LEAN-DEV"
LOG_DIR="$HOME/.local/state/oma-nightly"
LOCK_FILE="/run/lock/oma-nightly.lock"

mkdir -p "$LOG_DIR" /run/lock
LOG="$LOG_DIR/$(date +%F).log"
exec >>"$LOG" 2>&1

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "[$(date -Is)] Another oma-nightly run is already active; exiting."
    exit 0
fi

echo "================================================================"
echo "[$(date -Is)] Starting oma-nightly run"

VM_STARTED=0
cleanup() {
    local rc=$?
    echo "[$(date -Is)] Cleanup triggered (exit=$rc); deallocating $VM_NAME..."
    if ! az vm deallocate --name "$VM_NAME" --resource-group "$VM_RG" >/dev/null 2>&1; then
        az vm deallocate --name "$VM_NAME" --resource-group "$VM_RG" --no-wait >/dev/null 2>&1 || true
    fi
    echo "[$(date -Is)] Deallocate complete. Run finished."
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

START_EPOCH=$(date +%s)
WRAP_EPOCH=$((START_EPOCH + 9000)) # +2h30m
WRAP_TIME=$(date -d "@$WRAP_EPOCH" "+%H:%M %Z")

read -r -d '' PROMPT <<EOF || true
Work on lean-dev (via ssh lean-dev) in ~/open-math-agents.
1. Sync upstream/main (git fetch upstream main --no-tags) and batch-scout newly merged zero-PR direct-proof statements (plus any unproved zero-PR leads in .oma/my_drafts/VM_HANDOFF.md) using a single script.
2. Efficiency rails:
   (a) Always verify 0 exact-title open PRs and absent on upstream/main before starting a target.
   (b) Cap each target at 3 distinct proof strategies (~15 min) before moving on.
   (c) Truncate verbose Lean/lake output to the last 40 lines.
   (d) Verify every solution with tools/oma.sh check (ACCEPTED), back up verified files to .oma/my_drafts/<id>.lean, branch cleanly off upstream/main with only the single target .lean file, and open PRs crediting @zazesty with Agent: antigravity and Model: Gemini 4 Neon (retry 502s with backoff).
   (e) Workflow-scope fallback: if git push to origin rejects commits touching .github/workflows/* due to missing workflow scope on the gh token, branch cleanly off origin/main instead (adding only the single target .lean file) and open the PR against lefttosolve2/open-math-agents:main.
3. Time budget: stop starting new targets by ${WRAP_TIME} (2h30m from start). Use the remaining wrap-up window to finish verifying, backing up, pushing, and opening PRs for any in-progress solution, then reset the working tree to main and output a concise summary of PRs opened, drafts saved, and leads skipped. Do not email or send notifications.
EOF

echo "[$(date -Is)] Launching agy (gemini-4-neon-medium, wrap-up cue at $WRAP_TIME, print-timeout 3h30m)..."
set +e
timeout 3h45m /root/astra-config/scripts/agy-wrapper.sh \
    -p "$PROMPT" \
    --model gemini-4-neon-medium \
    --print-timeout 3h30m \
    --output-format text
AGY_RC=$?
set -e
echo "[$(date -Is)] agy exited with code $AGY_RC."
