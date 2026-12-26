#!/usr/bin/env bash
# fv-pr-rework.sh — Detached auto-rework for verify-rust-std PR feedback + 474-proof backlog propagation.
# Usage: fv-pr-rework.sh <pr_number>
set -euo pipefail

PR_NUM="${1:?Usage: fv-pr-rework.sh <pr_number>}"

export PATH="/root/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export HOME="/root"

OUT_DIR="/root/.local/state/fv-upstream-pr"
mkdir -p "$OUT_DIR"
LOG="${OUT_DIR}/rework-pr${PR_NUM}-$(date +%Y%m%d-%H%M%S).log"

exec systemd-run \
  --unit="fv-pr-rework-${PR_NUM}-$(date +%Y%m%d-%H%M%S)" \
  --description="Auto-incorporate verify-rust-std PR #${PR_NUM} maintainer feedback & propagate to backlog" \
  bash -lc "
    set -uo pipefail
    exec >> '${LOG}' 2>&1
    echo '[$(date -Is)] Starting auto-rework for verify-rust-std PR #${PR_NUM}'
    cleanup() {
      /root/astra-config/scripts/lean-vm.sh stop >/dev/null 2>&1 || \
        az vm deallocate --name lean-dev --resource-group RG-LEAN-DEV --no-wait >/dev/null 2>&1 || true
      echo '[$(date -Is)] lean-dev deallocated.'
    }
    trap cleanup EXIT

    /root/astra-config/scripts/lean-vm.sh start --ttl 90m

    PROMPT=\"Maintainer style/review feedback was harvested for verify-rust-std PR #${PR_NUM} (see /root/.local/state/fv-upstream-pr/upstream-style-notes.md and fetch full PR #${PR_NUM} review comments via GitHub API).
1. Apply the requested style/technical fixes to PR #${PR_NUM}'s branch, re-verify affected harnesses on lean-dev, push cleanly (--force-with-lease), and reply briefly on PR #${PR_NUM}.
2. Propagate the mechanical style fix across matching queued companion_only harnesses in /root/rust-std-kani-proofs so future PR batches already conform.
Do NOT deallocate lean-dev.\"

    timeout 2400 /root/astra-config/scripts/agy-wrapper.sh \
      -p \"\$PROMPT\" \
      --model gemini-4-neon-medium \
      --print-timeout 38m \
      --output-format text || true
  "
