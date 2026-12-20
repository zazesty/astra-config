#!/usr/bin/env bash
# Apply or check the system timers listed in systemd/timer-policy.conf.
set -euo pipefail

REPO="${2:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
UNIT_DIR="${ASTRA_SYSTEM_UNIT_DIR:-/etc/systemd/system}"
MODE="${1:-}"

case "$MODE" in
  apply|check) ;;
  *) echo "usage: system-timer-policy.sh apply|check [repo]" >&2; exit 2 ;;
esac

declare -A states=()
timers=()
while read -r timer state extra; do
  [[ -z "$timer" || "$timer" == \#* ]] && continue
  if [[ ! "$timer" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.@-]*\.timer$ || -n "$extra" ||
        ( "$state" != enabled && "$state" != disabled && "$state" != retired ) ||
        -v 'states[$timer]' ]]; then
    echo "invalid or duplicate timer policy: $timer $state $extra" >&2
    exit 2
  fi
  states["$timer"]="$state"
  timers+=("$timer")
done < "$REPO/systemd/timer-policy.conf"

stop_timer() {
  # Stop before disabling, since disable may remove the link and unload the timer.
  local timer="$1" active
  active="$(systemctl show --property=ActiveState --value "$timer")"
  case "$active" in
    inactive|failed) ;;
    *) systemctl stop "$timer" ;;
  esac
}

if [[ "$MODE" == apply ]]; then
  # Validate every path before making any changes.
  for timer in "${timers[@]}"; do
    live="$UNIT_DIR/$timer"
    source="$REPO/systemd/$timer"
    if [[ -e "$live" || -L "$live" ]]; then
      if [[ ! -L "$live" || "$(readlink -f -- "$live")" != "$(realpath -m -- "$source")" ]]; then
        echo "timer policy: refusing to replace unexpected unit path $live" >&2
        exit 1
      fi
    fi
    if [[ "${states[$timer]}" != retired && ! -f "$source" ]]; then
      echo "timer policy: missing unit source $source" >&2
      exit 1
    fi
  done

  for timer in "${timers[@]}"; do
    live="$UNIT_DIR/$timer"
    source="$REPO/systemd/$timer"
    case "${states[$timer]}" in
      enabled) ln -sfnT -- "$source" "$live" ;;
      disabled)
        stop_timer "$timer"
        ln -sfnT -- "$source" "$live"
        systemctl disable "$timer"
        # Disabling a linked unit can remove its installation symlink too.
        ln -sfnT -- "$source" "$live"
        ;;
      retired)
        if [[ -L "$live" ]]; then
          stop_timer "$timer"
          systemctl disable "$timer"
          rm -f -- "$live"
        fi
        ;;
    esac
  done
  systemctl daemon-reload
  for timer in "${timers[@]}"; do
    if [[ "${states[$timer]}" == enabled ]]; then
      systemctl enable --now "$timer"
    elif systemctl is-failed --quiet "$timer"; then
      systemctl reset-failed "$timer"
    fi
  done
  exit 0
fi

for timer in "${timers[@]}"; do
  live="$UNIT_DIR/$timer"
  source="$REPO/systemd/$timer"
  state="${states[$timer]}"
  if [[ "$state" == retired ]]; then
    loaded="$(systemctl show --property=LoadState --value "$timer")"
    if [[ -e "$live" || -L "$live" || "$loaded" != not-found ]]; then
      echo "timer policy: $timer is installed (expected retired)"
    fi
    continue
  fi
  if [[ ! -f "$source" ]]; then
    echo "timer policy: $timer repo unit is missing"
  elif [[ ! -e "$live" && ! -L "$live" ]]; then
    echo "timer policy: $timer is missing (expected installed and $state)"
  elif [[ ! -L "$live" || "$(readlink -f -- "$live")" != "$(readlink -f -- "$source")" ]]; then
    echo "timer policy: $timer has a wrong unit path (expected $source)"
  fi

  enablement="$(systemctl show --property=UnitFileState --value "$timer")"
  active="$(systemctl show --property=ActiveState --value "$timer")"
  case "$state:$enablement" in
    enabled:enabled|disabled:disabled|disabled:linked) ;;
    *) echo "timer policy: $timer is ${enablement:-not installed} (expected $state)" ;;
  esac
  if [[ "$state" == disabled && "$active" != inactive ]]; then
    echo "timer policy: $timer is $active (expected inactive)"
  fi
done
