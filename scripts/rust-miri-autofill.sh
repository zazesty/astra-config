#!/usr/bin/env bash
# rust-miri-autofill.sh — Auto-fill lean-dev nights when fv-nightly is paused,
# sharing fv-nightly's exact 28% weekly quota cap (weekly_min_remaining_pct=72).
set -euo pipefail

export PATH="/root/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export HOME="/root"

FV_NOTIFY="/root/astra-config/scripts/fv-tools/fv_notify.py"
COMPANION_DIR="/root/rust-std-kani-proofs"
STATE_DIR="/root/.local/state/rust-miri-scanner"
LOG="${STATE_DIR}/autofill.log"
AGY_MODEL="${MIRI_AGY_MODEL:-gemini-helium-high}"
MAX_CRATES="${MIRI_MAX_CRATES:-25}"
mkdir -p "$STATE_DIR"

exec >> "$LOG" 2>&1
echo "================================================================"
echo "[$(date -Is)] rust-miri-autofill starting (model=${AGY_MODEL}, max_crates=${MAX_CRATES})"

# 1. Never collide with an active fv-nightly run
if systemctl is-active --quiet fv-nightly.service; then
    echo "[$(date -Is)] fv-nightly.service is active; skipping Miri auto-fill."
    exit 0
fi

# 2. Only auto-fill when fv-nightly is paused by its backlog gate (>=400 proofs)
B_JSON="$(/usr/bin/python3 "$FV_NOTIFY" check-backlog --companion "$COMPANION_DIR" 2>/dev/null || true)"
B_OK="$(/usr/bin/python3 -c 'import json,sys; d=json.loads(sys.argv[1]); print("1" if d.get("ok") else "0")' "$B_JSON" 2>/dev/null || echo "1")"
if [[ "$B_OK" == "1" ]]; then
    echo "[$(date -Is)] fv-nightly is NOT paused (backlog below pause threshold); skipping Miri auto-fill."
    exit 0
fi

# 3. Enforce fv-nightly's exact shared quota guard (weekly >=72% remaining = <=28% weekly cap, 5h >=20%)
Q_JSON="$(/usr/bin/python3 "$FV_NOTIFY" check-quota 2>/dev/null || true)"
Q_OK="$(/usr/bin/python3 -c 'import json,sys; d=json.loads(sys.argv[1]); print("1" if d.get("ok") else "0")' "$Q_JSON" 2>/dev/null || echo "0")"
if [[ "$Q_OK" != "1" ]]; then
    echo "[$(date -Is)] Shared quota guard blocked Miri auto-fill: $Q_JSON"
    exit 0
fi

cleanup() {
    local rc=$?
    echo "[$(date -Is)] Cleanup (rc=$rc); deallocating lean-dev..."
    /root/astra-config/scripts/lean-vm.sh stop >/dev/null 2>&1 || \
        az vm deallocate --name lean-dev --resource-group RG-LEAN-DEV --no-wait >/dev/null 2>&1 || true
    echo "[$(date -Is)] rust-miri-autofill finished."
}
trap cleanup EXIT

/root/astra-config/scripts/lean-vm.sh start --ttl 2h

# Track rotating crates.io page in state/page.txt
PAGE_FILE="${STATE_DIR}/next_page.txt"
PAGE="$(cat "$PAGE_FILE" 2>/dev/null || echo 3)"
NEXT_PAGE=$(( (PAGE % 20) + 2 ))
echo "$NEXT_PAGE" > "$PAGE_FILE"

PROMPT="You are running an autonomous Rust Safe-API Miri UB scan on lean-dev (SSH: ssh lean-dev).
Working dir on lean-dev: /home/zavdi/rust-miri-scanner.
1. Run Stages 1-2: python3 run_scan.py --max-crates ${MAX_CRATES} --start-page ${PAGE} --timeout-s 120.
2. For any candidate UB in state/candidates.jsonl (or promising unsafe fn in scanned crates), run Stage 3 (minimize.py: standalone <30-line #![forbid(unsafe_code)] repro verified 2/2 against fresh upstream HEAD) and Stage 4 (dedup_and_file.py using OMA_GITHUB_TOKEN from /root/.local/state/oma-nightly/github.env on zaz-astra, max 2 issues/run).
3. Copy lean-dev:~/rust-miri-scanner/state/last_run.json to /root/.local/state/rust-miri-scanner/last_run.json.
Do NOT deallocate lean-dev yourself (the outer EXIT trap handles it). Emit a final line starting with MIRI_SUMMARY:."

timeout 5400 /root/astra-config/scripts/agy-wrapper.sh \
    -p "$PROMPT" \
    --model "$AGY_MODEL" \
    --print-timeout 85m \
    --output-format text || true
