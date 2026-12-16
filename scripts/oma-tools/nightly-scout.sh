# Shared preflight and solving instructions for the scheduled and short OMA runs.

prepare_oma_scout() {
    local vm="$1" tools_dir warmup_pid
    tools_dir="$(dirname "${BASH_SOURCE[0]}")"
    ssh -o ConnectTimeout=10 -o BatchMode=yes "$vm" 'mkdir -p ~/.local/share/astra-oma'
    scp -q -o ConnectTimeout=10 -o BatchMode=yes \
        "$tools_dir"/{proof_presubmit,batch_submit,submission_checks,nightly_scout,scanner,scoring,prepass}.py \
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
        run_oma_prepass "$vm" || echo "[$(date -Is)] OMA prepass failed (non-fatal)"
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

run_oma_prepass() {
    local vm="$1"
    timeout --kill-after=5s 95s ssh -o ConnectTimeout=8 -o BatchMode=yes "$vm" '
        set -euo pipefail
        cd ~/open-math-agents
        python3 ~/.local/share/astra-oma/scanner.py --repo . --tier prepass --limit 12 --max-lean-bytes 1800 > /tmp/oma_prepass_cands.json
        python3 ~/.local/share/astra-oma/prepass.py --repo . --candidates /tmp/oma_prepass_cands.json --disproof --max-seconds 60 --out /tmp/oma_prepass_solved.json
        ids=$(python3 -c "import json; d=json.load(open(\"/tmp/oma_prepass_solved.json\")); print(\",\".join(x[\"id\"] for x in d.get(\"solved\", [])))")
        if [ -n "$ids" ]; then
            echo "[prepass] solved: $ids"
            OMA_USE_CHECKER_CGROUP=1 python3 ~/.local/share/astra-oma/batch_submit.py --ids "$ids" --batch-size 1 --agent antigravity --model prepass || true
        fi
    '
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
    echo "1. Start with the cleared targets below (Tier 1 primary: proved-root reduction steps first, plus fresh/compact non-MO statements and closure-filtered known theorems; Tier 2 MO and Tier 3 open-root steps are strict fallbacks after Tier 1 empties or stalls). Checker warmup $warmup. Pick the cleanest compact target and launch your first Lean check within 3-4 minutes. After launching the first Lean check, consult ~/oma-kaizen/PLAYBOOK.md, recent METRICS.jsonl or tool sources only as needed. Verify old advice against the current checkout."
    python3 -c '
import json, sys
data = json.load(sys.stdin)
print("Preflight", data.get("status", "unknown"), json.dumps(data.get("environment", {})))
def label(r):
    f = r.get("file")
    base = r["id"] if not f or f == "statements/" + r["id"] + ".lean" else "%s (%s)" % (r["id"], f)
    tags = []
    if r.get("kind") == "step":
        prefix = "known-step" if r.get("root_kind") == "known" else "step"
        if r.get("remaining_hyps") is not None:
            tags.append("%s:%sleft" % (prefix, r["remaining_hyps"]))
        else:
            tags.append(prefix)
    elif r.get("kind") == "known":
        tags.append("known")
    if r.get("difficulty") is not None and r.get("kind") != "open":
        tags.append("D%s" % r["difficulty"])
    return "%s [%s]" % (base, ", ".join(tags)) if tags else base
for key in ("starter", "reserve"):
    rows = data.get(key, [])
    print(key, ", ".join(label(r) for r in rows) or "empty")
if not data.get("starter"):
    print("Refill before drafting. Retry delay in seconds", data.get("retry_after_seconds", 0))
' <<<"$SCOUT_SHORTLIST"
}

oma_scout_guidance() {
    cat <<EOF
   - Maximize **verified mathematical progress per hour** (distinct Lean-verified proofs and disproofs published to upstream PRs; optimize for tractable closures, not point trophies). Work strictly in tiered priority order — **never start in Tier 2 or Tier 3**:
     - **Tier 1 (Primary — always start and stay here while productive):**
       (1) proved-root reduction steps (\`kind: step\`, \`root_kind: known\`), lowest difficulty and closest to closing first — leverage small sibling proof templates via \`~/oma-kaizen/tools/rank_local_veins.py --mode sibling-steps\` (\`proof_presubmit.py\` allows all scout-cleared steps; note \`OMA.disproof\` on reduction steps is rejected by upstream \`tools/lint.py\` unless \`step_disproofs_enabled\` is true);
       (2) fresh/compact non-MO full statements (\`arxiv-*\`, \`oeis-*\`, \`mse-*\`), ranked by empirical solve rate and compactness (**always test small cases first for \`OMA.disproof\`**: \`theorem OMA.disproof : ¬ (type_of% @OMA.S_<id>.main) := ...\`);
       (3) closure-filtered \`kind: known\` theorems (\`FormalConjectures\`, lowest difficulty and most compact first).
     - **Tier 2 (Fallback — strictly AFTER Tier 1 empties or yields 0 Lean passes across 2 consecutive batches):** escalate via \`python3 ~/.local/share/astra-oma/nightly_scout.py --run-id $SCOUT_RUN_ID --tier 2\` to unlock unclaimed \`mo-*\` full statements.
     - **Tier 3 (Deep fallback — strictly AFTER Tiers 1 & 2 empty or stall):** escalate via \`--tier 3\` to unlock nested open-conjecture reduction steps so the run never stalls out idle.
   - The host aborts at five minutes without a fresh Lean check. Stay active until the wrap-up deadline — refill or escalate tiers rather than wrapping up early.
   - Use the prepared checkout and host snapshots for discovery. Do not fetch or deepen upstream during solving. Keep live clearance and publication checks.
   - Pivot fast (<=5-8 min) if a statement looks like an unproved open research problem with no small counterexample; invest 10-20 min only on concrete multi-lemma proofs or clean counterexamples where Mathlib has the needed definitions.
   - Keep the checkout pinned. From main, refill with \`python3 ~/.local/share/astra-oma/nightly_scout.py --run-id $SCOUT_RUN_ID\`. Add \`--prioritize ID1,ID2\` to screen your own leads eligible for the active tier (non-MO statements, \`known\`, or proved-root steps in Tier 1; plus \`mo-*\` in Tier 2; plus open-root steps in Tier 3). Only draft targets cleared for this run. Honor cooldowns and use partial results.
   - Run \`~/oma-kaizen/tools/check_batch.sh <id1> <id2> ...\` on ready drafts. Draft or scout the next target while Lean checks the last one. Fix clear errors, save stalled work under \`.oma/nightly-near-misses/\` and pivot when the next step is speculative.
   - Check \`date +%s\` against the active deadline $WRAP_EPOCH before wrap-up. Keep solving until then.
   - Standing single-PR drip rule: submit every verified proof as a single-proof PR (\`--ids ID1 --batch-size 1\`, never \`[batch]\`) so it enters the fast single-PR merge lane; overflow queues to \`oma-pr-drain.py\` off-VM (~24 PRs/hr) to stay under GitHub's ~25-30 PR/hr secondary rate limit.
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
