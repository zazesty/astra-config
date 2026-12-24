#!/usr/bin/env bash
# fv-upstream-pr.sh — Automated upstream verify-rust-std PR lifecycle runner.
set -euo pipefail

export PATH="/root/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export HOME="/root"

LOG_DIR="$HOME/.local/state/fv-nightly"
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/upstream-pr-$(date +%F).log"
exec >>"$LOG" 2>&1

MAX_OPEN_PRS="${FV_MAX_OPEN_PRS:-2}"
MAX_HARNESSES_PER_PR="${FV_MAX_HARNESSES_PER_PR:-15}"

echo "================================================================"
echo "[$(date -Is)] Starting fv-upstream-pr (max_open_prs=${MAX_OPEN_PRS}, max_per_pr=${MAX_HARNESSES_PER_PR})"

/usr/bin/python3 /root/astra-config/scripts/fv-tools/fv_upstream_pr.py \
    --max-open-prs "$MAX_OPEN_PRS" \
    --max-harnesses-per-pr "$MAX_HARNESSES_PER_PR" \
    run --open-prs --verify-on-vm

echo "[$(date -Is)] fv-upstream-pr finished cleanly."
