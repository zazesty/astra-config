"""Deprioritize recent starter lists that produced no accepted proof."""
import json
from pathlib import Path
import time


def recent_starters(directory):
    previous = set()
    cutoff = time.time() - 7 * 86400
    for path in directory.glob("*.log"):
        if path.stat().st_mtime < cutoff:
            continue
        starter = []
        with path.open(errors="replace") as stream:
            for line in stream:
                try:
                    if "] Nightly scout: {" in line:
                        starter = json.loads(line.split("] Nightly scout: ", 1)[1])["starter"]
                    elif line.startswith("OMA_TIMING ") and json.loads(line[11:])["accepted"] == 0:
                        previous.update(row["id"] for row in starter)
                except (KeyError, ValueError, TypeError):
                    starter = []
    return sorted(previous)


if __name__ == "__main__":
    print(json.dumps(recent_starters(Path.home() / ".local/state/oma-nightly")))
