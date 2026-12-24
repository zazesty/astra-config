#!/usr/bin/env bash
# =============================================================================
# drift-check.sh — assert host zaz-astra is still reproducible from astra-config.
#
# Catches box state that a `setup.sh` rebuild would NOT reproduce, and drops a
# sentinel that the active primary CLI's SessionStart hook surfaces (currently
# Antigravity via agy-session-start.sh in ~/.gemini/config/hooks.json; previously
# Claude Code via drift-banner.sh) — where config completeness is the assistant's job to fix.
# (This is exactly the gap that left the journaling trigger un-backed-up until
# it was wired in. Deliberately Claude-facing, UNLIKE warn-uncommitted.sh, which
# owns grok-mcp backup hygiene and is kept operator-facing on purpose.)
#
# Checks (config-completeness only — grok-mcp push state is NOT here by design):
#   1. Tracked symlinks still resolve into the repo (broken/repointed/missing).
#   2. Every enabled systemd user timer / custom system unit has a tracked file.
#   3. The live root crontab matches the repo-tracked crontab.txt.
#   4. Every live /etc/grok-mcp.env KEY exists in .env.example (never values).
#   5. Managed system timers match the tracked timer policy.
#
# Usage:
#   drift-check.sh [REPO]   # run the check (default REPO=/root/astra-config)
#   drift-check.sh --ack    # accept current drift as intentional, clear the alert
# =============================================================================
set -uo pipefail

REPO="/root/astra-config"
ACK=""
case "${1:-}" in
  --ack) ACK=1 ;;
  "" ) ;;
  * ) REPO="$1" ;;
esac

ALERT="${ASTRA_DRIFT_ALERT:-/root/.astra-drift.alert}"
ACKED="${ASTRA_DRIFT_ACKED:-$REPO/state/drift.acked}"
ENV_FILE="${GROK_ENV:-/etc/grok-mcp.env}"
CRONTAB_TRACKED="$REPO/home/journal-trigger/crontab.txt"
stamp() { date -u +%Y-%m-%dT%H:%M:%SZ; }

findings=()

# --- check 1: tracked symlinks resolve into the repo -------------------------
# This list mirrors the `ln -sfnT` set in setup.sh step 5. Checks 2-4 below are
# the dynamic safety net that catches NEW box state even if this list lags.
symlinks=(
  "/etc/systemd/system/grok-mcp.service|etc/systemd/system/grok-mcp.service"
  "/etc/sysctl.d/99-swap.conf|etc/sysctl.d/99-swap.conf"
  "/etc/systemd/journald.conf.d/99-astra-size.conf|etc/systemd/journald.conf.d/99-astra-size.conf"
  "/root/.claude/settings.json|home/.claude/settings.json"
  "/root/.bashrc|home/.bashrc"
  "/root/journal-trigger/usage-gate.sh|home/journal-trigger/usage-gate.sh"
  "/root/journal-trigger/journal-trigger.sh|home/journal-trigger/journal-trigger.sh"
  "/root/budget-bot|budget-bot"
)
for u in astra-commit health-check capacity-watch drift-check or-timeout-review argon-usage ai-spend-review; do
  for k in service timer; do
    symlinks+=("/root/.config/systemd/user/$u.$k|home/.config/systemd/user/$u.$k")
  done
done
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
  oma-nightly.service \
  oma-post-run.service \
  oma-post-run.timer \
  oma-pr-drain.service \
  oma-pr-drain.timer \
  oma-proof-history.service \
  oma-weekly-report.service \
  oma-weekly-report.timer \
  grok-argon-proxy.service
do
  symlinks+=("/etc/systemd/system/$u|systemd/$u")
done
symlinks+=(
  "/root/.gemini/config/hooks.json|home/.gemini/config/hooks.json"
  "/root/.hermes/skills/productivity/budget-bot|home/.hermes/skills/productivity/budget-bot"
  "/root/.hermes/skills/productivity/budget-bot-ops|home/.hermes/skills/productivity/budget-bot-ops"
  "/root/.hermes/plugins/photon-canned|scripts/photon-canned"
)
for pair in "${symlinks[@]}"; do
  live="${pair%%|*}"; rel="${pair##*|}"
  exp="$(readlink -f "$REPO/$rel" 2>/dev/null)"
  got="$(readlink -f "$live" 2>/dev/null)"
  if [ -z "$exp" ]; then
    findings+=("symlink: repo source missing -> $rel")
  elif [ "$got" != "$exp" ]; then
    findings+=("symlink: $live -> ${got:-MISSING} (expected $exp)")
  fi
done

# --- check 2: enabled units have tracked unit files --------------------------
while read -r t; do
  [ -n "$t" ] || continue
  [ -f "$REPO/home/.config/systemd/user/$t" ] \
    || findings+=("unit: enabled user timer '$t' has no tracked file in the repo")
done < <(systemctl --user list-unit-files --state=enabled --no-legend 2>/dev/null \
           | awk '{print $1}' | grep -E '\.timer$' | sort -u)

while read -r u; do
  [ -n "$u" ] || continue
  if [ ! -f "$REPO/etc/systemd/system/$u" ] && [ ! -f "$REPO/systemd/$u" ]; then
    findings+=("unit: enabled custom system unit '$u' has no tracked file in the repo")
  fi
done < <(systemctl list-unit-files --state=enabled --no-legend 2>/dev/null \
           | grep -oiE '(grok|astra|journal|budget-bot|hermes|ifx|health-bot|oma-|codex-|job-scout-|fv-)[A-Za-z0-9_.@-]*\.(service|timer)' | sort -u)

# --- check 3: live root crontab == tracked crontab.txt -----------------------
if [ -f "$CRONTAB_TRACKED" ]; then
  if ! diff -q <(crontab -l 2>/dev/null) "$CRONTAB_TRACKED" >/dev/null 2>&1; then
    findings+=("crontab: live root crontab differs from tracked home/journal-trigger/crontab.txt")
  fi
else
  findings+=("crontab: tracked crontab.txt is missing from the repo")
fi

# --- check 4: live env KEYS all present in the template (names only) ----------
keys() { grep -oE '^[A-Z_]+=' "$1" 2>/dev/null | tr -d '=' | sort -u; }
if [ -r "$ENV_FILE" ]; then
  while read -r k; do
    [ -n "$k" ] && findings+=("env: live key '$k' is not in .env.example (rebuild scaffold would miss it)")
  done < <(comm -23 <(keys "$ENV_FILE") <(keys "$REPO/.env.example"))
fi

# --- check 5: managed system timer state ------------------------------------
if timer_findings="$(bash "$REPO/scripts/system-timer-policy.sh" check "$REPO" 2>&1)"; then
  if [[ -n "$timer_findings" ]]; then
    mapfile -t -O "${#findings[@]}" findings <<< "$timer_findings"
  fi
else
  findings+=("timer policy: check failed: $timer_findings")
fi

# --- check 6: OPERATOR.md script & timer reference sanity -------------------
if [[ -f "$REPO/docs/OPERATOR.md" && -f "$REPO/systemd/timer-policy.conf" ]]; then
  while IFS= read -r ref_finding; do
    [[ -n "$ref_finding" ]] && findings+=("$ref_finding")
  done < <(/usr/bin/python3 - "$REPO" <<'PY'
import re, sys
from pathlib import Path

repo = Path(sys.argv[1])
op_path = repo / "docs/OPERATOR.md"
op_bytes = op_path.stat().st_size
if op_bytes > 16000:
    print(f"operator-size: docs/OPERATOR.md is {op_bytes} bytes (max 16000; risk of CLI rule truncation)")
op_text = op_path.read_text(encoding="utf-8")
policy = {}
for line in (repo / "systemd/timer-policy.conf").read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if not line or line.startswith("#"):
        continue
    parts = line.split()
    if len(parts) >= 2:
        policy[parts[0]] = parts[1]

seen = set()
for lineno, line in enumerate(op_text.splitlines(), start=1):
    # 1) Backticked scripts/... paths must exist in repo (skip wildcards/placeholders)
    for m in re.finditer(r"`(scripts/[A-Za-z0-9_./-]+)`", line):
        rel = m.group(1)
        if "*" in rel or "<" in rel or rel in seen:
            continue
        if not (repo / rel).exists() and not (Path("/root/grok-mcp") / rel).exists():
            seen.add(rel)
            print(f"operator-ref: docs/OPERATOR.md:{lineno} references missing {rel}")
    # 2) Any disabled/retired timer mentioned without disabled/retired/off/legacy wording
    low = line.lower()
    for m in re.finditer(r"\b([a-z0-9][a-z0-9_.-]*\.timer)\b", line):
        t = m.group(1)
        st = policy.get(t)
        if st in ("disabled", "retired") and not any(w in low for w in ("disabled", "retired", "off", "legacy")):
            key = f"timer:{t}"
            if key not in seen:
                seen.add(key)
                print(f"operator-ref: docs/OPERATOR.md:{lineno} mentions {st} timer {t} as active")
PY
  )
fi

# --- ack / alert bookkeeping -------------------------------------------------
fingerprint() { printf '%s\n' "${findings[@]}" | sort | sha256sum | cut -d' ' -f1; }

if [ -n "$ACK" ]; then
  if [ "${#findings[@]}" -eq 0 ]; then
    rm -f "$ALERT" "$ACKED"; echo "drift-check: nothing to ack (already clean)."; exit 0
  fi
  mkdir -p "$(dirname "$ACKED")"; fingerprint > "$ACKED"; rm -f "$ALERT"
  echo "drift-check: acknowledged ${#findings[@]} item(s) as intentional; alert cleared."
  exit 0
fi

if [ "${#findings[@]}" -eq 0 ]; then
  rm -f "$ALERT" "$ACKED"; echo "drift-check: CLEAN — box reproduces from $REPO"; exit 0
fi

if [ -f "$ACKED" ] && [ "$(fingerprint)" = "$(cat "$ACKED" 2>/dev/null)" ]; then
  rm -f "$ALERT"
  echo "drift-check: ${#findings[@]} item(s) drift, all match the acked baseline — suppressed."
  exit 0
fi

{
  echo "🧭 DRIFT CHECK — box state not reflected in the astra-config rebuild (checked $(stamp))"
  printf '%s\n' "${findings[@]}" | sed 's/^/   • /'
  echo "   Fix: mirror each item into $REPO (symlink / unit / crontab.txt / .env.example), then commit."
  echo "   Intentional & not-yet-mirrored? Dismiss: bash $REPO/scripts/drift-check.sh --ack"
} > "$ALERT"
rm -f "$ACKED"   # findings changed since any prior ack
echo "drift-check: DRIFT detected (${#findings[@]} item(s)) -> $ALERT"
exit 0
