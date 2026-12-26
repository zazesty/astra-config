#!/usr/bin/env bash
# rust-miri-autofill.sh — Nightly Rust Safe-API Miri UB Scanner on lean-dev.
# Normal night: max 3x30m cycles (90m hard cap, <=4% nightly burn, >=72% weekly, >=20% 5h).
# Overtime (<24h before weekly reset & weekly_remaining > 30%): drains down to 30% remaining (5h >= 20%).
# Slow >5m cargo miri sweeps (run_scan.py) run OUTSIDE LLM turns to preserve the ~5-6m KV cache TTL;
# each audit turn starts fresh (--fresh) because the 4-10m scan gap expires the KV cache anyway
# (reusing --conversation after expiry re-bills the prior cycle's full history uncached).
set -euo pipefail

export PATH="/root/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export HOME="/root"

FV_NOTIFY="/root/astra-config/scripts/fv-tools/fv_notify.py"
AGY_WARM="/root/astra-config/scripts/agy-warm-turn.py"
STATE_DIR="/root/.local/state/rust-miri-scanner"
LOG="${STATE_DIR}/autofill.log"
AGY_MODEL="${MIRI_AGY_MODEL:-gemini-4-neon-medium}"
CRATES_PER_CYCLE="${MIRI_CRATES_PER_CYCLE:-15}"
SCAN_TIMEOUT_S="${MIRI_SCAN_TIMEOUT_S:-1200}"
mkdir -p "$STATE_DIR"

exec >> "$LOG" 2>&1
echo "================================================================"
echo "[$(date -Is)] rust-miri-autofill starting (model=${AGY_MODEL}, crates/cycle=${CRATES_PER_CYCLE})"

if systemctl is-active --quiet fv-nightly.service || systemctl list-units --type=service --state=running 'lvt-city-*' --no-legend | grep -q .; then
    echo "[$(date -Is)] Another lean-dev job is active; skipping Miri nightly run."
    exit 0
fi

Q0_JSON="$(/usr/bin/python3 "$FV_NOTIFY" check-quota 2>/dev/null || true)"
read -r Q0_OK START_WEEKLY OVERTIME <<<"$(/usr/bin/python3 -c '
import json, sys
try:
    d = json.loads(sys.argv[1])
    print("1" if d.get("ok") else "0", d.get("weekly_remaining", ""), "1" if d.get("overtime") else "0")
except Exception:
    print("0", "", "0")
' "$Q0_JSON")"
echo "[$(date -Is)] Initial quota: $Q0_JSON"
if [[ "$Q0_OK" != "1" ]]; then
    echo "[$(date -Is)] Quota guard blocked start; exiting."
    exit 0
fi

MAX_CYCLES=3
VM_TTL="120m"
if [[ "$OVERTIME" == "1" ]]; then
    MAX_CYCLES=8
    VM_TTL="4h"
    echo "[$(date -Is)] Overtime mode active (<24h to weekly reset, draining toward 30% remaining, max ${MAX_CYCLES}x30m cycles)."
fi

cleanup() {
    local rc=$?
    echo "[$(date -Is)] Cleanup (rc=$rc); deallocating lean-dev..."
    /root/astra-config/scripts/lean-vm.sh stop >/dev/null 2>&1 || \
        az vm deallocate --name lean-dev --resource-group RG-LEAN-DEV --no-wait >/dev/null 2>&1 || true
    echo "[$(date -Is)] rust-miri-autofill finished."
}
trap cleanup EXIT

/root/astra-config/scripts/lean-vm.sh start --ttl "$VM_TTL"

# Each cycle starts fresh (--fresh) so we pay ~13k cold start instead of re-billing
# a 50k+ prior-cycle history uncached after the 4-10m run_scan.py gap.
STATIC_PREFIX="You are auditing Rust Safe-API Miri UB scan batches on lean-dev (SSH: ssh lean-dev, dir: /home/zavdi/rust-miri-scanner).
Invariant rules for every batch in this session:
1. Stages 1-4 (run_scan.py) have ALREADY been executed outside this LLM turn to keep your session warm within the prompt cache TTL. Do NOT re-run run_scan.py.
2. The top 2 highest-unsafe-count crates from this batch (with repo URLs and scan statuses) are already provided in the prompt—start auditing them directly without extra lookup SSH calls. Test whether a <30-line #![forbid(unsafe_code)] safe-API driver triggers UB under cargo +nightly miri run.
3. Cache hygiene: wrap every single cargo/miri/git command in timeout 90 (keep every shell call <90-120s) so the ~4-5m KV cache never expires mid-turn.
4. If verified 2/2 on fresh upstream HEAD and deduped, auto-file via dedup_and_file.py (OMA_GITHUB_TOKEN from /root/.local/state/oma-nightly/github.env on zaz-astra, max 2/run, never write token to disk on lean-dev).
5. Update/copy lean-dev:~/rust-miri-scanner/state/last_run.json to /root/.local/state/rust-miri-scanner/last_run.json if you recorded new findings.
6. Do NOT deallocate lean-dev.
7. End every turn with one terse line: MIRI_SUMMARY: scanned=X candidates=Y filed=Z"

PAGE_FILE="${STATE_DIR}/next_page.txt"
for CYCLE in $(seq 1 "$MAX_CYCLES"); do
    if [[ "$CYCLE" -gt 1 ]]; then
        Q_JSON="$(/usr/bin/python3 "$FV_NOTIFY" check-quota --start-weekly "$START_WEEKLY" 2>/dev/null || true)"
        Q_OK="$(/usr/bin/python3 -c 'import json,sys; d=json.loads(sys.argv[1]); print("1" if d.get("ok") else "0")' "$Q_JSON" 2>/dev/null || echo 0)"
        echo "[$(date -Is)] Cycle ${CYCLE} quota check: $Q_JSON"
        if [[ "$Q_OK" != "1" ]]; then
            echo "[$(date -Is)] Quota cap reached before cycle ${CYCLE}; stopping cleanly."
            break
        fi
    fi

    PAGE="$(cat "$PAGE_FILE" 2>/dev/null || echo 3)"
    NEXT_PAGE=$(( (PAGE % 25) + 2 ))
    echo "$NEXT_PAGE" > "$PAGE_FILE"

    echo "[$(date -Is)] --- Cycle ${CYCLE}/${MAX_CYCLES}: running run_scan.py OUTSIDE LLM turn (page=${PAGE}, crates=${CRATES_PER_CYCLE}) ---"
    SCAN_LOG="${STATE_DIR}/scan-cycle-${CYCLE}.log"
    set +e
    timeout "$SCAN_TIMEOUT_S" ssh -o BatchMode=yes -o ConnectTimeout=20 lean-dev \
        "cd /home/zavdi/rust-miri-scanner && python3 run_scan.py --max-crates ${CRATES_PER_CYCLE} --start-page ${PAGE} --timeout-s 90" \
        > "$SCAN_LOG" 2>&1
    SCAN_RC=$?
    set -e
    echo "[$(date -Is)] run_scan.py finished (rc=${SCAN_RC}); syncing last_run.json..."
    scp -q -o BatchMode=yes -o ConnectTimeout=20 \
        lean-dev:/home/zavdi/rust-miri-scanner/state/last_run.json \
        "${STATE_DIR}/last_run.json" 2>/dev/null || true

    BATCH_BRIEF="$(/usr/bin/python3 - "${STATE_DIR}/last_run.json" <<'PY' 2>/dev/null || true
import json, sys
from pathlib import Path

p = Path(sys.argv[1])
if not p.is_file():
    sys.exit(0)
d = json.loads(p.read_text(encoding="utf-8"))
results = d.get("results") or []
top = sorted(results, key=lambda r: int(r.get("unsafe_count") or 0), reverse=True)[:2]
print(f"Batch summary: scanned={d.get('scanned', len(results))} counts={d.get('counts', {})} candidates={len(d.get('candidates') or [])} filed={d.get('filed_count', 0)}")
if top:
    print("Top 2 highest-unsafe-count crates:")
    for i, r in enumerate(top, 1):
        print(f"  {i}. {r.get('name')} | unsafe_count={r.get('unsafe_count', '?')} | status={r.get('status')} | repo={r.get('repository', 'unknown')}")
PY
)"
    SCAN_TAIL="$(tail -n 20 "$SCAN_LOG" 2>/dev/null || true)"
    PROMPT="Batch ${CYCLE}/${MAX_CYCLES} (page=${PAGE}, crates=${CRATES_PER_CYCLE}, run_scan_rc=${SCAN_RC}).
${BATCH_BRIEF}

run_scan.py tail:
${SCAN_TAIL}

Audit the top 2 highest-unsafe-count crates listed above now (wrap each cargo/miri command in timeout 90) and end with MIRI_SUMMARY: scanned=X candidates=Y filed=Z"

    echo "[$(date -Is)] --- Cycle ${CYCLE}/${MAX_CYCLES}: fresh LLM audit turn (model=${AGY_MODEL}, 20m cap) ---"
    /usr/bin/python3 "$AGY_WARM" \
        --model "$AGY_MODEL" \
        --static-prefix "$STATIC_PREFIX" \
        --prompt "$PROMPT" \
        --fresh \
        --print-timeout 18m \
        --wall-timeout 1200 || true
done
