"""Enforce the first Lean attempt deadline independently of the solver."""
import os
import signal
import subprocess
import sys
import time


def stop_group(process):
    try:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def supervise(command, observer, seconds=300):
    deadline = time.monotonic() + seconds
    with subprocess.Popen(command, start_new_session=True) as solver:
        try:
            with subprocess.Popen(observer, stdin=subprocess.DEVNULL, start_new_session=True) as watch:
                try:
                    while time.monotonic() < deadline:
                        status = watch.poll()
                        if status == 0:
                            print("OMA_FIRST_CHECK confirmed", flush=True)
                            return solver.wait()
                        if status is not None or solver.poll() is not None:
                            break
                        time.sleep(min(.1, max(0, deadline - time.monotonic())))
                    print("OMA_ABORT no confirmed full-problem check within deadline", flush=True)
                    return 124
                finally:
                    if watch.poll() is None:
                        stop_group(watch)
        finally:
            if solver.poll() is None:
                stop_group(solver)


if __name__ == "__main__":
    vm, run_id, *command = sys.argv[1:]
    observer = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", vm,
                "cd ~/open-math-agents && python3 ~/.local/share/astra-oma/proof_presubmit.py "
                f"wait-check {int(run_id)}"]
    sys.exit(supervise(command, observer))
