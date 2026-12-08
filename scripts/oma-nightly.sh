#!/usr/bin/env bash
# oma-nightly.sh — Unattended nightly open-math-agents run on Azure VM lean-dev
#
# Schedule: 00:30 PT daily (02:30 CT in northcentralus / 08:30 UTC — off-peak for
# both Azure northcentralus and global GitHub traffic).
# Timing budget (2026-12-06, 2h active tiered oma-tools pipeline):
#   - 2h00m active problem-solving (00:30 -> 02:30 PT):
#       Phase 1: deterministic pointsV2 scan + zero-token Lean tactic pre-pass
#       Phase 2: Sweep 1 — Vertex Hydrogen (agy-gcp, ~55m, fresh context/target)
#       Phase 3: Sweep 2 — AI Pro Neon Medium (agy, ~65m, escalated >=35 pt targets)
#   - 1h00m wrap-up buffer -> 03:30 PT
#   - 3h15m outer timeout (195m -> 03:45 PT) + EXIT trap deallocates lean-dev
#   - 04:30 PT Azure auto-shutdown (shutdown-computevm-lean-dev) as dead-man's switch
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
DRAIN_SCRIPT="/root/astra-config/scripts/oma-pr-drain.py"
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
    echo "[$(date -Is)] Cleanup triggered (exit=$rc); deallocating $VM_NAME..."
    if ! az vm deallocate --name "$VM_NAME" --resource-group "$VM_RG" >/dev/null 2>&1; then
        az vm deallocate --name "$VM_NAME" --resource-group "$VM_RG" --no-wait >/dev/null 2>&1 || true
    fi
    echo "[$(date -Is)] Deallocate complete. Running immediate off-VM PR drain..."
    /usr/bin/python3 "$DRAIN_SCRIPT" || true
    echo "[$(date -Is)] Run finished."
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

# Sync lean-dev's gh OAuth token (capable of cross-repo PR creation) to local mode-600 env
# so off-VM oma-pr-drain.py does not fall back to ~/.git-credentials' fine-grained PAT (403).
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

echo "[$(date -Is)] Launching oma-tools/orchestrate.py (2h active: prepass -> Vertex Hydrogen 55m -> AI Pro Neon 65m, 195m outer timeout)..."
set +e
timeout 195m /usr/bin/python3 /root/astra-config/scripts/oma-tools/orchestrate.py \
    --total-active-minutes 120 \
    --hydrogen-minutes 55 \
    --prepass-targets 15 \
    --prepass-seconds 120 \
    --hydrogen-model gemini-4-hydrogen-medium \
    --neon-model gemini-4-neon-medium \
    --hydrogen-cap-min 10 \
    --neon-cap-min 12 \
    --hydrogen-batch-size 6 \
    --neon-batch-size 5 \
    --neon-min-points 20
AGY_RC=$?
set -e
echo "[$(date -Is)] oma-tools orchestrator exited with code $AGY_RC."
