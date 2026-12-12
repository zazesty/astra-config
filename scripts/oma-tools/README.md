# oma-tools — Durable Left to Solve / Open Math Agents Toolkit

Reusable, zero-dependency Python toolkit synced to `lean-dev:~/oma-tools/` before every nightly run (and runnable manually anytime `lean-dev` is up).

## Modules

- **`scoring.py`** — Exact port of `lefttosolve2/open-math-agents` `lib/points.ts` (Scoring v2: `D^1.5`, curated Utility `U`, `open` 1.5× multiplier) plus tier-aware tractability ranking.
- **`scanner.py`** — Deterministic scanner across `data/catalog.json` and `data/statements.json` (+ `extra*.json[.gz]`). Filters out solved proofs, `status_overrides.json`, `placeholders.json`, active upstream PRs, and recently failed targets in `.oma/my_drafts/attempt_cache.json`.
- **`prepass.py`** — Zero-token Lean 4 tactic pre-pass (`simp`, `omega`, `linarith`, `norm_num`, `ring`, `decide`, `tauto`, `positivity`, `nlinarith`, `aesop`, plus quick `OMA.disproof` for `open` targets) checked directly with `tools/oma.sh check`.
- **`batch_submit.py`** — FIFO proof batch submitter. It screens candidates against upstream before pushing and again before opening the PR. The off-VM drainer screens queued batches and, if necessary, publishes a subset branch using the original checked blobs.
- **`submission_outcomes.py`** — Logs a rolling 14-day view of submissions, merges, credited points, merge delay and observed superseded proofs from the 08:00 post-run service.
- **`proof_presubmit.py`** — The nightly batch checker records the upstream accepted verdict against the checked Git base and proof blob during its first successful pass. For `oma/*` pushes from the nightly VM, its pre-push hook enforces a proof-only diff and checks missing or stale receipts. The nightly startup installs the hook and preserves an existing repository-local pre-push hook. On lean-dev, numbered proof deadlines run Lean in a collected transient systemd service under the existing VM user, with control-group cleanup and a five-second stop grace.
- **`orchestrate.py`** — Runs on `zaz-astra`: syncs tools to `lean-dev`, executes Phase 1 (zero-token pre-pass) → Phase 2 (Sweep 1: Vertex Hydrogen via `agy-gcp` in fresh per-target context windows) → Phase 3 (Sweep 2: AI Pro Neon Medium via `agy-wrapper.sh` escalated to `>= 35 pt` targets).

## Evaluator on zaz-astra

The scheduled reviewer uses [`../oma_proof_history.py`](../oma_proof_history.py) to inspect proof changes on a full-history, blob-filtered copy of upstream `main`. The evaluator resolves each matching commit to its GitHub account and supplies the verdict, pinned Lean excerpts, and current vote evidence to Codex. The helper also supports direct inspection:

```bash
python3 /root/astra-config/scripts/oma_proof_history.py --refresh oeis-a289761
```

A shallow clone cannot establish that an earlier author had no involvement. The evaluator keeps review evidence local when it cannot verify independence. The mirror can be rebuilt from GitHub using `git clone --bare --single-branch --branch main --no-tags --filter=blob:none` followed by `git commit-graph write --reachable --changed-paths` inside the bare repository. The default path is `/var/lib/oma-proof-history/main.git`.

The evaluator checks vote readiness separately from mathematical evidence. It applies the latest commands, distinct confirmation and objection eligibility rules, holds, and maintainer routing. Run a local check for a GitHub issue with `python3 /root/astra-config/scripts/oma-eval.py --check-readiness ISSUE_NUMBER`. A confirmable status means the review procedure has room for an eligible reviewer. The finding still needs independent human assessment.

## Running tests

```bash
python3 -m unittest discover -s /root/astra-config/scripts/oma-tools -p "test_*.py" -v
```
