#!/usr/bin/env bash
# Legacy Claude Code SessionStart hook — superseded by agy-session-start.sh in
# ~/.gemini/config/hooks.json so alerts follow the current primary agentic CLI (Antigravity).
# Always exits 0 so it can never block session start.
#
# Deliberately Claude-facing — config completeness is the assistant's job. This
# is the opposite stance from warn-uncommitted.sh (bashrc/interactive-only, kept
# OUT of Claude's context), which owns grok-mcp manual-backup hygiene.
ALERT="${ASTRA_DRIFT_ALERT:-/root/.astra-drift.alert}"
[ -f "$ALERT" ] && cat "$ALERT"
exit 0
