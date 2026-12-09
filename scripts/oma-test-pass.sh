#!/usr/bin/env bash
# oma-test-pass.sh — Detached brief live test for Pure Neon Medium + Self-Kaizen.
#
# Self-detaches into a transient systemd unit via systemd-run if invoked from
# an interactive shell/CLI (so SSH drops or CLI exits cannot kill the run or
# drop its completion callback).
#
# Usage:
#   oma-test-pass.sh [--minutes 25] [--notify-hermes]
set -euo pipefail

ACTIVE_MIN=25
NOTIFY_HERMES=0

while [ $# -gt 0 ]; do
    case "$1" in
        --minutes) ACTIVE_MIN="$2"; shift 2 ;;
        --notify-hermes) NOTIFY_HERMES=1; shift ;;
        *) echo "Unknown arg: $1" >&2; exit 2 ;;
    esac
done

# Self-detach into systemd if not already inside a systemd unit
if [ -z "${INVOCATION_ID:-}" ]; then
    UNIT="oma-test-pass-$(date +%Y%m%d-%H%M%S)"
    ARGS=(--minutes "$ACTIVE_MIN")
    if [ "$NOTIFY_HERMES" -eq 1 ]; then
        ARGS+=(--notify-hermes)
    fi
    systemd-run \
        --unit="$UNIT" \
        --description="Detached OMA ${ACTIVE_MIN}m Pure Neon + Kaizen live test" \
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
echo "[$(date -Is)] Starting detached ${ACTIVE_MIN}m Pure Neon + Kaizen test (log=$LOG)"

VM_STARTED=0
AGY_RC=1
BASE_RANK=""
BASE_PTS=""

# Snapshot baseline leaderboard score/rank before the run so we only report
# live score/rank if they actually updated before the Hermes message fires.
read -r BASE_RANK BASE_PTS < <(/usr/bin/python3 - <<'PY' 2>/dev/null || echo " "
import re, urllib.request
try:
    req = urllib.request.Request(
        "https://lefttosolve.com/contributors",
        headers={"User-Agent": "astra-oma-test-pass"},
    )
    html = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", errors="replace")
    m = re.search(
        r'\\?"rank\\?"\s*:\s*(\d+)\s*,\s*\\?"handle\\?"\s*:\s*\\?"zazesty\\?".*?\\?"points\\?"\s*:\s*(\d+)',
        html,
        re.I | re.S,
    )
    if m:
        print(m.group(1), m.group(2))
except Exception:
    pass
PY
) || true

send_hermes_result() {
    if [ "$NOTIFY_HERMES" -ne 1 ]; then
        return 0
    fi
    /usr/bin/python3 - "$LOG" "$AGY_RC" "${BASE_RANK:-}" "${BASE_PTS:-}" <<'PY' || true
import re, sys, urllib.request
from pathlib import Path

log_path = Path(sys.argv[1])
agy_rc = int(sys.argv[2])
base_rank = sys.argv[3].strip()
base_pts = sys.argv[4].strip()
text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""

m_sum = re.search(r"SUMMARY:\s*total_solved=(\d+)\s+total_pts=(\d+)\s*\|\s*(.+)$", text, re.M)
has_traceback = "Traceback (most recent call last)" in text
has_ssh_err = "ERROR: SSH to lean-dev did not come up" in text

success = (agy_rc in (0, 3)) and (not has_traceback) and (not has_ssh_err) and (m_sum is not None or agy_rc == 0)

rank, points, solved_total = None, None, None
try:
    req = urllib.request.Request(
        "https://lefttosolve.com/contributors",
        headers={"User-Agent": "astra-oma-test-pass"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        html = resp.read().decode("utf-8", errors="replace")
    m = re.search(
        r'\\?"rank\\?"\s*:\s*(\d+)\s*,\s*\\?"handle\\?"\s*:\s*\\?"zazesty\\?".*?\\?"points\\?"\s*:\s*(\d+)\s*,\s*\\?"solved\\?"\s*:\s*(\d+)',
        html,
        re.I | re.S,
    )
    if m:
        rank, points, solved_total = m.group(1), m.group(2), m.group(3)
except Exception as e:
    print(f"[hermes] leaderboard fetch error: {e}", flush=True)

# Only include score/rank if they actually updated since the start of the run
score_updated = bool(rank and points and (rank != base_rank or points != base_pts))
score_suffix = f" | new score {points} pts (rank {rank}/500)" if score_updated else ""

if success and m_sum:
    n_solved, detail = int(m_sum.group(1)), m_sum.group(3).strip()
    est_pts = n_solved * 32
    pts_str = f" (est. ~{est_pts} pts)" if n_solved > 0 else ""
    msg = f"OMA test done: +{n_solved} proofs{pts_str} | {detail}{score_suffix}. Ready for tonight."
elif success:
    pr_urls = sorted(set(re.findall(r"https://github\.com/lefttosolve2/open-math-agents/pull/\d+", text)))
    msg = f"OMA test done ({len(pr_urls)} PRs in log, no SUMMARY line){score_suffix}. Check {log_path.name}."
else:
    msg = f"OMA test failed (rc={agy_rc}){score_suffix}. Check {log_path.name}."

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
echo "[sync] HEAD=$(git log -1 --format='%h %ci %s') git_size=$(du -sh .git | awk '{print $1}')"
SYNC_EOF

START_EPOCH=$(date +%s)
WRAP_EPOCH=$((START_EPOCH + ACTIVE_MIN * 60))
WRAP_TIME=$(date -d "@$WRAP_EPOCH" "+%H:%M %Z")
TODAY=$(date +%F)
PRINT_MIN=$((ACTIVE_MIN + 15))
OUTER_MIN=$((ACTIVE_MIN + 25))

read -r -d '' PROMPT <<EOF || true
Work on lean-dev (via ssh lean-dev) in ~/open-math-agents (already freshly synced to upstream/main).
This is a brief ${ACTIVE_MIN}-minute live test of our Pure Neon Medium + Self-Kaizen nightly setup.

1. **Orientation (<1 min):** Read \`~/oma-kaizen/PLAYBOOK.md\` and \`~/oma-kaizen/tools/\` on lean-dev.

2. **Fast High-Yield Solving (until ${WRAP_TIME}):**
   - Scout freshly merged community \`statements/*\` (short, 0 open PRs on \`lefttosolve2/open-math-agents\`, absent on \`upstream/main\`), \`known\` theorems, or \`reductions/*\` steps. Skip famous open conjectures and stale \`oeis-a*\` brick walls immediately.
   - Draft and check proofs in parallel with \`tools/oma.sh check <id>\` (truncate output to last 40 lines). Cap any stubborn target at ~6 min.
   - Back up every \`ACCEPTED\` proof to \`.oma/my_drafts/<id>.lean\`. Submit verified proofs in **FIFO batches of 3–8 files (~5 ideal)** (grouping by family is fine if already ready together, but never hold finished proofs waiting for a match; branch off \`upstream/main\` as \`oma/batch-${TODAY//-/}-test-<n>\`, title \`[batch] N files: id1, id2, ...\`, push to \`origin\`, open PRs SERIALLY with 1–2s spacing crediting \`@zazesty\`, \`Agent: antigravity\`, \`Model: Gemini 4 Neon\`). If \`POST /pulls\` hits 502/504/429 after 2–3 retries, queue to \`.oma/my_drafts/pending_prs.jsonl\` so zaz-astra drains it off-VM.

3. **Wrap-Up & Self-Kaizen (at ${WRAP_TIME}, ~10 min):**
   - Reset \`~/open-math-agents\` cleanly to \`main\` (\`git clean -fd proofs/\`).
   - Append one JSON line to \`~/oma-kaizen/METRICS.jsonl\`.
   - Author 1 concrete, tested kaizen improvement in \`~/oma-kaizen/\` (\`PLAYBOOK.md\` or a helper script in \`tools/\`) and \`git -C ~/oma-kaizen commit\`.
   - Do NOT touch anything on zaz-astra. Do not send emails or notifications.

4. **Final Output (exact last line):**
   \`SUMMARY: total_solved=<N> total_pts=<P> | prs=<K> | kaizen=<1-line summary>\`
EOF

echo "[$(date -Is)] Launching agy (gemini-4-neon-medium, wrap-up+kaizen cue at $WRAP_TIME, print-timeout ${PRINT_MIN}m)..."
set +e
timeout "${OUTER_MIN}m" /root/astra-config/scripts/agy-wrapper.sh \
    -p "$PROMPT" \
    --model gemini-4-neon-medium \
    --print-timeout "${PRINT_MIN}m" \
    --output-format text
AGY_RC=$?
set -e
echo "[$(date -Is)] agy exited with code $AGY_RC."
exit "$AGY_RC"
