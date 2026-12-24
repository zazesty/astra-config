#!/usr/bin/env bash
# fv-nightly.sh — Unified zero-touch Rust std / Kani formal verification runner on Azure VM lean-dev.
#
# Modes / flags:
#   --pilot               : Timed 1-proof pilot (45m active / 90m outer timeout, Photon callback guaranteed).
#   --runner codex|agy    : Override runner (also supports FV_RUNNER env or config.json {"runner": "codex"|"agy"}).
#   (default)             : Nightly breadth-first run (60m active / 100m outer timeout).
set -euo pipefail

export PATH="/root/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export HOME="/root"

MODE="nightly"
RUNNER_ARG=""
FAIL_ON_LOCK=0
while [[ $# -gt 0 ]]; do
    case "$1" in
        --pilot)
            MODE="pilot"
            shift
            ;;
        --fail-on-lock)
            FAIL_ON_LOCK=1
            shift
            ;;
        --runner)
            RUNNER_ARG="${2:-}"
            shift 2
            ;;
        --runner=*)
            RUNNER_ARG="${1#*=}"
            shift
            ;;
        *)
            echo "Unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

SSH_OPTS=(-o ConnectTimeout=10 -o BatchMode=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=6)

VM_NAME="lean-dev"
VM_RG="RG-LEAN-DEV"
LOG_DIR="$HOME/.local/state/fv-nightly"
COMPANION_DIR="/root/rust-std-kani-proofs"
GITHUB_ENV="/root/.local/state/oma-nightly/github.env"
VERIFY_GATE="/root/astra-config/scripts/fv-tools/verify_gate.py"
FV_NOTIFY="/root/astra-config/scripts/fv-tools/fv_notify.py"
LOCK_FILE="/run/lock/fv-nightly.lock"
OMA_LOCK_FILE="/run/lock/oma-nightly.lock"

mkdir -p "$LOG_DIR" /run/lock
LOG="$LOG_DIR/$(date +%F)-${MODE}.log"
exec >>"$LOG" 2>&1

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "[$(date -Is)] Another fv-nightly run is already active; exiting."
    if [[ "$FAIL_ON_LOCK" -eq 1 ]]; then
        exit 75
    fi
    exit 0
fi

# Never collide with a live legacy oma-nightly run on lean-dev.
if [[ -f "$OMA_LOCK_FILE" ]]; then
    exec 8>"$OMA_LOCK_FILE"
    if ! flock -n 8; then
        echo "[$(date -Is)] oma-nightly holds $OMA_LOCK_FILE; skipping fv-${MODE}."
        exit 0
    fi
fi

START_EPOCH=$(date +%s)
VM_STARTED=0
RUN_STATUS="failed"
RUN_SUMMARY="aborted before completion"
RUN_PROOFS=0
RUN_UNSAFE=0
RUN_PEAK_RSS=0
COMMIT_URL=""

echo "================================================================"
echo "[$(date -Is)] Starting fv-${MODE} run (Rust std + Kani on $VM_NAME)"

push_companion() {
    if [[ ! -f "$GITHUB_ENV" ]]; then
        echo "[$(date -Is)] WARN: missing $GITHUB_ENV; cannot push companion repo."
        return 0
    fi
    local askpass
    askpass="$(mktemp)"
    chmod 700 "$askpass"
    cat >"$askpass" <<'EOF'
#!/usr/bin/env bash
case "$1" in
  *Username*) printf 'x-access-token\n' ;;
  *) sed -n 's/^OMA_GITHUB_TOKEN=//p' /root/.local/state/oma-nightly/github.env | head -n1 ;;
esac
EOF
    local sha
    if GIT_ASKPASS="$askpass" GIT_TERMINAL_PROMPT=0 git -C "$COMPANION_DIR" push origin main; then
        sha="$(git -C "$COMPANION_DIR" rev-parse --short HEAD)"
        COMMIT_URL="https://github.com/zazesty/rust-std-kani-proofs/commit/${sha}"
        echo "[$(date -Is)] Pushed companion repo commit $sha"
    else
        echo "[$(date -Is)] WARN: push to companion repo failed"
    fi
    rm -f "$askpass"
}

pull_and_record_bundles() {
    local staging="$LOG_DIR/pulled-out"
    rm -rf "$staging"
    mkdir -p "$staging"
    if scp -q -r "${SSH_OPTS[@]}" \
        "$VM_NAME:~/fv-work/out/." "$staging/" 2>/dev/null; then
        local count=0
        local unsafe_count=0
        local max_rss=0
        shopt -s nullglob
        for bundle in "$staging"/*.bundle.json; do
            echo "[$(date -Is)] Recording bundle: $(basename "$bundle")"
            if /usr/bin/python3 "$VERIFY_GATE" record-proof \
                --companion "$COMPANION_DIR" --bundle "$bundle"; then
                count=$((count + 1))
                local meta_info
                meta_info="$(/usr/bin/python3 -c '
import json, sys
b = json.load(open(sys.argv[1]))
print(1 if b.get("meta", {}).get("is_unsafe") else 0, b.get("receipt", {}).get("peak_rss_mb", 0))
' "$bundle" 2>/dev/null || echo "0 0")"
                local is_u rss
                read -r is_u rss <<<"$meta_info"
                if [[ "$is_u" == "1" ]]; then
                    unsafe_count=$((unsafe_count + 1))
                fi
                if /usr/bin/python3 -c "import sys; sys.exit(0 if float(sys.argv[1]) > float(sys.argv[2]) else 1)" "$rss" "$max_rss"; then
                    max_rss="$rss"
                fi
            fi
        done
        shopt -u nullglob
        if [[ "$count" -gt 0 ]]; then
            RUN_PROOFS="$count"
            RUN_UNSAFE="$unsafe_count"
            RUN_PEAK_RSS="$max_rss"
            git -C "$COMPANION_DIR" add ledger.jsonl README.md proofs/
            if ! git -C "$COMPANION_DIR" diff --cached --quiet; then
                git -C "$COMPANION_DIR" commit -m "fv(${MODE}): record ${count} verified Kani harness(es)"
                push_companion
            fi
            ssh "${SSH_OPTS[@]}" "$VM_NAME" 'rm -f ~/fv-work/out/*.bundle.json' 2>/dev/null || true
        fi
    fi
    rm -rf "$staging"
}

cleanup() {
    local rc=$?
    if [[ "$VM_STARTED" -eq 1 ]]; then
        pull_and_record_bundles || true
    fi
    echo "[$(date -Is)] Cleanup triggered (exit=$rc); deallocating $VM_NAME..."
    if ! az vm deallocate --name "$VM_NAME" --resource-group "$VM_RG" >/dev/null 2>&1; then
        az vm deallocate --name "$VM_NAME" --resource-group "$VM_RG" --no-wait >/dev/null 2>&1 || true
    fi
    local elapsed=$(( $(date +%s) - START_EPOCH ))
    if [[ "$rc" -eq 0 && "$RUN_STATUS" != "ok" ]]; then
        RUN_STATUS="ok"
    fi
    echo "[$(date -Is)] Recording run status=$RUN_STATUS proofs=$RUN_PROOFS elapsed=${elapsed}s"
    /usr/bin/python3 "$FV_NOTIFY" record-run \
        --status "$RUN_STATUS" \
        --mode "$MODE" \
        --proofs "$RUN_PROOFS" \
        --unsafe-fns "$RUN_UNSAFE" \
        --runtime-sec "$elapsed" \
        --peak-rss-mb "$RUN_PEAK_RSS" \
        --summary "$RUN_SUMMARY" \
        --commit-url "$COMMIT_URL" || true
    echo "[$(date -Is)] fv-${MODE} finished."
}
trap cleanup EXIT

# Read pinned commits from companion repo PIN.toml.
VERIFY_COMMIT="$(sed -n 's/^verify_rust_std_commit *= *"\([^"]*\)".*/\1/p' "$COMPANION_DIR/PIN.toml" | head -n1)"
RUST_TOOLCHAIN="$(sed -n 's/^rust_toolchain *= *"\([^"]*\)".*/\1/p' "$COMPANION_DIR/PIN.toml" | head -n1)"
VERIFY_REPO="$(sed -n 's/^verify_rust_std_repo *= *"\([^"]*\)".*/\1/p' "$COMPANION_DIR/PIN.toml" | head -n1)"

if [[ -z "$VERIFY_COMMIT" || -z "$RUST_TOOLCHAIN" || -z "$VERIFY_REPO" ]]; then
    RUN_SUMMARY="missing pin values in $COMPANION_DIR/PIN.toml"
    echo "[$(date -Is)] ERROR: $RUN_SUMMARY"
    exit 1
fi

echo "[$(date -Is)] Booting Azure VM $VM_NAME ($VM_RG)..."
if ! az vm start --name "$VM_NAME" --resource-group "$VM_RG" >/dev/null; then
    RUN_SUMMARY="az vm start failed"
    exit 1
fi
VM_STARTED=1

SSH_OK=0
for _ in $(seq 1 24); do
    if ssh -o ConnectTimeout=5 -o BatchMode=yes "$VM_NAME" 'true' 2>/dev/null; then
        SSH_OK=1
        break
    fi
    sleep 5
done

if [[ "$SSH_OK" -ne 1 ]]; then
    RUN_SUMMARY="SSH to $VM_NAME timed out after 120s"
    echo "[$(date -Is)] ERROR: $RUN_SUMMARY"
    exit 1
fi
echo "[$(date -Is)] SSH ready on $VM_NAME."

# Upload verify_gate.py to ~/fv-work/
ssh "${SSH_OPTS[@]}" "$VM_NAME" 'mkdir -p ~/fv-work/out'
scp -q "${SSH_OPTS[@]}" "$VERIFY_GATE" "$VM_NAME:~/fv-work/verify_gate.py"

# Idempotent bootstrap on lean-dev (preserves Kani build cache; never runs git clean -fdx).
echo "[$(date -Is)] Bootstrapping verify-rust-std ($VERIFY_COMMIT) + $RUST_TOOLCHAIN on $VM_NAME..."
if ! ssh "${SSH_OPTS[@]}" "$VM_NAME" \
    bash -s -- "$VERIFY_REPO" "$VERIFY_COMMIT" "$RUST_TOOLCHAIN" <<'BOOT_EOF'
set -euo pipefail
REPO_URL="$1"
COMMIT="$2"
TOOLCHAIN="$3"

FREE_GB=$(df -BG / | awk 'NR==2 {gsub(/G/,"",$4); print $4}')
if [[ "${FREE_GB:-0}" -lt 20 ]]; then
    echo "[boot] ERROR: only ${FREE_GB}G free on / (need >=20G)" >&2
    exit 1
fi

export PATH="$HOME/.cargo/bin:$PATH"
if ! command -v jq >/dev/null 2>&1 || ! command -v /usr/bin/time >/dev/null 2>&1; then
    sudo apt-get update -qq && sudo apt-get install -y -qq jq time unzip build-essential pkg-config libssl-dev
fi

if ! command -v rustup >/dev/null 2>&1; then
    curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain "$TOOLCHAIN"
    export PATH="$HOME/.cargo/bin:$PATH"
fi

rustup toolchain install "$TOOLCHAIN" --component llvm-tools-preview --component rustc-dev --component rust-src --component rustfmt

if [[ ! -d ~/verify-rust-std/.git ]]; then
    mkdir -p ~/verify-rust-std
    cd ~/verify-rust-std
    git init .
    git remote add origin "$REPO_URL"
    git fetch --depth 1 origin "$COMMIT"
    git checkout "$COMMIT"
    git submodule update --init --recursive --depth 1 || true
else
    cd ~/verify-rust-std
    git reset --hard HEAD
    git clean -fd library/
    CUR="$(git rev-parse HEAD)"
    if [[ "$CUR" != "$COMMIT" ]]; then
        git fetch --depth 1 origin "$COMMIT"
        git checkout "$COMMIT"
        git submodule update --init --recursive --depth 1 || true
    fi
fi

# Fast Kani check: avoid compiling all of std via `run-kani.sh --run list` on every warm boot
# (compiling all crates takes >20m on 2 vCPUs and drops SSH). Only warm-install if kani_build is missing.
export KANI_JOBS=1
export PATH="$HOME/.cargo/bin:$PATH"
if [[ -x "$HOME/verify-rust-std/kani_build/scripts/kani" ]] && "$HOME/verify-rust-std/kani_build/scripts/kani" --version; then
    echo "[boot] Kani toolchain already cached in ~/verify-rust-std/kani_build"
else
    echo "[boot] Kani not yet cached; warming via run-kani.sh --run list..."
    bash ~/verify-rust-std/scripts/run-kani.sh --path ~/verify-rust-std --run list || {
        echo "[boot] WARN: run-kani.sh --run list exited non-zero; agent will inspect."
    }
fi
echo "[boot] READY HEAD=$(git -C ~/verify-rust-std rev-parse --short HEAD) free=${FREE_GB}G"
BOOT_EOF
then
    RUN_SUMMARY="lean-dev bootstrap failed"
    echo "[$(date -Is)] ERROR: $RUN_SUMMARY"
    exit 1
fi

EXISTING_HARNESSES="$(/usr/bin/python3 -c '
import json
from pathlib import Path
p = Path("/root/rust-std-kani-proofs/ledger.jsonl")
names = []
if p.exists():
    for ln in p.read_text().splitlines():
        if ln.strip():
            names.append(json.loads(ln).get("harness_name", ""))
print(", ".join(n for n in names if n) or "none")
')"

if [[ "$MODE" == "pilot" ]]; then
    ACTIVE_MINS="${FV_ACTIVE_MINS:-45}"
    OUTER_TIMEOUT="${FV_OUTER_TIMEOUT:-90m}"
    PRINT_TIMEOUT="${FV_PRINT_TIMEOUT:-1h10m}"
    GOAL_LINE="This is a timed PILOT run: prove and verify exactly 1 clean unclaimed unsafe function harness, save the verified bundle, then stop cleanly."
else
    ACTIVE_MINS="${FV_ACTIVE_MINS:-60}"
    if [[ -n "${FV_ACTIVE_MINS:-}" ]]; then
        OUTER_TIMEOUT="${FV_OUTER_TIMEOUT:-$(( ACTIVE_MINS + 15 ))m}"
        PRINT_TIMEOUT="${FV_PRINT_TIMEOUT:-$(( ACTIVE_MINS + 10 ))m}"
    else
        OUTER_TIMEOUT="${FV_OUTER_TIMEOUT:-100m}"
        PRINT_TIMEOUT="${FV_PRINT_TIMEOUT:-1h25m}"
    fi
    GOAL_LINE="Work breadth-first until wrap-up time, proving and verifying as many clean unclaimed unsafe function harnesses as fit cleanly."
fi

WRAP_TIME="$(date -d "@$(( $(date +%s) + ACTIVE_MINS * 60 ))" "+%H:%M %Z")"

HARNESS_TIMEOUT_SEC="${FV_HARNESS_TIMEOUT_SEC:-900}"

read -r -d '' PROMPT <<EOF || true
Work on lean-dev (via ssh lean-dev) in ~/verify-rust-std (already pinned to verify-rust-std commit ${VERIFY_COMMIT}, Rust ${RUST_TOOLCHAIN}, with ~/fv-work/verify_gate.py uploaded).
You are running an autonomous ${MODE} session for our unified Rust std + Kani formal verification companion repo (zazesty/rust-std-kani-proofs).

${GOAL_LINE}
Active solving deadline: ${WRAP_TIME}.

Already-proved harnesses (skip these): ${EXISTING_HARNESSES}

Rules:
1. Pick a small, self-contained, unclaimed \`unsafe\` function in \`core\` or \`alloc\` from an open \`verify-rust-std\` Challenge issue (good first targets: #277 \`core::str::pattern\` char helpers, #61 \`alloc::string::String\`, #279 \`core::str\` iter, #281 \`core::slice\`).
2. Add a genuine, non-vacuous \`#[cfg(kani)]\` \`#[kani::proof]\` harness in the corresponding \`library/\` source file.
   - Zero edits or deletions to production code.
   - Zero banned anti-cheat patterns (\`kani::assume(false)\`, \`assume!(false)\`, \`#[kani::stub\`, \`todo!\`, \`unimplemented!\`, \`std::process::exit\`).
   - Use real assertions over reachable documented inputs.
3. Validate and bundle every candidate using:
   \`python3 ~/fv-work/verify_gate.py verify-harness --repo ~/verify-rust-std --file <library/...rs> --harness <name> --challenge <issue_num> --crate <core|alloc> --target-fn <fn_path> --unsafe <true|false> --timeout-sec ${HARNESS_TIMEOUT_SEC} --out-dir ~/fv-work/out\`
   (This enforces patch integrity, auto-resolves nested \`mod\` FQNs for Kani \`--exact\`, supports optional \`--kani-harness <fqn>\`, runs real Kani with KANI_JOBS=1, and runs the negative-control check.)
4. Do NOT open any upstream PRs on model-checking/verify-rust-std. Do NOT modify systemd units or anything on zaz-astra. Do NOT run \`git clean -fdx\` on ~/verify-rust-std (it would wipe the Kani build cache).
5. Before exiting, print this exact final summary line:
   \`FV_SUMMARY: proofs=<N> unsafe_fns=<M> peak_rss_mb=<R> note=<short summary>\`
EOF

RUNNER="${RUNNER_ARG:-${FV_RUNNER:-}}"
if [[ -z "$RUNNER" && -f "$LOG_DIR/config.json" ]]; then
    RUNNER="$(/usr/bin/python3 -c '
import json, sys
try:
    print(json.load(open(sys.argv[1])).get("runner", ""))
except Exception:
    pass
' "$LOG_DIR/config.json")"
fi
RUNNER="${RUNNER:-agy}"

if [[ "$RUNNER" != "codex" && "$RUNNER" != "agy" ]]; then
    RUN_SUMMARY="invalid runner '$RUNNER' (expected codex or agy)"
    echo "[$(date -Is)] ERROR: $RUN_SUMMARY"
    exit 2
fi

if [[ "$RUNNER" == "codex" ]]; then
    echo "[$(date -Is)] Launching codex (gpt-6.2-sol medium, mode=$MODE, outer=$OUTER_TIMEOUT)..."
    set +e
    OUT="$(timeout "$OUTER_TIMEOUT" /root/astra-config/scripts/codex-wrapper.sh exec \
        --skip-git-repo-check \
        --dangerously-bypass-approvals-and-sandbox \
        -m gpt-6.2-sol \
        -c 'model_reasoning_effort="medium"' \
        "$PROMPT" 2>&1)"
    AGENT_RC=$?
    set -e
else
    CFG_AGY_MODEL=""
    if [[ -f "$LOG_DIR/config.json" ]]; then
        CFG_AGY_MODEL="$(/usr/bin/python3 -c '
import json, sys
try:
    print(json.load(open(sys.argv[1])).get("agy_model", ""))
except Exception:
    pass
' "$LOG_DIR/config.json")"
    fi
    AGY_MODEL="${FV_AGY_MODEL:-${CFG_AGY_MODEL:-gemini-4-neon-medium}}"
    echo "[$(date -Is)] Launching agy (${AGY_MODEL}, mode=$MODE, active=${ACTIVE_MINS}m, outer=$OUTER_TIMEOUT, print=$PRINT_TIMEOUT)..."
    set +e
    OUT="$(timeout "$OUTER_TIMEOUT" /root/astra-config/scripts/agy-wrapper.sh \
        -p "$PROMPT" \
        --model "$AGY_MODEL" \
        --print-timeout "$PRINT_TIMEOUT" \
        --output-format text 2>&1)"
    AGENT_RC=$?
    set -e
fi

echo "$OUT"
echo "[$(date -Is)] ${RUNNER} exited with code $AGENT_RC."

SUM_LINE="$(printf '%s\n' "$OUT" | grep -E '^FV_SUMMARY:' | tail -n 1 || true)"
if [[ -n "$SUM_LINE" ]]; then
    NOTE="$(printf '%s' "$SUM_LINE" | sed -n 's/.*note=\(.*\)$/\1/p')"
    [[ -n "$NOTE" ]] && RUN_SUMMARY="$NOTE"
fi

if [[ "$AGENT_RC" -eq 124 ]]; then
    RUN_STATUS="timeout"
    [[ "$RUN_SUMMARY" == "aborted before completion" ]] && RUN_SUMMARY="outer timeout ${OUTER_TIMEOUT} reached"
    exit 124
elif [[ "$AGENT_RC" -ne 0 ]]; then
    RUN_STATUS="failed"
    [[ "$RUN_SUMMARY" == "aborted before completion" ]] && RUN_SUMMARY="${RUNNER} exited ${AGENT_RC}"
    exit "$AGENT_RC"
else
    RUN_STATUS="ok"
    [[ "$RUN_SUMMARY" == "aborted before completion" ]] && RUN_SUMMARY="completed cleanly (${RUNNER})"
fi
exit 0
