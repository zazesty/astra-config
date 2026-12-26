#!/usr/bin/env bash
# cle-pr-rework.sh — Detached auto-rework for CLE LVTShift PR feedback (standing rail §2).
# Usage: cle-pr-rework.sh <pr_number> <branch_name>
set -euo pipefail

PR_NUM="${1:?Usage: cle-pr-rework.sh <pr_number> <branch_name>}"
BRANCH="${2:?Usage: cle-pr-rework.sh <pr_number> <branch_name>}"

export PATH="/root/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export HOME="/root"

OUT_DIR="/root/.local/state/cle-pr-watch"
mkdir -p "$OUT_DIR"
LOG="${OUT_DIR}/rework-pr${PR_NUM}-$(date +%Y%m%d-%H%M%S).log"

exec systemd-run \
  --unit="cle-pr-rework-${PR_NUM}-$(date +%Y%m%d-%H%M%S)" \
  --description="Auto-incorporate CLE LVTShift PR #${PR_NUM} maintainer feedback" \
  bash -lc "
    set -uo pipefail
    exec >> '${LOG}' 2>&1
    echo '[$(date -Is)] Starting auto-rework for CLE LVTShift PR #${PR_NUM} (branch=${BRANCH})'
    cleanup() {
      /root/astra-config/scripts/lean-vm.sh stop >/dev/null 2>&1 || \
        az vm deallocate --name lean-dev --resource-group RG-LEAN-DEV --no-wait >/dev/null 2>&1 || true
      echo '[$(date -Is)] lean-dev deallocated.'
    }
    trap cleanup EXIT

    /root/astra-config/scripts/lean-vm.sh start --ttl 90m

    PROMPT=\"Maintainer feedback landed on https://github.com/Center-for-Land-Economics/LVTShift/pull/${PR_NUM} (branch ${BRANCH}).
1. Fetch all review comments and issue comments on PR #${PR_NUM} via GitHub API (OMA_GITHUB_TOKEN from /root/.local/state/oma-nightly/github.env).
2. On lean-dev (/home/zavdi/cle-lvt/LVTShift, venv /home/zavdi/cle-lvt/.venv), check out ${BRANCH}, implement every requested style/technical change, and update /root/.gemini/antigravity/skills/lvtshift/SKILL.md + lvt/verify_lvt_gate.py so future cities inherit the style rule.
3. Re-run pytest tests/ -v (100% pass) and any affected notebook, commit cleanly, push to zazesty/LVTShift ${BRANCH} (temporary GIT_ASKPASS, never store token in git config), and post a concise reply on PR #${PR_NUM} confirming the fixes.
Do NOT deallocate lean-dev.\"

    timeout 2400 /root/astra-config/scripts/agy-wrapper.sh \
      -p \"\$PROMPT\" \
      --model gemini-4-neon-medium \
      --print-timeout 38m \
      --output-format text || true
  "
