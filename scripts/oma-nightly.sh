#!/usr/bin/env bash
# oma-nightly.sh — Unattended nightly open-math-agents run on Azure VM lean-dev
#
# Schedule: 00:30 PT daily (02:30 CT in northcentralus / 08:30 UTC — off-peak for
# both Azure northcentralus and global GitHub traffic).
# Timing budget (2026-12-06, shifted 30m earlier than 2h30m baseline):
#   - 2h00m active problem-solving (00:30 -> 02:30 PT)
#   - 1h00m wrap-up buffer (--print-timeout 3h00m -> 03:30 PT)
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

START_EPOCH=$(date +%s)
WRAP_EPOCH=$((START_EPOCH + 7200)) # +2h00m
WRAP_TIME=$(date -d "@$WRAP_EPOCH" "+%H:%M %Z")

read -r -d '' PROMPT <<EOF || true
Work on lean-dev (via ssh lean-dev) in ~/open-math-agents.
1. Sync upstream/main (git fetch upstream main --no-tags) and batch-scout newly merged zero-PR direct-proof statements (plus any unproved zero-PR leads in .oma/my_drafts/VM_HANDOFF.md) using a single script.
2. Efficiency rails:
   (a) Always verify 0 exact-title open PRs and absent on upstream/main before starting a target.
   (b) Cap each target at 3 distinct proof strategies (~15 min) before moving on.
   (c) Truncate verbose Lean/lake output to the last 40 lines.
   (d) Verify every solution with tools/oma.sh check (ACCEPTED) and back up verified files to .oma/my_drafts/<id>.lean. Group verified fast direct proofs into small FIFO batches of 3-5 files (do NOT hold proofs waiting for similar topics; speed beats topical grouping on an automated CI merge queue). Keep any headline/complex proof or final 1-2 wrap-up leftovers as a single-file PR. For each batch, branch cleanly off upstream/main as oma/batch-YYYYMMDD-<n> containing only those 3-5 verified .lean files, title it "[batch] N files: id1, id2, ...", push to origin, and open PRs SERIALLY (1-2s spacing; never parallel POST /pulls bursts) crediting @zazesty with Agent: antigravity and Model: Gemini 4 Neon. If POST /pulls still fails after 2-3 quick backoff retries (502/504/429), append one JSON line {"id":"<id-or-batch-id>","branch":"<branch>","files":["proofs/<id1>.lean",...],"title":"<pr-title>"} to .oma/my_drafts/pending_prs.jsonl and move on immediately — zaz-astra pulls that manifest before VM shutdown and drains it every 15 minutes off-VM.
   (e) Workflow-scope fallback: if git push to origin rejects commits touching .github/workflows/* due to missing workflow scope on the gh token, branch cleanly off origin/main instead (adding only the verified target .lean file(s)) and open the PR against lefttosolve2/open-math-agents:main.
3. Time budget: stop starting new targets by ${WRAP_TIME} (2h00m from start). Use the remaining wrap-up window to finish verifying, backing up, pushing, and opening PRs for any in-progress solution, then reset the working tree to main and output a concise summary of PRs opened, drafts saved, and leads skipped. Do not email or send notifications.
EOF

echo "[$(date -Is)] Launching agy (gemini-4-neon-medium, wrap-up cue at $WRAP_TIME, print-timeout 3h00m)..."
set +e
timeout 195m /root/astra-config/scripts/agy-wrapper.sh \
    -p "$PROMPT" \
    --model gemini-4-neon-medium \
    --print-timeout 3h00m \
    --output-format text
AGY_RC=$?
set -e
echo "[$(date -Is)] agy exited with code $AGY_RC."
