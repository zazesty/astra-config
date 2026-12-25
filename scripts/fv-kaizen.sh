#!/usr/bin/env bash
# fv-kaizen.sh — Silent agent-to-agent toolmaking processor for FV prover friction requests.
# Never notifies the user; exits 0 with zero LLM calls when kaizen-inbox.md is empty.
set -euo pipefail

export PATH="/root/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export HOME="/root"

STATE_DIR="$HOME/.local/state/fv-nightly"
INBOX="$STATE_DIR/kaizen-inbox.md"
ARCHIVE="$STATE_DIR/kaizen-archive.md"
LOG="$STATE_DIR/kaizen.log"
LOCK_FILE="/run/lock/fv-kaizen.lock"
FV_LOCK="/run/lock/fv-nightly.lock"

mkdir -p "$STATE_DIR" /run/lock
exec >>"$LOG" 2>&1

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "[$(date -Is)] fv-kaizen already running; exiting."
    exit 0
fi

# Never edit fv-nightly scripts while a nightly run is active.
exec 8>"$FV_LOCK"
if ! flock -n 8; then
    echo "[$(date -Is)] fv-nightly is active; deferring fv-kaizen."
    exit 0
fi

if [[ ! -s "$INBOX" ]] || ! grep -q '[^[:space:]]' "$INBOX"; then
    exit 0
fi

echo "================================================================"
echo "[$(date -Is)] Processing FV kaizen inbox ($(wc -l < "$INBOX") lines)"

INBOX_BODY="$(cat "$INBOX")"
read -r -d '' PROMPT <<EOF || true
You are the silent agent-to-agent FV Kaizen toolmaker on zaz-astra.
The autonomous FV prover logged the following tooling/workflow friction requests in ${INBOX}:

---
${INBOX_BODY}
---

Your job:
1. Evaluate each request for genuine leverage and safety. Require concrete Problem, Impact, Spec, and Verify details; decline vague, underspecified, or duplicate wishes, and anything that weakens verification rigor.
2. Implement clean, small, well-tested helper improvements in /root/astra-config/scripts/fv-tools/ or /root/astra-config/scripts/fv-nightly.sh that satisfy each accepted request's Spec and Verify check.
3. HARD RAILS:
   - NEVER weaken verify_gate.py's anti-cheat patterns, negative-control check, or library/-only patch integrity check.
   - NEVER send emails, Pushover alerts, or Photon texts.
   - NEVER touch systemd timers/schedules or push to remote repos.
   - MUST run \`bash -n /root/astra-config/scripts/fv-nightly.sh\` and \`python3 -m unittest discover -s /root/astra-config/scripts/fv-tools\` and confirm 100% pass before finishing (revert if broken).
4. Append a short dated summary of what you shipped or declined to ${ARCHIVE}, then truncate ${INBOX} to empty.
EOF

set +e
timeout 25m /root/astra-config/scripts/agy-wrapper.sh \
    -p "$PROMPT" \
    --model "gemini-4-neon-medium" \
    --print-timeout 20m \
    --output-format text
RC=$?
set -e

echo "[$(date -Is)] fv-kaizen finished (rc=$RC)."
exit 0
