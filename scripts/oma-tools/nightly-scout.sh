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

oma_scout_guidance() {
    cat <<EOF
   - Inspect at most eight cleared targets before starting a draft. Launch a genuine Lean attempt within five minutes. Full problems only. Never scout, draft or submit reductions, including sibling steps, regardless of playbook guidance. The host aborts at five minutes without a fresh checker launch. Start with newly merged, cleared community statements (age_hours at most 24, newest hour first). Prefer a concrete short proof plan. Use older full problems when no tractable new target is available. Skip expensive certificate searches. Spend at most two minutes scouting between attempts and four minutes per target before pivoting. Save unfinished work. If nothing is cleared, refill after cooldown and report the blockage. Never bypass clearance.
   - Check \`date +%s\` against the active deadline $WRAP_EPOCH before wrap-up. Keep solving until then. Defer tooling changes and playbook edits until wrap-up.
   - Count only opened upstream PR URLs as publications. Report queued branches, skipped proofs and Lean receipts separately. Include the actual PR URLs before the final summary.
   - Maximize distinct verified full proofs published per hour. Track credited points separately. The shortlist favors frequently solved statement families, freshness, estimated difficulty and check cost. GitHub screening covers exact IDs in open PR titles and explicit proof paths in their bodies.
   - Read the starter targets and begin the first tractable proof during orientation. Start new drafts from screened starter or reserve targets. The checker requires this run's clearance before launching Lean for a new proof. Keep drafting fresh work while Lean checks earlier drafts. Refill from main via \`cd ~/open-math-agents && python3 ~/.local/share/astra-oma/nightly_scout.py --run-id $SCOUT_RUN_ID\` on lean-dev. For local ranking use \`~/oma-kaizen/tools/rank_local_veins.py --run-id $SCOUT_RUN_ID --include-cleared\`. To nominate an unsampled target use the refill command with \`--prioritize ID1,ID2\` directly, even if scout_priorities.py reports outside_remaining_pool. Check priority_skips and use only cleared IDs. Use partial results and honor the returned cooldown. Keep the synced checkout pinned during solving.
   - Use \`~/oma-kaizen/tools/check_batch.sh <id1> <id2> ...\` for upstream Lean checks and acceptance receipts. Resolve unknown lemma names or type mismatches with a small \`#check\` under the proof's pinned imports before revising the draft. After two failed revisions, move it out of the active batch unless the current diagnostics point to one specific, testable repair, such as a confirmed lemma signature or a single remaining goal with a concrete tactic. Give that repair one focused check while fresh work stays in the queue. If it still fails, save the best draft, first relevant error, and next experiment under \`.oma/nightly-near-misses/\`. Revisit it after the next fresh batch if the evidence still supports the repair.
   - A submitter result of \`queued_after_push_reconciliation\` means the host will handle the confirmed remote commit. A \`push_retry_saved\` result preserves the exact commit locally. Keep solving, and if time permits retry it once at wrap-up with \`OMA_USE_CHECKER_CGROUP=1 python3 ~/.local/share/astra-oma/batch_submit.py --retry-push SHA\` from main.

   Preflight shortlist: $SCOUT_SHORTLIST
EOF
}
