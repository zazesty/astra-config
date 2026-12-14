#!/bin/bash
set -eu
umask 077
: "${OMA_EVAL_ONESHOT_UNIT:?}" "${INVOCATION_ID:?}"
evaluator=/root/astra-config/scripts/oma-eval.py
finish() {
    local status=$?
    trap - EXIT
    if ((status == 0)); then export SERVICE_RESULT=success; else export SERVICE_RESULT=exit-code; fi
    /usr/bin/python3 "$evaluator" --notify-completion || echo "Photon callback failed. ExecStopPost will retry." >&2
    exit "$status"
}
trap finish EXIT
/usr/bin/python3 -u "$evaluator" --adaptive-batch --report-limit "$1" --seconds 5760
