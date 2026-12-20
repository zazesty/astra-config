# astra-config — zaz-astra rebuild runbook

Config backup + reproducible rebuild for host **zaz-astra** (Debian 13).
Runs the **astra MCP server** (`ad-astra` repo): 13 tools (`get_odds`, `ask_panel`,
`get_news_digest`, `get_metrics`, `research_fanout`, `standing_todo_add`, `standing_todo_update`,
`personal_memory_sync`, `get_operator_context`, and four `memory_*` tools), exposed publicly via Tailscale Funnel as a custom
connector for Claude / Grok / GPT / Gemini. (`ask_grok` + `ask_gemini` were merged into
`ask_panel` on 2026-06-14.)

Panel synthesis uses the first second-opinion model for the caller family (Grok, OpenAI, and Google callers → Opus; Claude and unknown callers → Neon). Auto-fill seats Meta Muse Wonder second after the lead voice. Google callers skip automatic Neon grounding; explicitly forced grounding uses a non-Gemini web-grounded seat.


**Target: clone + `setup.sh` + paste 2 keys = working box in ~30 min.**

---

## Rebuild (in order)

```bash
# 1. Clone THIS repo to /root/astra-config
git clone https://github.com/zazesty/astra-config.git /root/astra-config
cd /root/astra-config

# 2. Run setup (idempotent; does everything below up to the key pause)
sudo bash setup.sh
#    - apt: curl, git, python3, poppler-utils, tailscale
#    - nvm + node v22.22.3
#    - clone ad-astra -> /root/grok-mcp, npm ci, build, cp kalshi-series.json
#    - link Budget Bot code: /root/budget-bot -> astra-config/budget-bot
#    - recreate 2G /swapfile + swappiness=10
#    - symlink config (system -> repo), enable units, nightly commit timer
#    - tailscale up      <-- INTERACTIVE: open the printed URL, auth the box
#    - tailscale funnel --bg 3000
#    - PAUSE: it tells you to paste the 2 keys, then starts the service

# 3. When it pauses, in another shell:
sudo nano /etc/grok-mcp.env      # fill OPENROUTER_API_KEY and GEMINI_API_KEY, save
#    back in setup.sh: press Enter -> service starts
```

## The two keys (the only manual inputs)

| Key | Get it from | Notes |
|-----|-------------|-------|
| `OPENROUTER_API_KEY` | https://openrouter.ai/keys | Format `sk-or-...`. **Set a spend cap.** Powers Grok (`x-ai/grok-4.7`), Sol, Opus, Muse Wonder, and the default `GEMINI_TRANSPORT=openrouter` (register `GEMINI_API_KEY` as a BYOK provider key in the OpenRouter dashboard). |
| `GEMINI_API_KEY` | https://aistudio.google.com → "Get API key" | **RESTRICT the key to the Generative Language API** in Google Cloud, or calls are blocked. Set a spend cap. Used by direct transport & OR→direct failover. |

These live in `/etc/grok-mcp.env` (chmod 600, **never** in git).

## Endpoints

- Public: the `https://<host>.<tailnet>.ts.net` base is whatever `tailscale funnel status` reports; the MCP server's mount path comes from `MCP_PATH` in the off-repo env file (`/etc/grok-mcp.env`).
- Local: `127.0.0.1:3000`. Funnel terminates TLS; the node server is plain HTTP on loopback.

## Rotating the URL (MCP_PATH) — update EVERY consumer

The public endpoint is `<funnel base><MCP_PATH>`. The mount path doubles as the
credential, so we rotate it on purpose — to bust a connector's per-URL tool
cache, or after a leak. (Be sure an API spend limit is in place on every provider
key, so a leaked path can't run up unbounded cost.) **The path is referenced in
several places that do NOT auto-update. Miss one and that consumer silently
breaks.**

> ⚠️ **After ANY restart: CHECK connectors; ROTATE only as needed.**
> Restarting `grok-mcp.service` can drop live remote MCP sessions (providers often
> do not auto-reconnect). Engine-only restarts do **not** always break every client
> (2026-07-08: Gemini stayed up without rotation). If a consumer is dead, re-add;
> if still stuck (common on Grok), `rotate-url.sh` rotates the primary URL while keeping
> the pinned path live—then manually rotate Grok and refresh the pinned URL in GPT + Claude
> (Gemini auto-refreshes; Grok Build / Hermes auto-sync on-box).
> **Always rotate** when the tool list/schema changes (Grok caches tools per URL).
> In-session reminder: `/root/.grok-mcp-restart.alert` via `grok-restart-reminder.path`
> (+ boot catch-up `grok-restart-reminder.timer`, no routine email). Do **not** nag about Claude Code or journaling-routine MCP.

**Fastest path:** `sudo bash scripts/rotate-url.sh` automates the box side —
generates a fresh path, backs up + rewrites the env, restarts the service, smoke-tests
through the Funnel, and prints the new URL + the consumer checklist below. It bumps the
`/vN` suffix automatically (pass one to override). Cloud reconnects are still manual.

When you change `MCP_PATH` in `/etc/grok-mcp.env`, walk this list:

1. **Restart the service** so the new mount takes effect:
   `sudo systemctl restart grok-mcp.service`.
2. **claude.ai** project connector — reconnect to the new URL (silent if stale).
3. **Grok** connector — reconnect. Grok caches its tool list *per URL*, so a fresh
   URL is also how you force added/renamed tools to show up.
4. **Grok Build loopback** — `sync-grok-build-astra-mcp.sh` if used; restart session.
5. **Verify**: `sudo bash scripts/smoke-test.sh` (server side). Live consumers above
   are still on you to update.

Never commit the path, or any wording describing the endpoint's auth posture, to git — working tree or history.

## Journaling (historical — not a live consumer)

Claude Code journaling auto-trigger + cloud routine MCP are **retired / self-destruct**
(archive **2026-08-16**, secrets delete **2026-08-30** via `claude-journal-cleanup`).
Do **not** reconnect journaling after MCP rotation. Live consumers = **claude.ai + Grok**
(+ Grok Build loopback). Source under `home/journal-trigger/` remains in git as archive
only until cleanup finishes.

Nightly journaling for *you* is **Grok-Journal** (`grok-journal.timer`), not Claude.

## Drift guard

A daily check (`scripts/drift-check.sh`, user timer `drift-check.timer` at 05:30 PT)
that asserts the box still reproduces from this repo. Operator-facing backup nags live
in `warn-uncommitted.sh` (SSH login) — see [backup model](#backup-model).

Checks (config-completeness only — grok-mcp push state is deliberately *not* here):

1. Tracked symlinks still resolve into the repo (broken / repointed / missing source).
2. Every enabled systemd user timer / custom system unit has a tracked unit file.
3. The live root crontab matches `home/journal-trigger/crontab.txt`.
4. Every live `/etc/grok-mcp.env` key exists in `.env.example` (names only, never values).

Intentional, not-yet-mirrored drift? `bash scripts/drift-check.sh --ack` records the
current finding-set as accepted and silences the banner until the finding-set changes.

## Verify

`setup.sh` runs this automatically as its final step (`scripts/smoke-test.sh`) and
**fails the rebuild** if the funnel doesn't serve the expected tool count. It retries
for ~45s because Funnel can take a few seconds to come live after `tailscale up`.
Run it anytime:

```bash
sudo bash scripts/smoke-test.sh
# discovers the funnel URL from `tailscale funnel status`, calls tools/list,
# asserts EXPECTED_TOOLS (auto from toolSurface, currently 13): get_odds, ask_panel, get_news_digest, get_metrics, research_fanout, standing_todo_add, standing_todo_update, personal_memory_sync, get_operator_context + 4 memory_*
# reads the mount path from MCP_PATH in the off-repo env file (/etc/grok-mcp.env)
# tunables: EXPECTED_TOOLS, MCP_PATH (override), RETRIES, SLEEP_SECS, FUNNEL_URL
```

Or by hand:

```bash
BASE="$(tailscale funnel status | grep -oE 'https://[^ ]+' | head -n1)"
MCP_PATH="$(grep -E '^MCP_PATH=' /etc/grok-mcp.env | cut -d= -f2- | cut -d, -f1)"
curl -s "$BASE$MCP_PATH" -X POST \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'
# expect 13 tools (see grok-mcp/src/toolSurface.ts)
```

## Gotchas that cost hours

These are documented as a runtime-debugging index; several are also auto-handled
on a clean rebuild (tagged below) — the tag means "setup.sh does this for you,"
not "ignore it when debugging a live box or a manual redeploy."

- **nvm node is not on `sudo`'s PATH.** systemd/sudo must use the absolute path
  `/root/.nvm/versions/node/v22.22.3/bin/node`. *(included in setup.sh — the unit
  already hard-codes it.)*
- **`tsc` does not copy `kalshi-series.json`.** After every build, `cp
  src/kalshi-series.json build/` or `get_odds` breaks. *(included in setup.sh on
  rebuild — but NOT on a manual `tsc` redeploy, where you must do it yourself.)*
- **Gemini key must be RESTRICTED to the Generative Language API** or every
  Gemini call (now via `ask_panel`) 403s. *(setup.sh prompts for this; it can't set it for you.)*
- **Gemini/Hydrogen tool calls in `grok` need the thought-signature proxy.** `grok` drops
  Gemini's `thought_signature`, so direct calls 400 on the
  tool round-trip. `grok-argon-proxy.service` listens on `127.0.0.1:8791` and
  `[model.hydrogen]` `base_url` points at it (routing to Vertex AI). *(included in setup.sh. The proxy
  stores nothing on disk and does not log prompts or keys.)*
- **Tailscale cert 500 after toggling HTTPS/DNS in the admin console:** run
  `sudo systemctl restart tailscaled` to force a netmap refresh, then retry.
  *(included in setup.sh on rebuild; recurs at runtime whenever you toggle the
  admin console.)*

The Grok per-URL tool-cache gotcha now lives in **Rotating the URL (MCP_PATH)**
above (step 4), since rotating is the fix.

## Memory auto-update harvester

Reliable backstop for the shared `/root/memory/` KB: a **systemd user timer**
(`memory-harvest.timer`, hourly at :07 PT) runs `scripts/memory-harvest.mjs`, which
scans Claude session transcripts, substance-gates for real work (edits/deploys/decisions),
extracts 0–3 high-confidence facts via OpenRouter (`gemini-3.1-flash-lite`), and upserts
through the local `memory_upsert` MCP tool (which auto-regenerates `MEMORY.md` +
`index.md`).

- **State cursor** — `/root/.local/state/grok-mcp/memory-harvest.json` (outside the repo
  to avoid auto-commit churn).
- **Dry-run first** — `MEMORY_HARVEST_DRYRUN=1 node scripts/memory-harvest.mjs` writes
  candidates to `harvest-dryrun.log` without upserting. Flip live by running the timer
  without the env var (or drop it from the unit `Environment=` when ready).
- **Conflicts** — flagged with `needs-review` tag + Resend alert; never silent overwrite.
- **Requires** — `OPENROUTER_API_KEY` in `/etc/grok-mcp.env`; `grok-mcp.service` running
  on loopback. No URL rotation (no new MCP tools).

## What's NOT in this repo (by design)

- `/etc/grok-mcp.env` — secrets.
- `~/.config/journal-trigger/{secret,endpoint}` — journaling `/fire` token + URL (mode 600).
- `/root/*.crt /*.key` — Tailscale-managed cert state (Funnel re-issues its own).
- `/swapfile` — recreated by setup.sh, not stored.
- `node_modules/`, `build/` — rebuilt from the app repo.

## Layout

```
etc/systemd/system/grok-mcp.service   # the service unit (symlinked into place)
etc/sysctl.d/99-swap.conf             # vm.swappiness=10
home/.config/systemd/user/            # nightly auto-commit service + timer
home/.claude/settings.json            # Claude Code permissions + SessionStart hook (symlinked into place)
home/.bashrc                          # operator shell rc (interactive warn snippet + nvm); symlinked into place
home/journal-trigger/usage-gate.sh    # journaling usage gate (OAuth /usage; fail-closed, no retries)
home/journal-trigger/journal-trigger.sh  # gated /fire POST scheduler (symlinked into /root/journal-trigger/)
home/journal-trigger/crontab.txt      # hourly 1-6am PT root crontab (installed by setup.sh step 8)
scripts/commit-if-changed.sh          # commit repo iff dirty (hook + timer use it)
scripts/push-if-ahead.sh              # push to origin iff local is ahead (nightly timer only; off-box backup floor 24h)
scripts/warn-uncommitted.sh           # ~/.bashrc interactive reminder: warn if grok-mcp has uncommitted changes
scripts/smoke-test.sh                 # curl funnel + assert tool count; setup.sh's final self-check (retries while Funnel warms up)
scripts/drift-check.sh                # daily: assert the box still reproduces from this repo; drops a sentinel on drift
scripts/drift-banner.sh               # SessionStart hook: surface the drift sentinel into Claude's context
scripts/memory-harvest.mjs            # hourly: extract memory deltas from Claude transcripts → MCP upsert
home/.config/systemd/user/memory-harvest.{service,timer}  # harvester schedule (:07 PT)
.githooks/pre-commit                  # aborts commits containing key-shaped strings
.env.example                          # template for /etc/grok-mcp.env
setup.sh                              # idempotent rebuild
```

## Backup model

**Why the two repos have opposite policies:** this repo is **config** — edits are
small, rare, and complete-on-save, so an auto-commit always captures a coherent
state; auto-push is safe and desirable. `grok-mcp` is **live source under active
edit** — auto-push would force an auto-commit on whatever happens to be on disk,
which routinely means a half-finished mid-edit tree (broken build, dangling
refactor) snapshotted into history. So config auto-saves; source is committed by
hand at known-good points.

**astra-config (this repo) — auto-backed-up (config changes rarely, so every snapshot is coherent):**

- **Auto-commit (local):** the **SessionStart Claude hook** (`~/.claude/settings.json`,
  itself symlinked into this repo so it's captured) runs `commit-if-changed.sh` — commits
  this repo iff dirty. The **nightly user timer** (`astra-commit.timer`, **3am
  America/Los_Angeles**, DST-aware) is the floor.
- **Auto-push (off-box) — Option A, NIGHTLY:** the nightly timer runs `commit-if-changed.sh`
  **then** `push-if-ahead.sh` (2nd `ExecStart`), which pushes to `origin` only when local
  is ahead. **Off-box backup floor: 24h.** The SessionStart hook is **commit-only** — only
  the nightly path pushes. Auth: `credential.helper=store` + a `github.com` token in
  `~/.git-credentials` (user `zazesty`, set by `setup.sh` step 6).
- **Push failures are never silent:** every run appends to **`/root/.astra-push.log`**; a
  failure also drops **`/root/.astra-push.failed`**, which the `~/.bashrc` login warn net
  (`warn-uncommitted.sh`) surfaces on the operator's terminal until the next clean push.
- Force an immediate off-box backup: `git -C /root/astra-config push`.

**grok-mcp (the app) — NOT auto-backed-up, by design:**

- **Why manual:** it's a clone of upstream `ad-astra` *and* it's source under active edit.
  Wiring it into the nightly auto-push would force an auto-commit of the on-disk tree,
  which is frequently a broken mid-edit state (failing build, partial refactor) — that
  belongs nowhere in history. So it's backed up with **manual commit + push via its own
  flow**, committed only at known-good points. The `~/.bashrc` login warn net (`warn-uncommitted.sh`, interactive shells only,
  prints to the operator's terminal — **never** into Claude's context) nags whenever it
  has uncommitted work.
