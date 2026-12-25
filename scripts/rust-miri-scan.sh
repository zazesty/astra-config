#!/usr/bin/env bash
# rust-miri-scan.sh — Detached runner for Rust Safe-API Miri UB scanner on lean-dev (§3.9).
set -euo pipefail

MAX_CRATES="${1:-25}"
START_PAGE="${2:-2}"
STATE_DIR="/root/.local/state/rust-miri-scanner"
mkdir -p "$STATE_DIR"

exec systemd-run \
  --unit="rust-miri-scan-$(date +%Y%m%d-%H%M%S)" \
  --description="Rust Safe-API Miri UB scan batch on lean-dev" \
  bash -lc "
    set -euo pipefail
    trap '/root/astra-config/scripts/lean-vm.sh stop || true' EXIT
    /root/astra-config/scripts/lean-vm.sh start --ttl 2h
    ssh lean-dev 'cd ~/rust-miri-scanner && python3 run_scan.py --max-crates ${MAX_CRATES} --start-page ${START_PAGE}'
    scp -q lean-dev:~/rust-miri-scanner/state/last_run.json '${STATE_DIR}/last_run.json'
  "
