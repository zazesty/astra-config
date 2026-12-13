"""Share GitHub GraphQL backoff between OMA's host-side readers."""
import fcntl
from pathlib import Path
import time

DEADLINE = Path.home() / ".local/state/oma-nightly/graphql-until"


def remaining():
    try:
        return max(0, float(DEADLINE.read_text()) - time.time())
    except (OSError, ValueError):
        return 0


def pause(seconds):
    DEADLINE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with DEADLINE.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if seconds > remaining():
            stage = DEADLINE.with_suffix(".tmp")
            stage.write_text(str(time.time() + seconds))
            stage.replace(DEADLINE)
