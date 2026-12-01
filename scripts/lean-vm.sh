#!/usr/bin/env bash
set -euo pipefail

SP_ENV="${AZURE_SP_ENV:-/root/.local/state/astra/azure-sp.env}"
RG="${AZURE_LEAN_RG:-rg-lean-dev}"
VM="${AZURE_LEAN_VM:-lean-dev}"
TTL_UNIT="lean-vm-ttl"

usage() {
  cat <<'EOF'
Usage: lean-vm <command> [args]

Commands:
  start [--ttl <dur>]   Start lean-dev VM (optional systemd auto-deallocate TTL, e.g. 6h, 90m)
  stop | deallocate     Deallocate lean-dev VM ($0 compute billing) and cancel any TTL timer
  status                Show Azure power state, TTL timer, and Tailscale status
  ssh [cmd...]          SSH into zavdi@lean-dev over Tailscale
EOF
}

ensure_az_login() {
  if [ ! -f "$SP_ENV" ]; then
    echo "Missing Service Principal env file: $SP_ENV" >&2
    exit 1
  fi
  set -a
  # shellcheck disable=SC1090
  source "$SP_ENV"
  set +a
  if ! az account show --query id -o tsv 2>/dev/null | grep -qx "$AZURE_SUBSCRIPTION_ID"; then
    az login --service-principal \
      -u "$AZURE_CLIENT_ID" \
      -p "$AZURE_CLIENT_SECRET" \
      --tenant "$AZURE_TENANT_ID" \
      --only-show-errors >/dev/null
    az account set --subscription "$AZURE_SUBSCRIPTION_ID"
  fi
}

cancel_ttl() {
  systemctl stop "${TTL_UNIT}.timer" 2>/dev/null || true
  systemctl reset-failed "${TTL_UNIT}.timer" "${TTL_UNIT}.service" 2>/dev/null || true
}

cmd="${1:-}"
shift || true

case "$cmd" in
  start)
    ttl=""
    while [ $# -gt 0 ]; do
      case "$1" in
        --ttl)
          ttl="${2:-}"
          shift 2
          ;;
        *)
          echo "Unknown option: $1" >&2
          usage >&2
          exit 1
          ;;
      esac
    done

    ensure_az_login
    echo "Starting ${RG}/${VM}..."
    az vm start -g "$RG" -n "$VM" --only-show-errors

    if [ -n "$ttl" ]; then
      cancel_ttl
      systemd-run --quiet \
        --unit="$TTL_UNIT" \
        --description="Auto-deallocate Azure ${VM} after ${ttl}" \
        --on-active="$ttl" \
        /usr/local/bin/lean-vm stop
      echo "Scheduled auto-deallocate in ${ttl} (${TTL_UNIT}.timer)."
    fi

    echo "Waiting for Tailscale peer '${VM}'..."
    for _ in $(seq 1 24); do
      if tailscale status 2>/dev/null | grep -E "\b${VM}\b" | grep -vq "offline"; then
        tailscale status | grep -E "\b${VM}\b"
        exit 0
      fi
      sleep 5
    done
    echo "VM started, but Tailscale peer '${VM}' is still coming online. Check: lean-vm status"
    ;;

  stop|deallocate)
    cancel_ttl
    ensure_az_login
    echo "Deallocating ${RG}/${VM}..."
    az vm deallocate -g "$RG" -n "$VM" --only-show-errors
    echo "Deallocated (${VM} compute billing stopped)."
    ;;

  status)
    ensure_az_login
    state=$(az vm get-instance-view -g "$RG" -n "$VM" \
      --query "instanceView.statuses[?starts_with(code, 'PowerState/')].displayStatus | [0]" \
      -o tsv --only-show-errors)
    echo "Azure power state: ${state:-unknown}"
    if systemctl is-active --quiet "${TTL_UNIT}.timer" 2>/dev/null; then
      next_el=$(systemctl show "${TTL_UNIT}.timer" -p NextElapseUSecRealtime --value)
      echo "TTL auto-deallocate: active (${next_el})"
    else
      echo "TTL auto-deallocate: none"
    fi
    ts_line=$(tailscale status 2>/dev/null | grep -E "\b${VM}\b" || true)
    echo "Tailscale: ${ts_line:-not registered}"
    ;;

  ssh)
    exec ssh lean-dev "$@"
    ;;

  -h|--help|"")
    usage
    ;;

  *)
    echo "Unknown command: $cmd" >&2
    usage >&2
    exit 1
    ;;
esac
