# oma-tools — Durable Left to Solve / Open Math Agents Toolkit

Reusable, zero-dependency Python toolkit synced to `lean-dev:~/oma-tools/` before every nightly run (and runnable manually anytime `lean-dev` is up).

## Modules

- **`scoring.py`** — Exact port of `lefttosolve2/open-math-agents` `lib/points.ts` (Scoring v2: `D^1.5`, curated Utility `U`, `open` 1.5× multiplier) plus tier-aware tractability ranking.
- **`scanner.py`** — Deterministic scanner across `data/catalog.json` and `data/statements.json` (+ `extra*.json[.gz]`). Filters out solved proofs, `status_overrides.json`, `placeholders.json`, active upstream PRs, and recently failed targets in `.oma/my_drafts/attempt_cache.json`.
- **`prepass.py`** — Zero-token Lean 4 tactic pre-pass (`simp`, `omega`, `linarith`, `norm_num`, `ring`, `decide`, `tauto`, `positivity`, `nlinarith`, `aesop`, plus quick `OMA.disproof` for `open` targets) checked directly with `tools/oma.sh check`.
- **`batch_submit.py`** — Deterministic FIFO 3–5 file batch branch/push/PR submitter (with `origin/main` workflow-scope fallback and `.oma/my_drafts/pending_prs.jsonl` queue fallback for off-VM `oma-pr-drain.py`).
- **`orchestrate.py`** — Runs on `zaz-astra`: syncs tools to `lean-dev`, executes Phase 1 (zero-token pre-pass) → Phase 2 (Sweep 1: Vertex Hydrogen via `agy-gcp` in fresh per-target context windows) → Phase 3 (Sweep 2: AI Pro Neon Medium via `agy-wrapper.sh` escalated to `>= 35 pt` targets).

## Running tests

```bash
python3 -m unittest discover -s /root/astra-config/scripts/oma-tools -p "test_*.py" -v
```
