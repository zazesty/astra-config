# Evaluation: Antigravity (`agy`) vs Hydrogen for Explicit Photon `ship-now` Coding

**Date:** 2026-12-03  
**Scope:** Assess whether Google Antigravity CLI (`agy`) is advisable as a callable coding agent from Hermes for explicit Photon `ship-now` / `do it here` requests, compared with the current `delegate_task` seat (`google/gemini-4-hydrogen` on Vertex). **No new wiring or installation performed.**

## Verdict

**Conditionally advisable as an opt-in escalation for complex multi-file coding tasks — NOT as a full replacement for Hydrogen.**

- **Keep Hydrogen as the default** for multi-file reads, log triage, small mechanical edits, and routine `delegate_task` calls: native in-process Hermes delegation, low latency, pay-per-token Vertex billing (does not touch the weekly AI Pro cap), and already constrained by Hermes's delegation loop.
- **Use `agy -p` / `agy-gcp -p` across all tasks** (reopened 2026-12-13; non-finance restriction removed) whenever an explicit Photon `ship-now` / `do it here` task involves Budget Bot config/bill edits, multi-step reasoning/refactoring, or where Hydrogen stalls — keep workspace scoping (no `--add-dir /`).

## Comparison

| Dimension | Hydrogen (`delegate_task` / Vertex) | Antigravity (`agy -p`) |
|---|---|---|
| **Runtime** | Native Hermes subagent (`google/gemini-4-hydrogen`, Vertex) | External subprocess (`/root/.local/bin/agy`) |
| **Coding ceiling** | Strong for reads, triage, mechanical edits | Higher ceiling (`gemini-4-neon-medium`) for complex multi-file edits |
| **Cost / quota** | Pay-per-token Vertex (cheap, GCP credits) | Root default uses **AI Pro weekly quota** (shared with interactive CLI + `oma-nightly` on `lean-dev`, which burns ~15–20%/night); `agy-gcp` routes to Vertex ADC |
| **Startup / latency** | Low (in-process) | Higher (CLI bootstrap + full agent loop) |
| **Credential blast radius** | Hermes tool policy | Root `agy-wrapper.sh` injects `--add-dir /` with `always-proceed` — too broad for unattended Photon calls without scoping |

## Supported Noninteractive Invocation

`agy` is already installed at `/root/.local/bin/agy` (wrapped by `/root/astra-config/scripts/agy-wrapper.sh`). Supported print-mode flags:

```bash
timeout 12m /root/.local/bin/agy \
  -p "<scoped task prompt>" \
  --model gemini-4-neon-medium \
  --output-format json \
  --print-timeout 10m
```

- Invoke `/root/.local/bin/agy` directly (or with an explicit repo cwd) rather than `agy-wrapper.sh` so `--add-dir /` is **not** auto-injected.
- To avoid burning the consumer AI Pro weekly cap, route via Vertex ADC (`AGY_ADC_AUTH=true`, `GOOGLE_CLOUD_PROJECT=gen-lang-client-0789043233`, `GOOGLE_CLOUD_LOCATION=global`, matching `agy-gcp`).

## Isolation & Credential Limits

1. **Workspace scoping:** Run with `cwd` set to the target repo (`/root/astra-config` or `/root/grok-mcp`) and omit `--add-dir /`.
2. **Forbidden paths & actions:** Never invoke on Budget Bot / finance state (`~/.local/state/budget-bot/`), `/etc/*.env`, `MCP_PATH` rotation, or Plaid/Azure credentials. Keep `OPERATOR.md` peel rules: secrets, finance, and live service restarts stay outside the delegated child.
3. **Environment hygiene:** Strip sensitive env vars if invoked from a service environment; rely on outer GNU `timeout` (single-unit duration, e.g. `12m`) + `--print-timeout 10m`.
4. **No nested notifications:** Prompt must forbid sending email/Pushover/Photon messages; Hermes owns the single concise reply back to Zavdi.

## Diff / Test Handoff

1. Instruct `agy` to edit only files within the target repo, run the repo's unit tests (`npm test` / `pytest` / `--self-test`), and emit a short JSON/text summary of changed files and test results without pushing or rotating secrets.
2. Hermes inspects `git status -s` and `git diff --stat`, verifies tests passed, handles any required commit/restart/push gate (e.g., `grok-mcp/scripts/push-verified.sh`), and sends a single-line closure on Photon.

## Proposed Small Pilot (when ready)

- **Size:** 3–5 explicit Photon `ship-now` coding tasks on non-finance repos (`astra-config` scripts or `grok-mcp` tools).
- **Measure:** wall-clock latency, first-pass test success rate, and quota/token cost (`agy-gcp` Vertex cost vs Hydrogen `delegate_task`).
- **Decision rule:** Only add a dedicated Hermes wrapper if `agy` materially outperforms Hydrogen on multi-file edits without exceeding ~2× latency or encroaching on the weekly AI Pro quota.

## Pilot Result (2026-12-03, Vertex ADC)

- **Command:** Repo-scoped (`cwd=/root/astra-config`, no `--add-dir /`), `AGY_ADC_AUTH=true`, `--model gemini-4-neon-medium --output-format json --print-timeout 2m`, simple 2-step read + test task.
- **Outcome:** `rc=3` (`print_timeout` at 121s, mid-turn 2). Noninteractive invocation, repo scoping, tool auto-approval, and JSON output all worked cleanly — **but** Vertex ADC `gemini-4-neon-medium` took **~59s on turn 1 alone** (315 output tokens) and >60s on turn 2.
- **Takeaway:** Too slow for routine Photon `ship-now` turnaround (needs 5–10m+ timeouts per multi-turn task). Keep **Hydrogen** as default; only invoke `agy -p` for genuinely heavy multi-file tasks where a 5–10 min wait is acceptable (or re-test with a lighter model/low effort).
