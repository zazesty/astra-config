#!/usr/bin/env bash
# oma-test-pass.sh — Detached live OMA solver test.
#
# Self-detaches into a transient systemd unit via systemd-run if invoked from
# an interactive shell/CLI (so SSH drops or CLI exits cannot kill the run or
# drop its completion callback).
#
# Usage:
#   oma-test-pass.sh [--minutes 25] [--solver agy|agy-gcp|codex|helium|hydrogen] [--require-preflight]
set -euo pipefail

ACTIVE_MIN=25
SOLVER=agy
REQUIRE_PREFLIGHT=0

while [ $# -gt 0 ]; do
    case "$1" in
        --minutes) ACTIVE_MIN="$2"; shift 2 ;;
        --solver) SOLVER="$2"; shift 2 ;;
        --require-preflight) REQUIRE_PREFLIGHT=1; shift ;;
        --notify-hermes) shift ;; # Legacy invocations stay local-only.
        *) echo "Unknown arg: $1" >&2; exit 2 ;;
    esac
done
case "$SOLVER" in
    helium) MODEL=gemini-helium; MODEL_CREDIT="Gemini Helium High"; AGENT_CREDIT=astra; REQUIRE_PREFLIGHT=1 ;;
    hydrogen) MODEL=gemini-4-hydrogen; MODEL_CREDIT="Gemini 4 Hydrogen High"; AGENT_CREDIT=astra; REQUIRE_PREFLIGHT=1 ;;
    agy|agy-gcp) MODEL=gemini-4-neon-medium; MODEL_CREDIT="Gemini 4 Neon"; AGENT_CREDIT=antigravity ;;
    codex) MODEL=gpt-6.2-sol; MODEL_CREDIT="GPT-6.2 Sol"; AGENT_CREDIT=codex ;;
    *) echo "Unsupported OMA solver: $SOLVER" >&2; exit 2 ;;
esac

# Self-detach into systemd if not already inside a systemd unit
if [ -z "${INVOCATION_ID:-}" ]; then
    UNIT="oma-test-pass-$(date +%Y%m%d-%H%M%S)"
    ARGS=(--minutes "$ACTIVE_MIN" --solver "$SOLVER")
    if [ "$REQUIRE_PREFLIGHT" -eq 1 ]; then
        ARGS+=(--require-preflight)
    fi
    systemd-run \
        --unit="$UNIT" \
        --description="Detached OMA ${ACTIVE_MIN}m $SOLVER live test" \
        --property=TimeoutStartSec=infinity \
        --property=RuntimeDirectory="$UNIT" \
        --property=RuntimeDirectoryMode=0700 \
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
echo "[$(date -Is)] Starting detached ${ACTIVE_MIN}m $SOLVER test ($MODEL, log=$LOG)"

VM_STARTED=0
VM_OWNED=0
SOLVER_RC=1
TEMP_SOLVER_DIR=""
cleanup() {
    local rc=$?
    if [ "$VM_STARTED" -eq 1 ]; then
        if [ -n "${SCOUT_RUN_ID:-}" ]; then
            log_oma_timing "$VM_NAME"
        fi
        if [ "$REQUIRE_PREFLIGHT" -eq 1 ]; then
            local events="$LOG.events.jsonl"
            if scp -q -o ConnectTimeout=10 -o BatchMode=yes \
                "$VM_NAME:~/open-math-agents/.oma/my_drafts/submission-events.jsonl" "$events.tmp" 2>/dev/null; then
                mv -f "$events.tmp" "$events"
            else
                rm -f "$events.tmp"
            fi
        fi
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
    if [ "$VM_OWNED" -eq 1 ]; then
        echo "[$(date -Is)] Cleanup triggered (exit=$rc, solver_rc=$SOLVER_RC); deallocating $VM_NAME..."
        if ! timeout 120s az vm deallocate --name "$VM_NAME" --resource-group "$VM_RG" >/dev/null 2>&1; then
            timeout 20s az vm deallocate --name "$VM_NAME" --resource-group "$VM_RG" --no-wait >/dev/null 2>&1 || true
        fi
        power=$(timeout 20s az vm get-instance-view -g "$VM_RG" -n "$VM_NAME" \
            --query 'instanceView.statuses[?starts_with(code, `PowerState/`)].code | [0]' -o tsv 2>/dev/null || true)
        echo "[$(date -Is)] $VM_NAME power after cleanup: ${power:-unconfirmed}"
        /usr/bin/python3 "$DRAIN_SCRIPT" || true
    fi
    /usr/bin/python3 "$(dirname "$0")/oma-tools/validation_recap.py" "$LOG" "$SOLVER_RC" || true
    if [ -n "$TEMP_SOLVER_DIR" ]; then
        rmdir -- "$TEMP_SOLVER_DIR" 2>/dev/null || true
    fi
    echo "[$(date -Is)] Detached test pass finished."
}
trap cleanup EXIT
trap 'exit 143' TERM INT

VERTEX_GUARD=(python3 -u "$(dirname "$0")/oma-tools/vertex_spend_guard.py")
if [ "$SOLVER" = agy-gcp ] || [ "$SOLVER" = helium ] || [ "$SOLVER" = hydrogen ]; then
    # Do not boot the VM unless the GCP hard cap leaves room for a useful run.
    if ! "${VERTEX_GUARD[@]}" check 3; then
        echo "[$(date -Is)] Vertex hard cap leaves too little for a $SOLVER run; not booting."
        exit 75
    fi
fi

power=$(timeout 30s az vm get-instance-view -g "$VM_RG" -n "$VM_NAME" \
    --query 'instanceView.statuses[?starts_with(code, `PowerState/`)].code | [0]' -o tsv)
if [ "$power" != PowerState/deallocated ]; then
    echo "[$(date -Is)] Refusing to claim $VM_NAME in state $power."
    exit 1
fi
VM_OWNED=1
echo "[$(date -Is)] Booting Azure VM $VM_NAME ($VM_RG)..."
timeout 180s az vm start --name "$VM_NAME" --resource-group "$VM_RG" >/dev/null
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

echo "[$(date -Is)] Running self-healing shallow sync on $VM_NAME..."
ssh -o ConnectTimeout=15 -o BatchMode=yes "$VM_NAME" 'bash -s' <<'SYNC_EOF'
set -euo pipefail
cd ~/open-math-agents
git checkout main 2>/dev/null || true
git reset --hard HEAD 2>/dev/null || true
git clean -fd proofs/ 2>/dev/null || true
git branch --list 'oma/*' | xargs -r git branch -D >/dev/null 2>&1 || true
if timeout 480 git fetch --depth=20 upstream main --no-tags; then
    git reset --hard upstream/main
else
    echo "[sync] WARN: shallow fetch timed out; continuing with current HEAD."
fi
timeout 30 gh repo sync zazesty/open-math-agents -b main >/dev/null 2>&1 || echo "[sync] WARN: fork sync failed; continuing."
echo "[sync] HEAD=$(git log -1 --format='%h %ci %s') git_size=$(du -sh .git | awk '{print $1}')"
SYNC_EOF

source "$(dirname "$0")/oma-tools/nightly-scout.sh"
prepare_oma_scout "$VM_NAME"
if [ "$REQUIRE_PREFLIGHT" -eq 1 ]; then
    if [ "$OMA_WARMUP_OK" -ne 1 ] || ! python3 -c '
import json, sys
scout = json.load(sys.stdin)
sys.exit(0 if scout["status"] == "ok" and scout["starter"] else 1)
' <<<"$SCOUT_SHORTLIST"; then
        echo "[$(date -Is)] Scout or Lean warmup failed the required preflight."
        exit 1
    fi
fi

START_EPOCH=$(date +%s)
WRAP_EPOCH=$((START_EPOCH + ACTIVE_MIN * 60))
WRAP_TIME=$(date -d "@$WRAP_EPOCH" "+%H:%M %Z")
TODAY=$(date +%F)
PRINT_MIN=$((ACTIVE_MIN + 15))
OUTER_MIN=$((ACTIVE_MIN + 25))

read -r -d '' PROMPT <<EOF || true
Work on lean-dev (via ssh lean-dev) in ~/open-math-agents (already freshly synced to upstream/main).
This is a ${ACTIVE_MIN}-minute live OMA publishing benchmark using $SOLVER with $MODEL. Do the proof work yourself through SSH on lean-dev. Keep the solver working until the wrap-up time shown below.

$(oma_orientation)

2. **Fast High-Yield Solving (until ${WRAP_TIME}):**
$(oma_scout_guidance)
   - Submit verified proofs as single-proof PRs (\`--batch-size 1\`) so they enter the fast single-PR merge lane: use \`OMA_USE_CHECKER_CGROUP=1 python3 ~/.local/share/astra-oma/batch_submit.py --ids ID1 --batch-size 1 --agent "$AGENT_CREDIT" --model "$MODEL_CREDIT"\` immediately for each verified proof (never wrap in \`[batch]\` PRs; overflow queues to \`oma-pr-drain.py\` off-VM at ~24 PRs/hr). Run the submitter on main after any active checker finishes. It rechecks competition before opening the PR and can queue a pushed commit for off-VM screening.

3. **Wrap-Up & Mandatory Reflection (at ${WRAP_TIME}, ~10 min):**
   - Reset \`~/open-math-agents\` cleanly to \`main\` (\`git clean -fd proofs/\`).
$(oma_reflection_guidance)
   - Do NOT touch anything on zaz-astra. Do not send emails or notifications.

4. **Final Output (exact last line):**
   \`SUMMARY: total_solved=<N> total_pts=<P> | prs=<K> | kaizen=<one-line improvement or reflection>\`
EOF

echo "[$(date -Is)] Launching $SOLVER ($MODEL, wrap-up+kaizen cue at $WRAP_TIME, run budget ${PRINT_MIN}m)..."
set +e
if [ "$SOLVER" = helium ] || [ "$SOLVER" = hydrogen ]; then
    run_oma_solver timeout --kill-after=20s "${OUTER_MIN}m" env OMA_VERTEX_MODEL="$MODEL" OMA_VERTEX_CREDIT="$MODEL_CREDIT" python3 -u "$(dirname "$0")/oma-tools/hydrogen_run.py" \
        "$SCOUT_RUN_ID" "$WRAP_EPOCH" <<<"$SCOUT_SHORTLIST"
    SOLVER_RC=$?
elif [ "$SOLVER" = codex ]; then
    solver_dir="${RUNTIME_DIRECTORY:-}"
    if [ -z "$solver_dir" ]; then
        TEMP_SOLVER_DIR=$(mktemp -d /tmp/oma-codex-solver.XXXXXX)
        solver_dir="$TEMP_SOLVER_DIR"
    fi
    run_oma_solver timeout --kill-after=12s "${PRINT_MIN}m" /root/astra-config/scripts/codex-wrapper.sh exec \
        --model "$MODEL" --ephemeral --ignore-user-config --skip-git-repo-check \
        --cd "$solver_dir" --sandbox workspace-write --color never --enable shell_tool \
        -c 'approval_policy="never"' -c 'sandbox_workspace_write.network_access=true' \
        -c 'model_reasoning_effort="medium"' - <<<"$PROMPT"
    SOLVER_RC=$?
else
    launcher=(/root/astra-config/scripts/agy-wrapper.sh)
    if [ "$SOLVER" = agy-gcp ]; then
        launcher=("${VERTEX_GUARD[@]}" run -- /usr/local/bin/agy-gcp)
    fi
    run_oma_solver timeout "${OUTER_MIN}m" "${launcher[@]}" \
        -p "$PROMPT" --model "$MODEL" --print-timeout "${PRINT_MIN}m" --output-format text
    SOLVER_RC=$?
fi
set -e
echo "[$(date -Is)] $SOLVER exited with code $SOLVER_RC."
exit "$SOLVER_RC"
