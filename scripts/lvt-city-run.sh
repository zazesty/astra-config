#!/usr/bin/env bash
# lvt-city-run.sh — Detached LVTShift city runner on lean-dev with
# Helium High -> Neon Medium auto-escalation on verify_lvt_gate failure,
# and warm --conversation <id> reuse per model phase with static leading prefixes.
#
# Usage:
#   lvt-city-run.sh <city_slug> <state_abbr> [branch]
#   lvt-city-run.sh --batch <city1:ST[:branch]> [city2:ST[:branch] ...]
set -euo pipefail

export PATH="/root/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export HOME="/root"

FV_NOTIFY="/root/astra-config/scripts/fv-tools/fv_notify.py"
AGY_WARM="/root/astra-config/scripts/agy-warm-turn.py"
OUT_DIR="/root/.local/state/cle-lvt"
mkdir -p "$OUT_DIR"

SPECS=()
if [[ "${1:-}" == "--batch" ]]; then
  shift
  if [[ $# -eq 0 ]]; then
    echo "Usage: lvt-city-run.sh --batch <city1:ST[:branch]> [city2:ST[:branch] ...]" >&2
    exit 2
  fi
  SPECS=("$@")
  FIRST_CITY="${SPECS[0]%%:*}"
  UNIT_TAG="batch-${FIRST_CITY}-$(date +%Y%m%d-%H%M%S)"
  DESC="LVTShift warm batch (${#SPECS[@]} cities)"
else
  CITY="${1:?Usage: lvt-city-run.sh <city_slug> <state_abbr> [branch]}"
  STATE="${2:?Usage: lvt-city-run.sh <city_slug> <state_abbr> [branch]}"
  BRANCH="${3:-feat/lvt-${CITY}-${STATE,,}}"
  SPECS=("${CITY}:${STATE}:${BRANCH}")
  UNIT_TAG="${CITY}-$(date +%Y%m%d-%H%M%S)"
  DESC="LVTShift auto-escalate run for ${CITY}, ${STATE}"
fi

LOG="${OUT_DIR}/run-${UNIT_TAG}.log"
SPEC_FILE="${OUT_DIR}/specs-${UNIT_TAG}.txt"
printf '%s\n' "${SPECS[@]}" > "$SPEC_FILE"

exec systemd-run \
  --unit="lvt-city-${UNIT_TAG}" \
  --description="${DESC}" \
  bash -lc "
    set -uo pipefail
    exec >> '${LOG}' 2>&1
    echo \"[\$(date -Is)] Starting ${DESC}\"

    cleanup() {
      rm -f '${SPEC_FILE}'
      /root/astra-config/scripts/lean-vm.sh stop >/dev/null 2>&1 || \
        az vm deallocate --name lean-dev --resource-group RG-LEAN-DEV --no-wait >/dev/null 2>&1 || true
      echo \"[\$(date -Is)] lean-dev deallocated.\"
    }
    trap cleanup EXIT

    check_quota() {
      local q_json q_ok
      q_json=\"\$(/usr/bin/python3 '${FV_NOTIFY}' check-quota 2>/dev/null || true)\"
      q_ok=\"\$(/usr/bin/python3 -c 'import json,sys; d=json.loads(sys.argv[1]); print(\"1\" if d.get(\"ok\") else \"0\")' \"\$q_json\" 2>/dev/null || echo 0)\"
      echo \"[\$(date -Is)] Quota: \$q_json\"
      [[ \"\$q_ok\" == '1' ]]
    }

    if ! check_quota; then
      echo 'Quota guard blocked run.'
      exit 0
    fi

    /root/astra-config/scripts/lean-vm.sh start --ttl 2h

    STATIC_PREFIX='You are modeling US cities in /home/zavdi/cle-lvt/LVTShift on lean-dev (via ssh lean-dev, venv /home/zavdi/cle-lvt/.venv).
Invariant workflow for every city in this session:
1. Branch cleanly from origin/main on the requested branch name.
2. Ingest real parcel + tax roll + official certified municipal levy.
3. Run lvt/verify_lvt_gate.py — ALL hard gates must pass: triad>=98%, value conservation<=0.01%, value-weighted match>=98%, certified levy<=1.0%, revenue neutrality<=0.1%.
4. Execute cities/<city>/model.ipynb, delete raw downloads, run pytest tests/ -v (100% pass), commit clean files.
5. Cache hygiene: keep every individual shell command <120s (use timeout 120 on slow downloads/nbconvert or chunk large fetches) so the ~4-5m KV cache never expires mid-turn.
6. Do NOT deallocate lean-dev.
7. End every turn with one line: LVT_GATE_STATUS: city=<city> gates_pass=yes/no levy_err=X% neutrality_err=Y%'

    CONV_HELIUM='${OUT_DIR}/conv-gemini-helium-high.json'
    CONV_NEON='${OUT_DIR}/conv-gemini-4-neon-medium.json'
    # Keep <=240s (4m) strictly inside the ~4-5m KV cache TTL; reusing after expiry re-bills the prior city uncached.
    CONV_TTL=\"\${LVT_CONV_TTL_S:-240}\"
    CONV_MAX=\"\${LVT_CONV_MAX_USES:-4}\"

    OVERALL_RC=0
    while IFS=: read -r CITY STATE BRANCH; do
      [[ -z \"\$CITY\" ]] && continue
      [[ -z \"\$BRANCH\" ]] && BRANCH=\"feat/lvt-\${CITY}-\${STATE,,}\"

      if ! check_quota; then
        echo \"Quota guard blocked \${CITY}, \${STATE}; stopping batch.\"
        OVERALL_RC=1
        break
      fi

      TASK=\"Target city: \${CITY}, \${STATE} (branch: \${BRANCH}).
Model \${CITY}, \${STATE} now and end with: LVT_GATE_STATUS: city=\${CITY} gates_pass=yes/no levy_err=X% neutrality_err=Y%\"

      echo \"--- [\${CITY}, \${STATE}] Leg 1: gemini-helium-high (warm phase) ---\"
      set +e
      OUT1=\"\$(/usr/bin/python3 '${AGY_WARM}' \
        --model gemini-helium-high \
        --static-prefix \"\$STATIC_PREFIX\" \
        --prompt \"\$TASK\" \
        --state-file \"\$CONV_HELIUM\" \
        --max-age-s \"\$CONV_TTL\" \
        --max-uses \"\$CONV_MAX\" \
        --print-timeout 23m \
        --wall-timeout 1500 2>&1)\"
      RC1=\$?
      set -e
      echo \"\$OUT1\"
      if [[ \$RC1 -eq 0 ]] && printf '%s\n' \"\$OUT1\" | grep -q 'LVT_GATE_STATUS:.*gates_pass=yes'; then
        echo \"SUCCESS [\${CITY}] on gemini-helium-high — no escalation needed.\"
        continue
      fi

      echo \"--- [\${CITY}, \${STATE}] Escalating to gemini-4-neon-medium (warm phase; Leg 1 rc=\$RC1) ---\"
      if ! check_quota; then
        echo 'Quota guard blocked Neon Medium escalation.'
        OVERALL_RC=1
        break
      fi
      set +e
      OUT2=\"\$(/usr/bin/python3 '${AGY_WARM}' \
        --model gemini-4-neon-medium \
        --static-prefix \"\$STATIC_PREFIX\" \
        --prompt \"\$TASK\" \
        --state-file \"\$CONV_NEON\" \
        --max-age-s \"\$CONV_TTL\" \
        --max-uses \"\$CONV_MAX\" \
        --print-timeout 23m \
        --wall-timeout 1500 2>&1)\"
      RC2=\$?
      set -e
      echo \"\$OUT2\"
      if [[ \$RC2 -ne 0 ]] || ! printf '%s\n' \"\$OUT2\" | grep -q 'LVT_GATE_STATUS:.*gates_pass=yes'; then
        OVERALL_RC=1
      fi
    done < '${SPEC_FILE}'

    exit \"\$OVERALL_RC\"
  "
