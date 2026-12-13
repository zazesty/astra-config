# oma-tools — Durable Left to Solve / Open Math Agents Toolkit

The scheduled and short runs copy the checker, scout and submission helpers to `lean-dev:~/.local/share/astra-oma/` before solving.

## Nightly recovery checks

The solver starts with a compact briefing. The existing scout reads the pinned checkout, Lean toolchain, Mathlib revision and available helpers. The launcher adds actual warmup status and cleared starter and reserve IDs. After launching a real check, consult the playbook, metrics or helper sources as needed. Historical advice is provisional when the environment changes.

Scheduled and short interactive solver prompts allow tested helper changes on lean-dev during solving when they help the active run. Preserve the checker, clearance and publication safeguards. At wrap-up the solver must review the evidence and record its reflection in METRICS.jsonl. An improvement made during solving counts. A reasoned decision that no change is warranted requires no code or playbook commit.

Short validation runs write their completion recap only to the local run log. The scheduled morning report remains enabled.

- Only full problems qualify. Recent additions go first by hour. Within each hour prefer formalizers with a good solve history (or source history when unknown), then compact statements. The solver can change families, work on any cleared target or nominate a batch outside the sample for screening. The reserve explores other sources. Previously unproductive starters move back for seven days. Older full problems remain available. Live competition clearance applies throughout.
- `first_check.py` supervises the solver process group from launch, after VM sync and checker warmup. A fresh batch check for this run must start within 300 seconds. A cached receipt, preflight warmup or draft alone cannot satisfy the deadline. Missing confirmation stops the solver with exit 124 and leaves the outer cleanup trap responsible for deallocation and queue reconciliation.
- Measure distinct published proof files over solver wall time including wrap-up. Count opened PRs and confirmed drain results after screening. A pending branch contributes nothing until opened. The recovery target is 63 files per hour. Credited leaderboard points are tracked separately.

## Modules

- **`scoring.py`** — Exact port of `lefttosolve2/open-math-agents` `lib/points.ts` (Scoring v2: `D^1.5`, curated Utility `U`, `open` 1.5× multiplier) plus tier-aware tractability ranking.
- **`scanner.py`** — Deterministic scanner across `data/catalog.json` and `data/statements.json` (+ `extra*.json[.gz]`). Filters out solved proofs, `status_overrides.json`, `placeholders.json`, active upstream PRs, and recently failed targets in `.oma/my_drafts/attempt_cache.json`.
- **`nightly_scout.py`** — Prepares the scheduled and short runs' starter and reserve targets. It bounds the disk scan and shares the submitter's title and proof-path competition checks.
- **`merged_statements.py`** runs in `oma-proof-history.service` alongside each ten-minute claims refresh. It indexes the last 24 hours of first-parent additions locally and atomically publishes the checked revision and timestamp. A refresh failure preserves the previous snapshot. Maintenance stops below 5 GiB free. The optional `--rest-backfill` is for manual recovery. The VM ignores snapshots over two hours old and checks live competition before submission. Use the prepared checkout during solving.
- **`claim_index.py`** — On zaz-astra, `oma-claims.timer` refreshes GitHub PR changes every ten minutes and reconciles all open PRs weekly. SQLite checkpoints and the atomic snapshot live under `~/.local/state/oma-nightly/`. At preflight, the VM receives the snapshot of title IDs and explicit proof paths. Matches exclude candidates. Missing, malformed or two-hour-old snapshots fall back to live checks. Every remaining candidate still requires live clearance.
- **`prepass.py`** — Zero-token Lean 4 tactic pre-pass (`simp`, `omega`, `linarith`, `norm_num`, `ring`, `decide`, `tauto`, `positivity`, `nlinarith`, `aesop`, plus quick `OMA.disproof` for `open` targets) checked directly with `tools/oma.sh check`.
- **`batch_submit.py`** — FIFO proof batch submitter (cap 50). Standing adaptive batch-size rule: `--batch-size 1` immediately for single/manual or contested proofs; `--batch-size 4` (range 3–5, cap 5, flush <=2 min) for fast generator/template bursts to stay below GitHub's ~25–30 PR/hr burst cliff. It screens candidates against upstream before pushing and again before opening the PR. The off-VM drainer screens queued batches and, if necessary, publishes a subset branch using the original checked blobs.
  After a push error, the submitter compares the fork ref with the intended commit. Matching heads go to the drainer. The VM keeps other commits in `.oma/my_drafts/pending_pushes/`; use `batch_submit.py --retry-push <sha>` from main to retry the exact commit.
- **`tidy_superseded_prs.py`** — Daily PR/branch cleaner wired into `post_run_report.py` (`oma-post-run.timer`). Closes open proof-only PRs (≥6h old, non-replacement) whose files are all verified on live `upstream/main` and deletes their fork branches.
- **`submission_outcomes.py`** — Logs a rolling 14-day view of submissions, merges, credited points, merge delay and observed superseded proofs from the 08:00 post-run service.
- **`proof_presubmit.py`** — The nightly batch checker records the upstream accepted verdict against the checked Git base and proof blob during its first successful pass. For `oma/*` pushes from the nightly VM, its pre-push hook enforces a proof-only diff and checks missing or stale receipts. The nightly startup installs the hook and preserves an existing repository-local pre-push hook. On lean-dev, numbered proof deadlines run Lean in a collected transient systemd service under the existing VM user, with control-group cleanup and a five-second stop grace.
  Preflight warms the checker with a bounded check of a merged proof. The run log records `OMA_TIMING` with the first actual Lean check and acceptance, counts of distinct targets, and repeat checks.
- **`orchestrate.py`** — Runs on `zaz-astra`: syncs tools to `lean-dev`, executes Phase 1 (zero-token pre-pass) → Phase 2 (Sweep 1: Vertex Hydrogen via `agy-gcp` in fresh per-target context windows) → Phase 3 (Sweep 2: AI Pro Neon Medium via `agy-wrapper.sh` escalated to `>= 35 pt` targets).

## Evaluator on zaz-astra

The scheduled reviewer uses [`../oma_proof_history.py`](../oma_proof_history.py) to inspect proof changes on a full-history, blob-filtered copy of upstream `main`. The evaluator batches GitHub account lookups for exact commit IDs and supplies the verdict, pinned Lean excerpts, and current vote evidence to Codex. An unmapped commit author keeps the review's independence unresolved. The helper also supports direct inspection:

```bash
python3 /root/astra-config/scripts/oma_proof_history.py --refresh oeis-a289761
```

The evaluator keeps review evidence local when it cannot verify independence. `oma-proof-history.service` prepares `/var/lib/oma-proof-history/main.git` in the background. Intake can reuse a matching snapshot up to 20 minutes old. Publication still verifies upstream independently. It bootstraps a full-history, blob-filtered clone when missing. Refreshes index the fetched revision before advancing the mirror's main ref. Complete cached histories can be reused across fast-forwards after a full-history check for changes to the exact path. To fill a cold path cache during maintenance, use `oma_proof_history.py --cache-directory /var/lib/oma-eval/http-cache --history-timeout 240 PROBLEM_ID`.

The claims service runs `oma-eval.py --warm-queue` after indexing PRs. It fetches the review shortlist only when the next evaluator timer event is within 15 minutes. The evaluator accepts a shortlist for 20 minutes and refreshes older data on demand. The shortlist does not authorize votes or publication. GraphQL readers share a cooldown under the nightly state directory. A throttled raw file request can use a commit-pinned contents read with a blob hash check.

The evaluator checks vote readiness separately from mathematical evidence. It applies the latest commands, distinct confirmation and objection eligibility rules, holds, and maintainer routing. Run a local check for a GitHub issue with `python3 /root/astra-config/scripts/oma-eval.py --check-readiness ISSUE_NUMBER`. A confirmable status means the review procedure has room for an eligible reviewer. The finding still needs independent human assessment.

## Running tests

```bash
python3 -m unittest discover -s /root/astra-config/scripts/oma-tools -p "test_*.py" -v
```
