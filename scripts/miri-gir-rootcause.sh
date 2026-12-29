#!/usr/bin/env bash
# Detached investigation: check gtk-rs/gir for a single root cause behind the 4 paused
# gtk-rs -sys UB findings (glib-sys, gobject-sys, gtk-sys, gdk-sys).
# If root cause confirmed: dedup & file 1 upstream issue (or PR if clean+tested) on gtk-rs/gir,
# and mark the 4 entries superseded_upstream in pending-filings.jsonl.
# Else: flip the 4 entries back to pending so the 1/2h drip queue files them.
set -euo pipefail

export PATH="/root/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export HOME="/root"

AGY_WARM="/root/astra-config/scripts/agy-warm-turn.py"
LOG="/root/.local/state/rust-miri-scanner/gir-rootcause.log"
NOTIFY="/root/astra-config/scripts/notify-email.sh"

exec >> "$LOG" 2>&1
echo "================================================================"
echo "[$(date -Is)] miri-gir-rootcause starting"

PROMPT='Investigate whether the 4 paused gtk-rs -sys Miri UB findings in /root/.local/state/rust-miri-scanner/pending-filings.jsonl (glib-sys, gobject-sys, gtk-sys, gdk-sys) share a single upstream codegen root cause in https://github.com/gtk-rs/gir.

Steps:
1. Read the 4 paused_upstream_gir entries in /root/.local/state/rust-miri-scanner/pending-filings.jsonl to see their exact Miri diagnostics and repros.
2. Clone https://github.com/gtk-rs/gir into a temp dir (cleanup on exit) and trace where it generates the offending Debug/union/struct code for -sys crates.
3. Search gtk-rs/gir issues and PRs (using OMA_GITHUB_TOKEN from /root/.local/state/oma-nightly/github.env via GitHub API, never echo token) for duplicates.
4. Decision:
   - If a single root cause in gtk-rs/gir is confirmed:
     a) If not already tracked upstream, file ONE clean upstream GitHub issue on gtk-rs/gir (citing the exact gir generator file/lines and the 4 affected -sys crates + minimal repro). (Only open a PR instead if you can build & pass cargo test cleanly on zaz-astra without breaking anything; otherwise file a clean root-cause issue.)
     b) Update all 4 entries in /root/.local/state/rust-miri-scanner/pending-filings.jsonl to status="superseded_upstream" and set "upstream_url" to the filed/existing gtk-rs/gir issue URL.
   - Else (if they do NOT share a single gir root cause):
     a) Flip all 4 entries in /root/.local/state/rust-miri-scanner/pending-filings.jsonl back to status="pending" so the 1/2h drip queue files them.
5. End with ONE terse line starting with: GIR_SUMMARY: <result>'

OUT="$(/usr/bin/python3 "$AGY_WARM" \
    --model gemini-4-neon-medium \
    --prompt "$PROMPT" \
    --fresh \
    --print-timeout 15m \
    --wall-timeout 1000 2>&1 || true)"
printf '%s\n' "$OUT"

SUMMARY="$(printf '%s\n' "$OUT" | grep -E '^GIR_SUMMARY:' | tail -n1 || true)"
if [[ -z "$SUMMARY" ]]; then
    SUMMARY="GIR_SUMMARY: finished (check /root/.local/state/rust-miri-scanner/gir-rootcause.log)"
fi
printf '%s\n' "$SUMMARY" | "$NOTIFY" "Miri gir root-cause" || true
echo "[$(date -Is)] miri-gir-rootcause finished: $SUMMARY"
