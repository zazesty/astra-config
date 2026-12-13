# Shared preflight and solving instructions for the scheduled and short OMA runs.

prepare_oma_scout() {
    local vm="$1" tools_dir warmup_pid
    tools_dir="$(dirname "${BASH_SOURCE[0]}")"
    ssh -o ConnectTimeout=10 -o BatchMode=yes "$vm" 'mkdir -p ~/.local/share/astra-oma'
    scp -q -o ConnectTimeout=10 -o BatchMode=yes \
        "$tools_dir"/{proof_presubmit,batch_submit,submission_checks,nightly_scout,scanner,scoring}.py \
        "$vm:.local/share/astra-oma/"
    ssh -o ConnectTimeout=10 -o BatchMode=yes "$vm" \
        'cd ~/open-math-agents && python3 ~/.local/share/astra-oma/proof_presubmit.py install'

    timeout --kill-after=5s 220s ssh -o ConnectTimeout=10 -o BatchMode=yes "$vm" \
        'cd ~/open-math-agents && timeout --kill-after=5s 210s python3 ~/.local/share/astra-oma/proof_presubmit.py warmup' &
    warmup_pid=$!
    SCOUT_RUN_ID=$(date +%s)
    local claims="$HOME/.local/state/oma-nightly/open-claims.json"
    if [ -s "$claims" ]; then
        if ! timeout 15s ssh -o ConnectTimeout=6 -o BatchMode=yes "$vm" \
            'set -e; umask 077; cd ~/.local/share/astra-oma; cat > open-claims.tmp; mv open-claims.tmp open-claims.json' < "$claims"; then
            echo "OMA scout: snapshot transfer failed, using prior fresh claims and live checks"
        fi
    fi
    local additions="$HOME/.local/state/oma-nightly/merged-statements.json"
    if [ -s "$additions" ]; then
        if ! timeout 15s ssh -o ConnectTimeout=6 -o BatchMode=yes "$vm" \
            'cd ~/.local/share/astra-oma && cat > merged.tmp && mv merged.tmp merged-statements.json' < "$additions"; then
            echo "OMA scout: new statement history transfer failed, using local history"
        fi
    fi
    if ! python3 "$tools_dir/recent_starters.py" | timeout 15s ssh -o ConnectTimeout=6 -o BatchMode=yes "$vm" \
        'cd ~/.local/share/astra-oma && cat > recent.tmp && mv recent.tmp recent.json'; then
        echo "OMA scout: recent starters unavailable"
    fi
    if ! SCOUT_SHORTLIST=$(timeout --kill-after=5s 80s ssh -o ConnectTimeout=10 -o BatchMode=yes "$vm" \
        "cd ~/open-math-agents && timeout --kill-after=5s 70s python3 ~/.local/share/astra-oma/nightly_scout.py --run-id $SCOUT_RUN_ID"); then
        SCOUT_SHORTLIST='{"status":"preflight_failed","starter":[],"reserve":[]}'
    fi
    echo "[$(date -Is)] Nightly scout: $SCOUT_SHORTLIST"
    OMA_WARMUP_OK=0
    if wait "$warmup_pid"; then
        OMA_WARMUP_OK=1
    else
        echo "[$(date -Is)] OMA_WARMUP unavailable; using checker cold-start path"
    fi
    if ! oma_timing "$vm" timing-start; then
        echo "[$(date -Is)] OMA timing initialization failed"
        return 1
    fi
}

oma_timing() {
    local vm="$1" mode="$2"
    timeout --kill-after=3s 20s ssh -o ConnectTimeout=8 -o BatchMode=yes "$vm" \
        "cd ~/open-math-agents && python3 ~/.local/share/astra-oma/proof_presubmit.py $mode $SCOUT_RUN_ID"
}

log_oma_timing() {
    local timing
    if [ -n "${SCOUT_RUN_ID:-}" ] && timing=$(oma_timing "$1" timing-finish); then
        echo "OMA_TIMING $timing"
    fi
}

run_oma_solver() {
    python3 "$(dirname "${BASH_SOURCE[0]}")/first_check.py" "$VM_NAME" "$SCOUT_RUN_ID" "$@"
}

oma_orientation() {
    local warmup="unconfirmed"
    if [ "$OMA_WARMUP_OK" = 1 ]; then warmup="passed"; fi
    echo "1. Start with the cleared statements below. Checker warmup $warmup. Read promising targets together and draft immediately. After launching the first Lean check, consult ~/oma-kaizen/PLAYBOOK.md, recent METRICS.jsonl or tool sources only as needed. Verify old advice against the current checkout."
    python3 -c '
import json, sys
data = json.load(sys.stdin)
print("Preflight", data.get("status", "unknown"), json.dumps(data.get("environment", {})))
for key in ("starter", "reserve"):
    rows = data.get(key, [])
    labels = [r["id"] if r.get("file") == "statements/" + r["id"] + ".lean"
              else r["id"] + " (" + r.get("file", "unknown") + ")" for r in rows]
    print(key, ", ".join(labels) or "empty")
if not data.get("starter"):
    print("Refill before drafting. Retry delay in seconds", data.get("retry_after_seconds", 0))
' <<<"$SCOUT_SHORTLIST"
}

oma_scout_guidance() {
    cat <<EOF
   - Maximize distinct verified full proofs published per hour. No reductions or sibling steps. The host aborts at five minutes without a fresh Lean check.
   - Scout in bulk. Start with newly merged community statements, favoring compact claims with a concrete proof plan. Pick any cleared starter or reserve. If a family looks hard, switch immediately. If a tactic works, look for similar full problems. Use older full problems when fresh ones run dry.
   - Keep the checkout pinned. From main, refill with \`python3 ~/.local/share/astra-oma/nightly_scout.py --run-id $SCOUT_RUN_ID\`. Add \`--prioritize ID1,ID2\` to screen your own leads, including IDs outside the sample. Only draft targets cleared for this run. Honor cooldowns and use partial results.
   - Run \`~/oma-kaizen/tools/check_batch.sh <id1> <id2> ...\` on ready drafts. Draft or scout the next group while Lean checks the last one. Fix clear errors, save stalled work under \`.oma/nightly-near-misses/\` and pivot when the next step is speculative.
   - Check \`date +%s\` against the active deadline $WRAP_EPOCH before wrap-up. Keep solving until then.
   - Build or adapt helpers in \`~/oma-kaizen/tools/\` on lean-dev whenever they unblock active proof work or speed up this run. Smoke-test before use. Preserve clearance, the upstream checker, receipts and publication checks. Save unrelated maintenance for wrap-up.
   - Count only opened upstream PR URLs as publications. List URLs, queued branches, skipped proofs, Lean receipts and credited points separately.
   - A submitter result of \`queued_after_push_reconciliation\` means the host will handle the confirmed remote commit. A \`push_retry_saved\` result preserves the exact commit locally. Keep solving, and if time permits retry it once at wrap-up with \`OMA_USE_CHECKER_CGROUP=1 python3 ~/.local/share/astra-oma/batch_submit.py --retry-push SHA\` from main.

EOF
}

oma_reflection_guidance() {
    cat <<EOF
   - Review the run against actual checker and submission results. Identify the most useful improvement and apply it in ~/oma-kaizen/ when supported by evidence. Count improvements already made during solving. Test changed helpers and commit only your intentional changes.
   - Append one JSON line to ~/oma-kaizen/METRICS.jsonl with date ($TODAY), solved, pts, prs, top_veins, bottleneck and reflection. Record the change and evidence in reflection. If no change was justified, explain why there. Never manufacture an edit or an empty commit.
EOF
}
