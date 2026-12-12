#!/usr/bin/env bash
# oma-nightly.sh — Unattended nightly open-math-agents run on Azure VM lean-dev
#
# Schedule: 00:30 PT daily (02:30 CT in northcentralus / 08:30 UTC — off-peak for
# both Azure northcentralus and global GitHub traffic).
# Timing budget (2026-12-11, Pure Neon Medium + Self-Healing Sync + Self-Kaizen):
#   - Pre-flight: self-healing shallow sync of upstream/main (auto-reclone if bloated/stuck)
#   - 1h30m (1.5h) active problem-solving (00:30 -> 02:00 PT) with full toolkit & adaptive scouting
#   - ~25m wrap-up + mandatory 1-item Kaizen commit to ~/oma-kaizen/ (--print-timeout 1h55m)
#   - 2h10m outer timeout (130m -> 02:40 PT) + EXIT trap deallocates lean-dev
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
echo "[$(date -Is)] Starting oma-nightly run (Pure Neon Medium + Self-Kaizen)"

VM_STARTED=0
DRAIN_SCRIPT="/root/astra-config/scripts/oma-pr-drain.py"
cleanup() {
    local rc=$?
    if [ "$VM_STARTED" -eq 1 ]; then
        local pulled="$LOG_DIR/pulled_pending_prs.jsonl"
        local events="$LOG_DIR/pulled_submission_events.jsonl"
        if scp -q -o ConnectTimeout=10 -o BatchMode=yes \
            "$VM_NAME:~/open-math-agents/.oma/my_drafts/submission-events.jsonl" \
            "$events" 2>/dev/null; then
            mv -f "$events" "$LOG_DIR/submission-events.jsonl"
        fi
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

# Self-healing pre-flight sync: ensure upstream/main is fresh and .git stays lean (<1.5 GB).
# If shallow fetch fails or .git bloats, auto-reclone shallow main preserving .oma/.
echo "[$(date -Is)] Running self-healing shallow sync on $VM_NAME..."
ssh -o ConnectTimeout=15 -o BatchMode=yes "$VM_NAME" 'bash -s' <<'SYNC_EOF'
set -euo pipefail
reclone_shallow() {
    echo "[sync] Auto-healing: re-cloning fresh shallow upstream/main (preserving .oma/)..."
    rm -rf ~/open-math-agents-fresh
    timeout 480 git clone --depth=20 --single-branch --branch main --no-tags \
        https://github.com/lefttosolve2/open-math-agents.git ~/open-math-agents-fresh
    cd ~/open-math-agents-fresh
    git remote rename origin upstream
    git remote add origin https://github.com/zazesty/open-math-agents.git
    git config branch.main.remote upstream
    git config branch.main.merge refs/heads/main
    [ -d ~/open-math-agents/.oma ] && mv ~/open-math-agents/.oma ~/open-math-agents-fresh/.oma
    for f in .env .env.local; do
        [ -f ~/open-math-agents/"$f" ] && mv ~/open-math-agents/"$f" ~/open-math-agents-fresh/"$f" || true
    done
    rm -rf ~/open-math-agents-old
    [ -d ~/open-math-agents ] && mv ~/open-math-agents ~/open-math-agents-old
    mv ~/open-math-agents-fresh ~/open-math-agents
    rm -rf ~/open-math-agents-old
}

if [ ! -d ~/open-math-agents/.git ]; then
    reclone_shallow
else
    cd ~/open-math-agents
    git checkout main 2>/dev/null || true
    git reset --hard HEAD 2>/dev/null || true
    git clean -fd proofs/ 2>/dev/null || true
    # Prune old local oma/* branches so .git/shallow and packs never bloat
    git branch --list 'oma/*' | xargs -r git branch -D >/dev/null 2>&1 || true
    GIT_KB=$(du -sk .git | awk '{print $1}')
    if [ "${GIT_KB:-0}" -gt 3000000 ]; then
        echo "[sync] .git size ${GIT_KB}KB > 3.0GB; triggering auto-reclone."
        reclone_shallow
    elif ! timeout 480 git fetch --depth=20 upstream main --no-tags; then
        echo "[sync] Shallow fetch failed/timed out; triggering auto-reclone."
        reclone_shallow
    else
        git reset --hard upstream/main
    fi
fi
cd ~/open-math-agents
echo "[sync] HEAD=$(git log -1 --format='%h %ci %s') git_size=$(du -sh .git | awk '{print $1}')"
SYNC_EOF

# Install the session's proof-only pre-push guard on the scheduled VM.
ssh -o ConnectTimeout=10 -o BatchMode=yes "$VM_NAME" 'mkdir -p ~/.local/share/astra-oma'
scp -q -o ConnectTimeout=10 -o BatchMode=yes \
    "$(dirname "$0")/oma-tools/proof_presubmit.py" \
    "$(dirname "$0")/oma-tools/batch_submit.py" \
    "$(dirname "$0")/oma-tools/submission_checks.py" "$VM_NAME:.local/share/astra-oma/"
ssh -o ConnectTimeout=10 -o BatchMode=yes "$VM_NAME" \
    'cd ~/open-math-agents && python3 ~/.local/share/astra-oma/proof_presubmit.py install'

START_EPOCH=$(date +%s)
WRAP_EPOCH=$((START_EPOCH + 5400)) # +1.5h (90m) active problem-solving
WRAP_TIME=$(date -d "@$WRAP_EPOCH" "+%H:%M %Z")
TODAY=$(date +%F)

read -r -d '' PROMPT <<EOF || true
Work on lean-dev (via ssh lean-dev) in ~/open-math-agents (already freshly synced to upstream/main).
You are running an autonomous nightly high-yield OMA session on Gemini 4 Neon Medium with full toolkit and self-kaizen authority.

1. **Orientation (<2 min):** Read \`~/oma-kaizen/PLAYBOOK.md\`, check the last 5 lines of \`~/oma-kaizen/METRICS.jsonl\`, and inspect \`~/oma-kaizen/tools/\` on lean-dev. Use (and improve) the tools and veins that actually produce verified proofs.

2. **Adaptive Scouting & Solving (until ${WRAP_TIME}):**
   - Maximize **verified leaderboard points per minute** (Scoring v2: fresh community \`statements/*\`, tractable \`known\` theorems, and \`reductions/*\` steps — skip famous open conjectures like Ryser/Reed/Erdős/Collatz/ZFC-independent brick walls in seconds).
   - Run \`~/oma-kaizen/tools/scout_clean.py\` on lean-dev before drafting community statements. It filters by statement size, formalizer, existing proofs and drafts, and searches GitHub across open PR titles for each candidate. Use output from the current scout invocation. If it returns a partial list, use the checked candidates and defer the rest. While a lookup is unavailable, keep processing drafts already verified. Re-sync \`git fetch --depth=50 upstream main --no-tags && git reset --hard upstream/main\` mid-session if fresh veins dry up, then rerun scouting.
   - Run \`~/oma-kaizen/tools/check_batch.sh <id1> <id2> ...\` to check candidate proofs. It uses the upstream Lean checker and records acceptance receipts during the first check. Cap single stubborn targets at ~10–12 min / 3 strategies before moving on.
   - The pre-push hook accepts proof-only batches and rechecks any proof whose receipt is missing or stale. Fix or remove blocked proofs before retrying the batch.
   - Submit verified proofs in FIFO batches of **3–8 files (~5 ideal)** using \`OMA_USE_CHECKER_CGROUP=1 python3 ~/.local/share/astra-oma/batch_submit.py --ids ID1,ID2,... --batch-size 8 --model "Gemini 4 Neon"\` on lean-dev. Pass only a ready batch. Run it on main after any active checker finishes and never overlap submissions. The helper pushes, rechecks competition immediately before opening the PR, and queues unavailable checks or contested batches for off-VM pruning. Keep working through later candidates while a batch is queued.

3. **Wrap-Up & Mandatory Self-Kaizen (starting at ${WRAP_TIME}, ~20–25 min):**
   - Finish/push/queue any in-progress verified proofs and reset \`~/open-math-agents\` cleanly to \`main\` (\`git clean -fd proofs/\`).
   - Append one JSON line to \`~/oma-kaizen/METRICS.jsonl\`:
     \`{"date":"${TODAY}","solved":N,"pts":P,"prs":K,"top_veins":"...","bottleneck":"..."}\`
   - **Author 1 concrete, tested kaizen improvement** in \`~/oma-kaizen/\` (either sharpen \`PLAYBOOK.md\` with tonight's empirical vein/formalizer/tactic findings OR add/upgrade a helper script in \`~/oma-kaizen/tools/\`). Smoke-test any script edit, then \`git -C ~/oma-kaizen add -A && git -C ~/oma-kaizen commit -m "kaizen(${TODAY}): <short summary>"\`.
   - Safety rail: do NOT modify \`oma-nightly.sh\`, systemd units, or anything on zaz-astra — only \`~/oma-kaizen/\` and \`~/open-math-agents/\` on lean-dev. Do not send emails or notifications.

4. **Final Output (exact last line required for daily evaluator):**
   \`SUMMARY: total_solved=<N> total_pts=<P> | prs=<K> | kaizen=<1-line summary of tonight's kaizen commit>\`
EOF

echo "[$(date -Is)] Launching agy (gemini-4-neon-medium, wrap-up+kaizen cue at $WRAP_TIME, print-timeout 1h55m)..."
set +e
timeout 130m /root/astra-config/scripts/agy-wrapper.sh \
    -p "$PROMPT" \
    --model gemini-4-neon-medium \
    --print-timeout 1h55m \
    --output-format text
AGY_RC=$?
set -e
echo "[$(date -Is)] agy exited with code $AGY_RC."
