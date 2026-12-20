#!/usr/bin/env bash
# Bounded safe publisher for weekly Kaizen MCP doc + description-only syncs.
# Allows ONLY README.md and/or strictly description-string-only edits to src/panel.ts.
# Never touches MCP_PATH / rotate-url.sh. Auto-reverts on any gate or verification failure.
set -euo pipefail

REPO="${1:-/root/grok-mcp}"
DRY_RUN="${KAIZEN_MCP_DRY_RUN:-0}"

cd "$REPO"

status="$(git status --porcelain)"
if [[ -z "$status" ]]; then
  echo "kaizen-mcp-desc-ship: clean (nothing to ship)"
  exit 0
fi

# 1. File allowlist: ONLY README.md and/or src/panel.ts may be dirty/untracked.
panel_dirty=0
readme_dirty=0
while IFS= read -r line; do
  [[ -z "$line" ]] && continue
  code="${line:0:2}"
  path="${line:3}"
  if [[ "$code" == "??" ]]; then
    echo "kaizen-mcp-desc-ship: FAIL — untracked file present: $path" >&2
    exit 1
  fi
  case "$path" in
    README.md) readme_dirty=1 ;;
    src/panel.ts) panel_dirty=1 ;;
    *)
      echo "kaizen-mcp-desc-ship: FAIL — disallowed dirty file: $path" >&2
      exit 1
      ;;
  esac
done <<< "$status"

# 2. If src/panel.ts changed, enforce strict description-string-only diff shape.
if [[ "$panel_dirty" -eq 1 ]]; then
  if ! git diff -U0 -- src/panel.ts | python3 -c '
import re, sys

ALLOWED = re.compile(
    r"^\s*(?:description:\s*|\.describe\(\s*)?"
    r"(?:\"(?:[^\"\\]|\\.)*\"|'\''(?:[^'\''\\]|\\.)*'\'')"
    r"\s*(?:\+|,|\),?|\);?)?\s*$"
)
bad = []
for raw in sys.stdin:
    line = raw.rstrip("\r\n")
    if not line or line.startswith(("diff ", "index ", "--- ", "+++ ", "@@ ")):
        continue
    if line[0] in ("+", "-"):
        body = line[1:]
        if not ALLOWED.match(body):
            bad.append(line)
if bad:
    print("kaizen-mcp-desc-ship: FAIL — non-description diff in src/panel.ts:", file=sys.stderr)
    for b in bad[:10]:
        print("  " + b, file=sys.stderr)
    sys.exit(1)
'; then
    exit 1
  fi
fi

if [[ "$DRY_RUN" == "1" ]]; then
  echo "kaizen-mcp-desc-ship: dry-run gate OK (readme=$readme_dirty panel=$panel_dirty)"
  exit 0
fi

revert_on_fail() {
  echo "kaizen-mcp-desc-ship: rolling back grok-mcp changes after failure" >&2
  git reset --hard HEAD >/dev/null 2>&1 || true
  if [[ "$panel_dirty" -eq 1 ]]; then
    npm run build >/dev/null 2>&1 && cp src/kalshi-series.json build/ 2>/dev/null || true
    systemctl restart grok-mcp.service 2>/dev/null || true
  fi
}

# 3. Build + unit tests before commit.
if ! (npm run build && cp src/kalshi-series.json build/ && npm test); then
  revert_on_fail
  exit 1
fi

# 4. Commit only allowed files.
files=()
[[ "$readme_dirty" -eq 1 ]] && files+=(README.md)
[[ "$panel_dirty" -eq 1 ]] && files+=(src/panel.ts)
git add "${files[@]}"
if [[ "$panel_dirty" -eq 1 && "$readme_dirty" -eq 1 ]]; then
  msg="docs(kaizen): reconcile MCP README and ask_panel descriptions"
elif [[ "$panel_dirty" -eq 1 ]]; then
  msg="docs(kaizen): reconcile ask_panel description strings"
else
  msg="docs(kaizen): reconcile MCP routing README"
fi
git commit -m "$msg"

# 5. Restart service if src/panel.ts changed (verify-live checks restart > commit).
if [[ "$panel_dirty" -eq 1 ]]; then
  if ! systemctl restart grok-mcp.service; then
    git reset --hard HEAD~1 >/dev/null 2>&1 || true
    revert_on_fail
    exit 1
  fi
fi

# 6. Live verification + push.
if ! bash scripts/push-verified.sh; then
  git reset --hard HEAD~1 >/dev/null 2>&1 || true
  revert_on_fail
  exit 1
fi

echo "kaizen-mcp-desc-ship: shipped OK (readme=$readme_dirty panel=$panel_dirty)"
