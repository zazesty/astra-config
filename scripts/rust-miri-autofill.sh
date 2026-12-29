#!/usr/bin/env bash
# rust-miri-autofill.sh — Rust Safe-API Miri UB Scanner on lean-dev (2-hour wave timer).
# Normal days (>24h to weekly reset): max 3x30m cycles/day, <=4% daily burn, >=72% weekly, >=20% 5h
#   (pauses on 5h floor and resumes on next 2h tick; exits in <1s without booting VM once daily cap met).
# Overtime (<=24h to weekly reset & weekly_remaining > 30%): waves of up to 12x30m cycles (4h VM TTL)
#   draining down to 30% weekly remaining (pausing & deallocating VM whenever 5h hits 20%).
# Daily GitHub issue cap: max 6 filed issues/day across all waves.
# Slow >5m cargo miri sweeps (run_scan.py) run OUTSIDE LLM turns to preserve the ~4-5m KV cache TTL;
# each audit turn starts fresh (--fresh) because the 4-10m scan gap expires the KV cache anyway.
set -euo pipefail

export PATH="/root/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export HOME="/root"

FV_NOTIFY="/root/astra-config/scripts/fv-tools/fv_notify.py"
AGY_WARM="/root/astra-config/scripts/agy-warm-turn.py"
DRIP_QUEUE="/root/astra-config/scripts/miri-drip-queue.py"
STATE_DIR="/root/.local/state/rust-miri-scanner"
LOG="${STATE_DIR}/autofill.log"
DAILY_STATE="${STATE_DIR}/daily-state.json"
AGY_MODEL="${MIRI_AGY_MODEL:-gemini-4-neon-medium}"
CRATES_PER_CYCLE="${MIRI_CRATES_PER_CYCLE:-15}"
SCAN_TIMEOUT_S="${MIRI_SCAN_TIMEOUT_S:-1200}"
NORMAL_MAX_CYCLES="${MIRI_NORMAL_MAX_CYCLES:-3}"
OVERTIME_MAX_CYCLES="${MIRI_OVERTIME_MAX_CYCLES:-12}"
MAX_FILED_PER_DAY="${MIRI_MAX_FILED_PER_DAY:-6}"
mkdir -p "$STATE_DIR"

exec >> "$LOG" 2>&1
echo "================================================================"
echo "[$(date -Is)] rust-miri-autofill starting (model=${AGY_MODEL}, crates/cycle=${CRATES_PER_CYCLE})"

if systemctl is-active --quiet fv-nightly.service || systemctl is-active --quiet miri-backfill-5.service || systemctl list-units --type=service --state=running 'lvt-city-*' --no-legend | grep -q .; then
    echo "[$(date -Is)] Another lean-dev job is active; skipping Miri run."
    exit 0
fi

TODAY_PT="$(TZ=America/Los_Angeles date +%Y-%m-%d)"
read -r NORMAL_DONE NORMAL_START_WEEKLY FILED_TODAY <<<"$(/usr/bin/python3 - "$DAILY_STATE" "$TODAY_PT" <<'PY'
import json, sys
from pathlib import Path
p, today = Path(sys.argv[1]), sys.argv[2]
d = {}
if p.is_file():
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if raw.get("date") == today:
            d = raw
    except Exception:
        pass
print(int(d.get("normal_cycles_done", 0)), d.get("normal_start_weekly") or "-", int(d.get("filed_today", 0)))
PY
)"
[[ "$NORMAL_START_WEEKLY" == "-" ]] && NORMAL_START_WEEKLY=""

Q_ARGS=(check-quota)
if [[ -n "$NORMAL_START_WEEKLY" ]]; then
    Q_ARGS+=(--start-weekly "$NORMAL_START_WEEKLY")
fi
Q0_JSON="$(/usr/bin/python3 "$FV_NOTIFY" "${Q_ARGS[@]}" 2>/dev/null || true)"
read -r Q0_OK CUR_WEEKLY OVERTIME <<<"$(/usr/bin/python3 -c '
import json, sys
try:
    d = json.loads(sys.argv[1])
    print("1" if d.get("ok") else "0", d.get("weekly_remaining", ""), "1" if d.get("overtime") else "0")
except Exception:
    print("0", "", "0")
' "$Q0_JSON")"
save_daily_state() {
    /usr/bin/python3 - "$DAILY_STATE" "$TODAY_PT" "$NORMAL_DONE" "${NORMAL_START_WEEKLY:-$START_WEEKLY}" "$FILED_TODAY" <<'PY'
import json, os, sys
from pathlib import Path
p, today, ndone, sw, filed = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]), sys.argv[4], int(sys.argv[5])
payload = {
    "date": today,
    "normal_cycles_done": ndone,
    "normal_start_weekly": int(sw) if sw.isdigit() else None,
    "filed_today": filed,
}
tmp = p.with_suffix(".tmp")
tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
os.replace(tmp, p)
PY
}

echo "[$(date -Is)] Initial quota (today=${TODAY_PT} normal_done=${NORMAL_DONE}/${NORMAL_MAX_CYCLES} filed_today=${FILED_TODAY}/${MAX_FILED_PER_DAY}): $Q0_JSON"

# Drain persistent overflow queue at most 1 per 2h tick (still <= MAX_FILED_PER_DAY; no VM boot required).
if [[ -x "$DRIP_QUEUE" || -f "$DRIP_QUEUE" ]] && [[ "$FILED_TODAY" -lt "$MAX_FILED_PER_DAY" ]]; then
    DRAIN_OUT="$(/usr/bin/python3 "$DRIP_QUEUE" drain --max 1 2>&1 || true)"
    DRAIN_FILED="$(printf '%s\n' "$DRAIN_OUT" | sed -n 's/^FILED_COUNT=\([0-9][0-9]*\)$/\1/p' | tail -n1)"
    DRAIN_FILED="${DRAIN_FILED:-0}"
    if [[ "$DRAIN_FILED" -gt 0 ]]; then
        echo "[$(date -Is)] Drained ${DRAIN_FILED} queued overflow finding(s):"
        printf '%s\n' "$DRAIN_OUT"
        FILED_TODAY=$(( FILED_TODAY + DRAIN_FILED ))
        save_daily_state
    elif printf '%s\n' "$DRAIN_OUT" | grep -qE 'WARN:|SKIP '; then
        echo "[$(date -Is)] Drip queue note:"
        printf '%s\n' "$DRAIN_OUT"
    fi
fi

if [[ "$Q0_OK" != "1" ]]; then
    echo "[$(date -Is)] Quota guard blocked start; exiting (no VM boot)."
    exit 0
fi

if [[ "$OVERTIME" == "1" ]]; then
    MAX_CYCLES="$OVERTIME_MAX_CYCLES"
    START_WEEKLY="$CUR_WEEKLY"
    VM_TTL="4h"
    echo "[$(date -Is)] Overtime wave active (<=24h to weekly reset, draining toward 30% remaining, max ${MAX_CYCLES} cycles/wave)."
else
    if [[ "$NORMAL_DONE" -ge "$NORMAL_MAX_CYCLES" ]]; then
        echo "[$(date -Is)] Normal daily cycle cap reached (${NORMAL_DONE}/${NORMAL_MAX_CYCLES}); exiting (no VM boot)."
        exit 0
    fi
    MAX_CYCLES=$(( NORMAL_MAX_CYCLES - NORMAL_DONE ))
    START_WEEKLY="${NORMAL_START_WEEKLY:-$CUR_WEEKLY}"
    VM_TTL="120m"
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
read -r -d '' STATIC_PREFIX <<'EOF' || true
You are auditing Rust Safe-API Miri UB scan batches on lean-dev (SSH: ssh lean-dev, dir: /home/zavdi/rust-miri-scanner).
Invariant rules for every batch in this session:
1. Stages 1-4 (run_scan.py) have ALREADY been executed outside this LLM turn to keep your session warm within the prompt cache TTL. Do NOT re-run run_scan.py.
2. The top 2 highest-unsafe-count crates from this batch (with repo URLs and scan statuses) are already provided in the prompt—start auditing them directly without extra lookup SSH calls. Test whether a <30-line #![forbid(unsafe_code)] safe-API driver triggers UB under cargo +nightly miri run.
3. Cache hygiene: wrap every single cargo/miri/git command in timeout 90 (keep every shell call <90-120s) so the ~4-5m KV cache never expires mid-turn.
4. If verified 2/2 on fresh upstream HEAD and deduped, auto-file via dedup_and_file.py (OMA_GITHUB_TOKEN from /root/.local/state/oma-nightly/github.env on zaz-astra, max 2/run, never write token to disk on lean-dev). Prefer fixing/reporting the upstream root cause (e.g., codegen like gtk-rs/gir) over filing multiple downstream generated `-sys` crates.
5. Update/copy lean-dev:~/rust-miri-scanner/state/last_run.json to /root/.local/state/rust-miri-scanner/last_run.json if you recorded new findings.
6. Do NOT deallocate lean-dev.
7. End every turn with one terse line: MIRI_SUMMARY: scanned=X candidates=Y filed=Z
EOF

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
    NEXT_PAGE=$(( PAGE + 2 ))
    echo "$NEXT_PAGE" > "$PAGE_FILE"

    echo "[$(date -Is)] --- Cycle ${CYCLE}/${MAX_CYCLES}: running run_scan.py OUTSIDE LLM turn (page=${PAGE}, crates=${CRATES_PER_CYCLE}, filed_today=${FILED_TODAY}/${MAX_FILED_PER_DAY}) ---"
    SCAN_LOG="${STATE_DIR}/scan-cycle-${CYCLE}.log"
    DRY_FLAG=""
    if [[ "$FILED_TODAY" -ge "$MAX_FILED_PER_DAY" ]]; then
        DRY_FLAG="--dry-run"
    fi
    set +e
    timeout "$SCAN_TIMEOUT_S" ssh -o BatchMode=yes -o ConnectTimeout=20 lean-dev \
        "cd /home/zavdi/rust-miri-scanner && python3 run_scan.py --max-crates ${CRATES_PER_CYCLE} --start-page ${PAGE} --timeout-s 90 ${DRY_FLAG}" \
        > "$SCAN_LOG" 2>&1
    SCAN_RC=$?
    set -e
    echo "[$(date -Is)] run_scan.py finished (rc=${SCAN_RC}); syncing last_run.json..."
    scp -q -o BatchMode=yes -o ConnectTimeout=20 \
        lean-dev:/home/zavdi/rust-miri-scanner/state/last_run.json \
        "${STATE_DIR}/last_run.json" 2>/dev/null || true

    if [[ "$SCAN_RC" -eq 0 ]]; then
        EMPTY_SCAN="$(/usr/bin/python3 - "${STATE_DIR}/last_run.json" <<'PY' 2>/dev/null || echo 0
import json, sys
from pathlib import Path
p = Path(sys.argv[1])
if not p.is_file():
    print(0)
    raise SystemExit(0)
d = json.loads(p.read_text(encoding="utf-8"))
ts = int(d.get("targets_selected") or 0)
sc = int(d.get("scanned") or 0)
res = len(d.get("results") or [])
print(1 if (ts == 0 and sc == 0 and res == 0) else 0)
PY
)"
        if [[ "$EMPTY_SCAN" == "1" ]]; then
            echo "[$(date -Is)] --- Cycle ${CYCLE}/${MAX_CYCLES}: 0 targets selected on page=${PAGE}; skipping LLM audit turn ---"
            echo "MIRI_SUMMARY: scanned=0 candidates=0 filed=0"
            if [[ "$OVERTIME" != "1" ]]; then
                NORMAL_DONE=$(( NORMAL_DONE + 1 ))
            fi
            save_daily_state
            continue
        fi
    fi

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
    REMAINING_FILES=$(( MAX_FILED_PER_DAY - FILED_TODAY ))
    if [[ "$REMAINING_FILES" -lt 0 ]]; then REMAINING_FILES=0; fi
    FILE_RULE="Daily GitHub filing budget remaining today: ${REMAINING_FILES} (max ${MAX_FILED_PER_DAY}/day). If 0, verify and record findings in last_run.json WITHOUT filing new GitHub issues."
    SCAN_TAIL="$(tail -n 20 "$SCAN_LOG" 2>/dev/null || true)"
    PROMPT="Batch ${CYCLE}/${MAX_CYCLES} (page=${PAGE}, crates=${CRATES_PER_CYCLE}, run_scan_rc=${SCAN_RC}).
${FILE_RULE}
${BATCH_BRIEF}

run_scan.py tail:
${SCAN_TAIL}

Audit the top 2 highest-unsafe-count crates listed above now (wrap each cargo/miri command in timeout 90) and end with MIRI_SUMMARY: scanned=X candidates=Y filed=Z"

    echo "[$(date -Is)] --- Cycle ${CYCLE}/${MAX_CYCLES}: fresh LLM audit turn (model=${AGY_MODEL}, 20m cap) ---"
    TURN_OUT="$(/usr/bin/python3 "$AGY_WARM" \
        --model "$AGY_MODEL" \
        --static-prefix "$STATIC_PREFIX" \
        --prompt "$PROMPT" \
        --fresh \
        --print-timeout 18m \
        --wall-timeout 1200 2>&1 || true)"
    printf '%s\n' "$TURN_OUT"

    CYCLE_FILED="$(/usr/bin/python3 - "${STATE_DIR}/last_run.json" "$TURN_OUT" <<'PY' 2>/dev/null || echo 0
import json, re, sys
from pathlib import Path
f_scan = 0
p = Path(sys.argv[1])
if p.is_file():
    try:
        f_scan = int(json.loads(p.read_text(encoding="utf-8")).get("filed_count") or 0)
    except Exception:
        pass
m = re.findall(r"MIRI_SUMMARY:[^\n]*\bfiled=(\d+)", sys.argv[2])
f_llm = int(m[-1]) if m else 0
print(max(f_scan, f_llm))
PY
)"
    FILED_TODAY=$(( FILED_TODAY + CYCLE_FILED ))
    if [[ -f "$DRIP_QUEUE" ]]; then
        HARV_OUT="$(/usr/bin/python3 "$DRIP_QUEUE" harvest "${STATE_DIR}/last_run.json" 2>&1 || true)"
        echo "[$(date -Is)] Drip queue harvest: ${HARV_OUT}"
    fi
    if [[ "$OVERTIME" != "1" ]]; then
        NORMAL_DONE=$(( NORMAL_DONE + 1 ))
    fi
    save_daily_state
done
