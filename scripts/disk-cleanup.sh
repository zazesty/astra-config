#!/usr/bin/env bash
# Deterministic weekly cache cleanup (safe, idempotent, no LLM).
set -euo pipefail

echo "[$(date -Is)] disk-cleanup: start"

if command -v apt-get >/dev/null 2>&1; then
  apt-get clean || true
fi

if command -v journalctl >/dev/null 2>&1; then
  journalctl --vacuum-size=100M || true
fi

if command -v npm >/dev/null 2>&1; then
  npm cache clean --force >/dev/null 2>&1 || true
fi

PACK_DIR="/var/lib/oma-proof-history/main.git/objects/pack"
if [ -d "$PACK_DIR" ]; then
  find "$PACK_DIR" -maxdepth 1 -type f -name 'tmp_pack_*' -mtime +1 -delete || true
fi

echo "[$(date -Is)] disk-cleanup: done"
df -h / /mnt/HC_Volume_* 2>/dev/null || df -h /
