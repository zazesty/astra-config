#!/usr/bin/env bash
# =============================================================================
# astra-config :: reproducible rebuild for host zaz-astra
# Goal: clone + run setup.sh + paste 2 API keys = working box in ~30 min.
# Idempotent: safe to re-run. Run as root from the repo root: sudo bash setup.sh
# =============================================================================
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP=/root/grok-mcp
APP_REPO="https://github.com/zazesty/ad-astra.git"
NODE_VERSION="22.22.3"
NVM_DIR=/root/.nvm
FUNNEL_PORT=3000

say() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }

[ "$(id -u)" -eq 0 ] || { echo "Run as root (sudo bash setup.sh)"; exit 1; }

# -----------------------------------------------------------------------------
say "1/10  APT packages (curl, git, tailscale)"
apt-get update -qq
apt-get install -y curl git python3 python3-langdetect python3-requests poppler-utils tmux
if ! command -v tailscale >/dev/null; then
  curl -fsSL https://pkgs.tailscale.com/stable/debian/trixie.noarmor.gpg \
    | tee /usr/share/keyrings/tailscale-archive-keyring.gpg >/dev/null
  curl -fsSL https://pkgs.tailscale.com/stable/debian/trixie.tailscale-keyring.list \
    | tee /etc/apt/sources.list.d/tailscale.list >/dev/null
  apt-get update -qq
  apt-get install -y tailscale
  systemctl enable --now tailscaled
fi

# -----------------------------------------------------------------------------
say "2/10  Node ${NODE_VERSION} via nvm"
if [ ! -s "$NVM_DIR/nvm.sh" ]; then
  curl -fsSL https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.1/install.sh | bash
fi
# shellcheck disable=SC1091
. "$NVM_DIR/nvm.sh"
nvm install "$NODE_VERSION"
nvm use "$NODE_VERSION"
NODE_BIN="$NVM_DIR/versions/node/v${NODE_VERSION}/bin"
ln -sfn "$NODE_BIN/node" /usr/local/bin/node
ln -sfn "$NODE_BIN/npm"  /usr/local/bin/npm
ln -sfn "$NODE_BIN/npx"  /usr/local/bin/npx
# Global agent CLI entry points and interactive guards
GUARD="$REPO/scripts/agent-guard.sh"
[ -e "$NODE_BIN/codex" ] && ln -sfn "$GUARD" /usr/local/bin/codex
[ -e /root/.local/share/claude/versions ] || [ -e /home/dev/.local/share/claude/versions ] && ln -sfn "$GUARD" /usr/local/bin/claude
AGY_WRAP="$REPO/scripts/agy-wrapper.sh"
[ -e /root/.local/bin/agy ] && ln -sfn "$AGY_WRAP" /usr/local/bin/agy
[ -e /root/.local/bin/agy ] && ln -sfn "$AGY_WRAP" /usr/local/bin/agy-gcp
[ -e /root/.local/bin/agy ] && ln -sfn "$AGY_WRAP" /usr/local/bin/antigravity
[ -e /root/.grok/bin/grok ] && ln -sfn "$GUARD" /usr/local/bin/grok

# -----------------------------------------------------------------------------
say "3/10  Clone + build the MCP app (ad-astra -> $APP)"
if [ ! -d "$APP/.git" ]; then
  git clone "$APP_REPO" "$APP" || {
    echo "ERROR: clone of $APP_REPO failed. If that repo is PRIVATE, configure a" >&2
    echo "       token/SSH key for read access first, then re-run setup.sh." >&2
    exit 1
  }
fi
cd "$APP"
"$NODE_BIN/npm" ci
"$NODE_BIN/npm" run build
cp src/kalshi-series.json build/   # GOTCHA: tsc does not copy JSON; oddsTool needs it in build/
if [ -f scripts/pre-push ]; then
  chmod +x scripts/pre-push scripts/verify-live.mjs scripts/push-verified.sh 2>/dev/null || true
  ln -sfn ../../scripts/pre-push .git/hooks/pre-push
fi
cd "$REPO"

# -----------------------------------------------------------------------------
say "4/10  Swap (2G /swapfile, swappiness via sysctl symlink later)"
if ! swapon --show=NAME --noheadings | grep -qx /swapfile; then
  if [ ! -f /swapfile ]; then
    fallocate -l 2G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=2048
    chmod 600 /swapfile
    mkswap /swapfile
  fi
  swapon /swapfile
fi
grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab

# -----------------------------------------------------------------------------
say "5/10  Symlink authored config (Stow-style: system -> repo)"
# systemd reads symlinked unit files fine after daemon-reload. Secrets/state are
# NEVER symlinked.
ln -sfnT "$REPO/etc/systemd/system/grok-mcp.service" /etc/systemd/system/grok-mcp.service
ln -sfnT "$REPO/etc/sysctl.d/99-swap.conf"            /etc/sysctl.d/99-swap.conf
mkdir -p /etc/systemd/journald.conf.d
ln -sfnT "$REPO/etc/systemd/journald.conf.d/99-astra-size.conf" /etc/systemd/journald.conf.d/99-astra-size.conf
# Budget Bot, IFX, health-bot, Hermes, OMA, Codex, Job Scout. Live path is the repo file.
for u in \
  budget-bot-buy-queue-ask.service \
  budget-bot-eom-leftover.service \
  budget-bot-eom-leftover.timer \
  budget-bot-norcal-plaid-nudge.service \
  budget-bot-norcal-plaid-nudge.timer \
  budget-bot-norcal-quarantine-recheck.service \
  budget-bot-norcal-quarantine-recheck.timer \
  budget-bot-plaid-link.service \
  budget-bot-plaid-webhook.service \
  budget-bot-poll.service \
  budget-bot-poll.timer \
  budget-bot-tax-quarterly.service \
  budget-bot-tax-quarterly.timer \
  budget-bot-cull-review.service \
  budget-bot-cull-review.timer \
  budget-bot-recovery.service \
  budget-bot-recovery.timer \
  codex-weekly-usage.service \
  codex-weekly-usage.timer \
  fv-nightly.service \
  fv-nightly.timer \
  fv-upstream-pr.service \
  fv-upstream-pr.timer \
  fv-weekly-report.service \
  fv-weekly-report.timer \
  health-bot.service \
  hermes-gateway.service \
  hermes-dashboard.service \
  photon-heal.service \
  photon-heal.timer \
  ifx-cycle-nudge.service \
  ifx-cycle-nudge.timer \
  ifx-form.service \
  job-scout-daily.service \
  job-scout-daily.timer \
  job-scout-web.service \
  oma-claims.service \
  oma-claims.timer \
  oma-eval.service \
  oma-eval-notify.service \
  oma-eval-notify.timer \
  oma-sweeper.service \
  oma-sweeper.timer \
  oma-nightly.service \
  oma-post-run.service \
  oma-post-run.timer \
  oma-pr-drain.service \
  oma-pr-drain.timer \
  oma-proof-history.service \
  oma-weekly-report.service \
  oma-weekly-report.timer \
  fv-nightly.service \
  fv-nightly.timer \
  fv-weekly-report.service \
  fv-weekly-report.timer \
  grok-argon-proxy.service
do
  ln -sfnT "$REPO/systemd/$u" "/etc/systemd/system/$u"
done
# Old hermes-finance unit names, still pointed at the budget-bot units.
ln -sfnT /etc/systemd/system/budget-bot-plaid-link.service /etc/systemd/system/hermes-plaid-link.service
ln -sfnT /etc/systemd/system/budget-bot-plaid-webhook.service /etc/systemd/system/hermes-plaid-webhook.service
ln -sfnT /etc/systemd/system/budget-bot-eom-leftover.timer /etc/systemd/system/hermes-eom-leftover.timer
ln -sfnT /etc/systemd/system/budget-bot-poll.timer /etc/systemd/system/hermes-finance-poll.timer
ln -sfnT /etc/systemd/system/budget-bot-norcal-plaid-nudge.timer /etc/systemd/system/hermes-norcal-plaid-nudge.timer
ln -sfnT /etc/systemd/system/budget-bot-norcal-quarantine-recheck.timer /etc/systemd/system/hermes-norcal-quarantine-recheck.timer
chmod 644 "$REPO/etc/systemd/system/grok-mcp.service" "$REPO/etc/sysctl.d/99-swap.conf"
sysctl --system >/dev/null

mkdir -p /root/.config/systemd/user
mkdir -p /root/.codex/rules
ln -sfnT "$REPO/home/.codex/rules/default.rules" /root/.codex/rules/default.rules
ln -sfnT "$REPO/home/.config/systemd/user/astra-commit.service" /root/.config/systemd/user/astra-commit.service
ln -sfnT "$REPO/home/.config/systemd/user/astra-commit.timer"   /root/.config/systemd/user/astra-commit.timer
ln -sfnT "$REPO/home/.config/systemd/user/health-check.service" /root/.config/systemd/user/health-check.service
ln -sfnT "$REPO/home/.config/systemd/user/health-check.timer"   /root/.config/systemd/user/health-check.timer
ln -sfnT "$REPO/home/.config/systemd/user/capacity-watch.service" /root/.config/systemd/user/capacity-watch.service
ln -sfnT "$REPO/home/.config/systemd/user/capacity-watch.timer"   /root/.config/systemd/user/capacity-watch.timer
ln -sfnT "$REPO/home/.config/systemd/user/drift-check.service" /root/.config/systemd/user/drift-check.service
ln -sfnT "$REPO/home/.config/systemd/user/drift-check.timer"   /root/.config/systemd/user/drift-check.timer
mkdir -p /root/.gemini/config
ln -sfnT "$REPO/home/.gemini/config/hooks.json" /root/.gemini/config/hooks.json
rm -f /root/.config/systemd/user/{memory-harvest,journal-oauth-watch,claude-journal-cleanup,grok-journal-pause-reminder,grok-journal-read-reminder}.{service,timer}
ln -sfnT "$REPO/home/.config/systemd/user/grok-restart-reminder.service" /root/.config/systemd/user/grok-restart-reminder.service
ln -sfnT "$REPO/home/.config/systemd/user/grok-restart-reminder.path"    /root/.config/systemd/user/grok-restart-reminder.path
ln -sfnT "$REPO/home/.config/systemd/user/grok-restart-reminder.timer"   /root/.config/systemd/user/grok-restart-reminder.timer
ln -sfnT "$REPO/home/.config/systemd/user/grok-journal.service" /root/.config/systemd/user/grok-journal.service
ln -sfnT "$REPO/home/.config/systemd/user/grok-journal.timer"   /root/.config/systemd/user/grok-journal.timer
ln -sfnT "$REPO/home/.config/systemd/user/or-timeout-review.service" /root/.config/systemd/user/or-timeout-review.service
ln -sfnT "$REPO/home/.config/systemd/user/or-timeout-review.timer"   /root/.config/systemd/user/or-timeout-review.timer
ln -sfnT "$REPO/home/.config/systemd/user/argon-usage.service" /root/.config/systemd/user/argon-usage.service
ln -sfnT "$REPO/home/.config/systemd/user/argon-usage.timer"   /root/.config/systemd/user/argon-usage.timer
ln -sfnT "$REPO/home/.config/systemd/user/ai-spend-review.service" /root/.config/systemd/user/ai-spend-review.service
ln -sfnT "$REPO/home/.config/systemd/user/ai-spend-review.timer"   /root/.config/systemd/user/ai-spend-review.timer
ln -sfnT "$REPO/home/.config/systemd/user/vps-telemetry.service" /root/.config/systemd/user/vps-telemetry.service
ln -sfnT "$REPO/home/.config/systemd/user/vps-telemetry.timer"   /root/.config/systemd/user/vps-telemetry.timer

# Claude Code settings (permissions + SessionStart auto-commit hook)
mkdir -p /root/.claude
ln -sfnT "$REPO/home/.claude/settings.json" /root/.claude/settings.json

# Design specs → /root (agents + humans). Canonical in docs/specs/; A+C also in grok-mcp/docs.
say "specs  Install design docs into /root"
mkdir -p /root
if [ -d "$REPO/docs/specs" ]; then
  for f in "$REPO"/docs/specs/*.md; do
    [ -f "$f" ] || continue
    base="$(basename "$f")"
    # Do not clobber a newer live copy (e.g. mid-edit on the box).
    if [ ! -f "/root/$base" ] || [ "$f" -nt "/root/$base" ]; then
      cp -a "$f" "/root/$base"
    fi
  done
fi

# ~/.bashrc is tracked in the repo (carries the interactive grok-mcp warn snippet +
# nvm setup). Symlink it into place; replaces the fresh-box default .bashrc.
ln -sfnT "$REPO/home/.bashrc" /root/.bashrc

# Belt-and-suspenders for the login warn net: if something atomic-replaces
# ~/.bashrc back into a plain file (nvm/rustup/editors do this, swapping the
# symlink away), re-append the interactive warn snippet — but ONLY if the marker
# is absent, so re-runs stay idempotent. Guarded with `case $- in *i*` so it
# never runs in non-interactive shells.
if ! grep -q 'warn-uncommitted.sh' /root/.bashrc 2>/dev/null; then
  cat >> /root/.bashrc <<'BASHRC_WARN'

# grok-mcp uncommitted-work reminder (interactive shells only)
case $- in
  *i*) /root/astra-config/scripts/warn-uncommitted.sh ;;
esac
BASHRC_WARN
fi

# Journaling usage-gated trigger: scripts symlinked Stow-style (canonical copies
# live in the repo). Secrets are scaffolded in step 7, crontab installed in step 8.
mkdir -p /root/journal-trigger
ln -sfnT "$REPO/home/journal-trigger/usage-gate.sh"      /root/journal-trigger/usage-gate.sh
ln -sfnT "$REPO/home/journal-trigger/journal-trigger.sh" /root/journal-trigger/journal-trigger.sh

# -----------------------------------------------------------------------------
say "6/10  Git hooks + script perms + push credential helper"
# Identity for commits made by the auto-commit hook/timer + manual commits.
git config --global user.name "Zavdi"
git config --global user.email "zazesty@gmail.com"
# Root-owned repo can trip Git's "dubious ownership" guard in some contexts;
# mark it safe so the hooks/timer never refuse to operate on it.
git config --global --add safe.directory "$REPO"
if id dev >/dev/null 2>&1; then
  sudo -u dev git config --global user.name "Zavdi"
  sudo -u dev git config --global user.email "zazesty@gmail.com"
  sudo -u dev git config --global --add safe.directory "$REPO"
  sudo -u dev git config --global --add safe.directory "$APP"
  sudo -u dev git config --global --add safe.directory "/root/memory"
fi
git -C "$REPO" config core.hooksPath .githooks
chmod +x "$REPO"/.githooks/* "$REPO"/scripts/*.sh "$REPO"/home/journal-trigger/*.sh

# Off-box auto-push (nightly, via astra-commit.service -> push-if-ahead.sh) needs
# a credential it can use unattended. credential.helper=store reads a plaintext
# token from ~/.git-credentials (root-owned, chmod 600). The TOKEN ITSELF is a
# secret and is NEVER in this repo — the operator supplies it once (below).
git config --global credential.helper store
# Non-interactive auth probe: GIT_TERMINAL_PROMPT=0 makes a missing credential
# fail fast instead of hanging setup waiting for a password.
if GIT_TERMINAL_PROMPT=0 git -C "$REPO" push --dry-run origin HEAD >/dev/null 2>&1; then
  echo "  push auth OK — nightly off-box backup is wired."
else
  echo "  ⚠️  No working push credential yet for $(git -C "$REPO" remote get-url origin)."
  echo "      The nightly 3am auto-push needs one. After setup, store it once:"
  echo "        printf 'https://<user>:<TOKEN>@github.com\\n' >> ~/.git-credentials"
  echo "        chmod 600 ~/.git-credentials   # then: git -C $REPO push"
  echo "      (Until then, commits are local-only; the login warn net will flag failures.)"
fi

# -----------------------------------------------------------------------------
say "7/10  Secrets file scaffold (blank; you fill it below)"
if [ ! -f /etc/grok-mcp.env ]; then
  cp "$REPO/.env.example" /etc/grok-mcp.env
  chmod 600 /etc/grok-mcp.env
fi

# Journaling /fire trigger creds — separate from the MCP env, and OUTSIDE the repo
# (never committed). Blank scaffold at mode 600; you paste the real values in
# step 10. Until then the trigger logs missing_secret_or_endpoint and fires nothing.
install -d -m 700 /root/.config/journal-trigger
install -d -m 755 /root/.local/state
[ -f /root/.config/journal-trigger/secret ]   || install -m 600 /dev/null /root/.config/journal-trigger/secret
[ -f /root/.config/journal-trigger/endpoint ] || install -m 600 /dev/null /root/.config/journal-trigger/endpoint

# -----------------------------------------------------------------------------
say "8/10  Enable units (system + user nightly commit timer)"
systemctl daemon-reload
bash "$REPO/scripts/system-timer-policy.sh" apply "$REPO"
# Left to Solve proof-history bare blob-filtered mirror (idempotent cold-rebuild bootstrap).
install -d -m 700 /var/lib/oma-proof-history
if [ ! -d /var/lib/oma-proof-history/main.git ]; then
  python3 "$REPO/scripts/oma_proof_history.py" --maintain --mirror /var/lib/oma-proof-history/main.git \
    || echo "  ⚠️  OMA proof-history mirror bootstrap failed (oma-claims.timer will retry via oma-proof-history.service)."
fi
# System timers are enabled/disabled by systemd/timer-policy.conf above.
systemctl enable --now job-scout-web.service
systemctl enable grok-mcp.service
loginctl enable-linger root            # so the user timer runs without a login session
# Ensure the root user-systemd manager is up before --user calls (fresh box has none yet)
XDG_RUNTIME_DIR="/run/user/$(id -u)"; export XDG_RUNTIME_DIR
systemctl start "user@$(id -u).service" 2>/dev/null || true
systemctl --user daemon-reload
systemctl --user enable --now astra-commit.timer
systemctl --user enable --now health-check.timer
systemctl --user enable --now capacity-watch.timer
systemctl --user enable --now drift-check.timer
# Claude transcript harvest and the OAuth watch are off. Do not re-enable.
systemctl --user disable --now memory-harvest.timer 2>/dev/null || true
systemctl --user disable --now journal-oauth-watch.timer 2>/dev/null || true
systemctl --user enable --now or-timeout-review.timer
systemctl --user enable --now argon-usage.timer
systemctl --user enable --now ai-spend-review.timer
systemctl --user enable --now vps-telemetry.timer
install -d -m 755 /var/lib/grok-mcp
systemctl --user enable --now grok-restart-reminder.path
systemctl --user enable --now grok-restart-reminder.timer
# Grok journal emails are disabled (2026-11-21); do not re-enable on rebuild.
systemctl --user disable --now grok-journal-pause-reminder.timer 2>/dev/null || true
systemctl --user disable --now grok-journal-read-reminder.timer 2>/dev/null || true
systemctl --user reset-failed grok-journal-pause-reminder.timer grok-journal-read-reminder.timer 2>/dev/null || true
systemctl --user enable --now ops-log.timer
systemctl --user enable --now git-access-check.timer
systemctl --user enable --now consumer-health.timer
# Grok journal autopilot (02:00 PT). No-ops unless ~/.config/grok-journal/enabled.
systemctl --user enable --now grok-journal.timer
# Claude journal retirement: archive 2026-08-16 / delete secrets 2026-08-30 (completed)
systemctl --user disable --now claude-journal-cleanup.timer 2>/dev/null || true
# Ensure agent job scripts executable after rebuild
chmod +x "$REPO"/scripts/agent-run.sh "$REPO"/scripts/grok-journal-run.sh \
  "$REPO"/scripts/grok-journal-read-reminder.sh \
  "$REPO"/scripts/grok-journal-pause-reminder.sh \
  "$REPO"/agent-jobs/*.sh 2>/dev/null || true
chmod +x "$REPO"/scripts/box-status.sh "$REPO"/scripts/standing-todos.sh \
  "$REPO"/scripts/env-presence.sh "$REPO"/scripts/photon-heal.sh \
  "$REPO"/scripts/argon-usage.py \
  "$REPO"/scripts/argon-thought-proxy.py \
  "$REPO"/scripts/ai-spend-review.py \
  "$REPO"/scripts/vps-telemetry.py 2>/dev/null || true
# Agent UX state (status/todos/env map) — private; not secrets.
# The board directory is the only writable path under here (grok-mcp
# ProtectHome=read-only). The public standing-todos.json path is a symlink
# into it. A missing directory at service start is not whitelisted later.
install -d -m 700 /root/.local/state/astra
install -d -m 700 /root/.local/state/astra/standing-todos
board_link=/root/.local/state/astra/standing-todos.json
board_real=/root/.local/state/astra/standing-todos/standing-todos.json
if [ -f "$board_link" ] && [ ! -L "$board_link" ] && [ ! -e "$board_real" ]; then
  mv "$board_link" "$board_real"
fi
if [ ! -e "$board_real" ]; then
  printf '%s\n' '{"schema":"standing-todos/v1","updated":null,"items":[]}' > "$board_real"
  chmod 644 "$board_real"
fi
if [ ! -e "$board_link" ]; then
  ln -s standing-todos/standing-todos.json "$board_link"
fi
install -m 700 "$REPO/scripts/env-presence.sh" /root/.local/state/astra/env-presence.sh
# OPERATOR rails: symlink at /root to repo source (memory detail stays in /root/memory)
if [ -f "$REPO/docs/OPERATOR.md" ]; then
  ln -sfn "$REPO/docs/OPERATOR.md" /root/OPERATOR.md
  ln -sfn /root/OPERATOR.md /root/GEMINI.md
fi
# Ensure dev user can traverse /root and owns project directories
if id dev >/dev/null 2>&1; then
  chown root:dev /root 2>/dev/null || true
  chmod 750 /root 2>/dev/null || true
  chown -R dev:dev /root/grok-mcp /root/astra-config /root/memory /root/health-bot /root/Grok-Journal /root/Grok_Journal /root/.claude /home/dev/.claude 2>/dev/null || true
  ln -sfn "$REPO/CLAUDE.md" /root/CLAUDE.md
  ln -sfn "$REPO/CLAUDE.md" /home/dev/CLAUDE.md
  ln -sfn /root/OPERATOR.md /home/dev/GEMINI.md
  ln -sfn /root/OPERATOR.md /home/dev/AGENTS.md
  chown -h dev:dev /root/CLAUDE.md /home/dev/CLAUDE.md /home/dev/GEMINI.md /home/dev/AGENTS.md 2>/dev/null || true
  mkdir -p /home/dev/.codex/rules
  ln -sfnT "$REPO/home/.codex/rules/default.rules" /home/dev/.codex/rules/default.rules
  chown -R dev:dev /home/dev/.codex 2>/dev/null || true
  mkdir -p /home/dev/.local/bin
  ln -sfn "$GUARD" /home/dev/.local/bin/claude
  ln -sfn "$GUARD" /home/dev/.local/bin/grok
  ln -sfn "$GUARD" /home/dev/.local/bin/codex
  chown -h dev:dev /home/dev/.local/bin/claude /home/dev/.local/bin/grok /home/dev/.local/bin/codex 2>/dev/null || true
fi
# Budget Bot Photon skills. Canonical in the repo; live path is the symlink.
mkdir -p /root/.hermes/skills/productivity
ln -sfnT "$REPO/home/.hermes/skills/productivity/budget-bot" /root/.hermes/skills/productivity/budget-bot
ln -sfnT "$REPO/home/.hermes/skills/productivity/standing-todos" /root/.hermes/skills/productivity/standing-todos
ln -sfnT "$REPO/home/.hermes/skills/productivity/budget-bot-ops" /root/.hermes/skills/productivity/budget-bot-ops
# Hermes reply wall-clock log. Gateway loads hooks once per process.
mkdir -p /root/.hermes/hooks
ln -sfnT "$REPO/home/.hermes/hooks/reply-latency" /root/.hermes/hooks/reply-latency
# Unattended review may patch/remove Hermes memory. Marker is outside the
# install tree. The gateway unit re-applies the install patch on start.
install -d -m 700 /root/.hermes
if [ ! -f /root/.hermes/HERMES_MEMORY_AUTO_CONSOLIDATE ]; then
  printf '%s\n' \
    'Unattended Hermes review may patch and remove its own memory.' \
    'Armed by setup.sh. Delete this file to restore the stock gate.' \
    > /root/.hermes/HERMES_MEMORY_AUTO_CONSOLIDATE
  chmod 644 /root/.hermes/HERMES_MEMORY_AUTO_CONSOLIDATE
fi
# Photon canned intercept. Canonical in the repo; live path is the symlink.
mkdir -p /root/.hermes/plugins
ln -sfnT "$REPO/scripts/photon-canned" /root/.hermes/plugins/photon-canned
# Hermes cron scripts sandbox rejects symlinks escaping ~/.hermes/scripts/; keep real wrapper here.
install -d -m 700 /root/.hermes/scripts
cat > /root/.hermes/scripts/weekly_kaizen_preflight.py <<'PYSHIM'
#!/usr/bin/env python3
"""In-tree entrypoint for Hermes cron (--script sandbox requires real file here)."""
import os
import sys

TARGET = "/root/astra-config/scripts/weekly-kaizen-preflight.py"
os.execv(sys.executable, [sys.executable, TARGET, *sys.argv[1:]])
PYSHIM
chmod 700 /root/.hermes/scripts/weekly_kaizen_preflight.py
systemctl enable --now grok-argon-proxy.service
# Point Grok Build's Hydrogen seat at Vertex via the local thought-signature proxy.
# Drops legacy [model.argon]/[model.flash] and pins general-purpose -> hydrogen. Leaves MCP URLs alone.
if [ -f /root/.grok/config.toml ]; then
  python3 "$REPO/scripts/argon-thought-proxy.py" --point-config /root/.grok/config.toml
fi
systemctl enable --now \
  budget-bot-buy-queue-ask.service \
  budget-bot-plaid-link.service \
  budget-bot-plaid-webhook.service \
  health-bot.service \
  hermes-gateway.service \
  hermes-dashboard.service \
  ifx-form.service \
  photon-heal.timer \
  budget-bot-eom-leftover.timer \
  budget-bot-tax-quarterly.timer \
  budget-bot-cull-review.timer \
  budget-bot-recovery.timer \
  budget-bot-norcal-plaid-nudge.timer \
  budget-bot-norcal-quarantine-recheck.timer \
  budget-bot-poll.timer
# IFX cycle-log emails off 2026-10-08 (BMs stable). Form + CLI stay.
# Do not `systemctl disable` this timer: the /etc unit is a symlink into the
# repo, and disable deletes that symlink. Drop only the wants link, then
# put the unit file back. Re-arm only if asked (nudge_email true, then enable).
rm -f /etc/systemd/system/timers.target.wants/ifx-cycle-nudge.timer
ln -sfnT "$REPO/systemd/ifx-cycle-nudge.timer" /etc/systemd/system/ifx-cycle-nudge.timer
systemctl daemon-reload
# Budget Bot code. Canonical live path is /root/budget-bot; old
# /root/hermes-finance symlink is kept as a compatibility alias.
if [ -d "$REPO/budget-bot" ]; then
  ln -sfnT "$REPO/budget-bot" /root/budget-bot
  ln -sfnT "$REPO/budget-bot" /root/hermes-finance
fi
install -d -m 700 /root/.local/state/budget-bot
if [ -d /root/.local/state/hermes-finance ] && [ ! -L /root/.local/state/hermes-finance ]; then
  : # live data may still sit at the old path until a one-time migrate
else
  ln -sfnT /root/.local/state/budget-bot /root/.local/state/hermes-finance
fi
# Secrets template only (never a filled file)
if [ ! -f /etc/budget-bot.env ] && [ ! -f /etc/hermes-finance.env ]; then
  echo "  (optional) later: sudo cp $REPO/budget-bot.env.example /etc/budget-bot.env && chmod 600 ..."
fi

# Journaling scheduler: install the hourly 1-6am PT root crontab. This is the
# only root crontab on this box, so a plain install is correct on a fresh rebuild.
# (Edits to crontab.txt require re-running this line — a symlink can't drive the
# cron spool. The scripts it calls ARE symlinks, so script edits need no re-install.)
crontab "$REPO/home/journal-trigger/crontab.txt"

# -----------------------------------------------------------------------------
say "9/10  Tailscale auth + Funnel"
# Interactive: opens a browser-auth URL. Re-auth this box to the tailnet.
tailscale up
# Public HTTPS -> local MCP server. Persists in tailscaled state, survives reboot.
tailscale funnel --bg "$FUNNEL_PORT"
# Optional Hermes clients: HTTPS stays within the tailnet. Secrets are restored
# separately, so only configure these listeners when their credentials exist.
if [ -f /etc/hermes-dashboard.env ]; then
  tailscale serve --bg --https=9443 http://127.0.0.1:9119
fi
if [ -f /root/.hermes/.env ] && grep -q '^API_SERVER_KEY=.' /root/.hermes/.env; then
  tailscale serve --bg --https=9444 http://127.0.0.1:8642
fi
# Toggling HTTPS/Funnel/DNS can leave tailscaled serving a stale cert (intermittent
# 500 on the funnel URL). Restarting clears it; auth + the --bg funnel config both
# persist in tailscaled state across the restart, so this is safe to re-run.
systemctl restart tailscaled

# -----------------------------------------------------------------------------
say "10/10  Authenticate Agent CLIs"
cat <<EOF

  Edit /etc/grok-mcp.env and fill in the keys (it was scaffolded blank):
      OPENROUTER_API_KEY=sk-or-... (https://openrouter.ai/keys — set a spend cap;
                                  powers Grok x-ai/grok-4.7, Sol, Sonnet, and
                                  the default GEMINI_TRANSPORT=openrouter; also
                                  add GEMINI_API_KEY as a BYOK provider key in
                                  the OpenRouter dashboard)
      GEMINI_API_KEY=...         (https://aistudio.google.com — RESTRICT key to
                                  the Generative Language API, or it's blocked)

  OPTIONAL (alert emails; absent = alerts safely no-op):
      RESEND_API_KEY=...         (https://resend.com — sign up with the address
                                  in NOTIFY_EMAIL_TO so no-domain self-send works)
      NOTIFY_EMAIL_TO=zazesty@gmail.com

  In another shell:  sudo nano /etc/grok-mcp.env

  OPTIONAL (journaling auto-trigger; absent = the cron runs but fires nothing):
      In Claude Code on the web, create/locate the Routine for zazesty/Journaling,
      add an API trigger, and copy its URL + generate its token (shown ONCE). Then,
      pasting each value alone (Enter, then Ctrl-D):
        cat > /root/.config/journal-trigger/endpoint   # the /fire URL
        cat > /root/.config/journal-trigger/secret      # the sk-ant-oat01-... token
      (Both files were scaffolded blank at mode 600 in step 7. No restart needed —
       the next cron tick picks them up.)

  Authenticate Agent CLIs.

EOF
if [ -t 0 ] && [ -z "${NONINTERACTIVE:-}" ]; then
  read -rp "Press Enter once BOTH keys are saved in /etc/grok-mcp.env... " _
fi

systemctl start grok-mcp.service || systemctl restart grok-mcp.service
sleep 2
say "Service status:"
systemctl --no-pager --lines=0 status grok-mcp.service || true

# -----------------------------------------------------------------------------
say "Smoke-test — curl the funnel + assert tool count (retries while Funnel warms up)"
# Self-check: hits the PUBLIC funnel URL and asserts EXPECTED_TOOLS tools are
# served. Retries internally because Funnel can take a few seconds to come live
# after a fresh `tailscale up`. Loud + fatal on failure so a broken rebuild
# can't pass silently.
if bash "$REPO/scripts/smoke-test.sh"; then
  say "Done. Rebuild verified end-to-end. ✅"
  cat <<'EOF'

  ↻ Server side is green — but consumers pointing at the OLD MCP_PATH won't
    follow automatically. If the path changed (rebuild or rotation), repoint
    live consumers by hand (fail SILENTLY when stale):
      • claude.ai project connector — reconnect to the new URL
      • Grok connector — reconnect (also busts its per-URL tool cache)
    Do not chase Claude Code / journaling-routine MCP.
    Full checklist: README "Rotating the URL (MCP_PATH)".
EOF
else
  echo
  echo "⚠️  Smoke-test FAILED — the box is built but the funnel isn't serving the"
  echo "    expected tools yet. Check: systemctl status grok-mcp.service and"
  echo "    tailscale funnel status, then re-run: sudo bash scripts/smoke-test.sh"
  exit 1
fi
