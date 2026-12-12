#!/usr/bin/env python3
"""Read commit-pinned Left to Solve proof history from a local partial clone."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

UPSTREAM = "https://github.com/lefttosolve2/open-math-agents.git"
DEFAULT_MIRROR = Path("/var/lib/oma-proof-history/main.git")
OBJECT_ID = re.compile(r"[a-f0-9]{40}")
PROBLEM_ID = re.compile(r"[A-Za-z0-9_.-]+")


class ProofHistory:
    def __init__(self, path, refresh=True, cache_directory=None):
        self.path = Path(path)
        self.cache_directory = cache_directory
        self.path_histories = {}
        self.tip = None
        self.status = "missing"
        if not self.path.is_dir():
            return
        try:
            if self.git("rev-parse", "--is-shallow-repository").strip() != "false":
                self.status = "shallow"
                return
            if self.git("config", "--get", "remote.origin.url").strip() != UPSTREAM:
                self.status = "unexpected_remote"
                return
            if refresh:
                self.git("fetch", "--quiet", "--no-tags", "--no-auto-maintenance", "--filter=blob:none",
                         "--negotiation-tip=refs/heads/main", UPSTREAM,
                         "+refs/heads/main:refs/heads/main", network=True, timeout=150)
                try:
                    self.git("commit-graph", "write", "--reachable", "--changed-paths",
                             "--split=no-merge", timeout=30)
                except (OSError, subprocess.SubprocessError):
                    pass  # Existing index and tree history still support exact queries.
            self.tip = self.git("rev-parse", "--verify", "refs/heads/main^{commit}").strip()
            if not OBJECT_ID.fullmatch(self.tip):
                self.tip = None
            self.status = "ready" if self.tip else "missing_main"
        except (OSError, subprocess.SubprocessError):
            self.status = "refresh_failed"

    def git(self, *args, network=False, timeout=10):
        env = {
            **os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_TERMINAL_PROMPT": "0",
        }
        policy = ["-c", "protocol.allow=never"]
        if network:
            policy.extend(["-c", "protocol.https.allow=always", "-c", "credential.helper=",
                           "-c", "fetch.negotiationAlgorithm=skipping"])
        return subprocess.run(["git", *policy, "--git-dir", str(self.path), *args],
                              env=env, check=True, capture_output=True, text=True,
                              timeout=timeout).stdout

    def commits(self, path, limit=101):
        if not self.tip:
            return None
        key = (self.tip, path)
        if key in self.path_histories:
            return self.path_histories[key][:limit]
        cache_file = None
        if self.cache_directory is not None and limit == 101:
            digest = hashlib.sha256(f"{UPSTREAM}:{self.tip}:{path}".encode()).hexdigest()
            cache_file = self.cache_directory / f"history-{digest}"
            try:
                commits = json.loads(cache_file.read_text())
                if isinstance(commits, list) and len(commits) < limit and all(
                    isinstance(commit, str) and OBJECT_ID.fullmatch(commit) for commit in commits
                ):
                    self.path_histories[key] = commits
                    return commits
            except (OSError, ValueError):
                pass
        try:
            commits = self.git("log", "--format=%H", f"--max-count={limit}", self.tip, "--", path,
                               timeout=25).splitlines()
        except (OSError, subprocess.SubprocessError):
            return None
        if len(commits) < limit:
            self.path_histories[key] = commits
            if cache_file is not None:
                self.save_history(cache_file, commits)
        return commits

    @staticmethod
    def save_history(path, commits):
        staging = None
        try:
            path.parent.mkdir(mode=0o700, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
                staging = Path(file.name)
                json.dump(commits, file)
            staging.replace(path)
        except OSError:
            if staging is not None:
                staging.unlink(missing_ok=True)

    def contains(self, commit):
        if not self.tip or not OBJECT_ID.fullmatch(commit or ""):
            return False
        try:
            self.git("merge-base", "--is-ancestor", commit, self.tip)
            return True
        except (OSError, subprocess.SubprocessError):
            return False

    def path_object(self, path, commit=None):
        ref = self.tip if commit is None else commit
        if not ref or not OBJECT_ID.fullmatch(ref):
            return None
        try:
            entry = self.git("ls-tree", "--full-tree", ref, "--", path).strip()
        except (OSError, subprocess.SubprocessError):
            return None
        if not entry:
            return ""
        _, kind, oid = entry.split("\t", 1)[0].split()
        return oid if kind == "blob" and OBJECT_ID.fullmatch(oid) else None

    def path_exists(self, path, commit=None):
        oid = self.path_object(path, commit)
        return None if oid is None else bool(oid)

    def blob(self, commit, path):
        if not OBJECT_ID.fullmatch(commit or ""):
            return None
        try:
            return self.git("cat-file", "blob", f"{commit}:{path}")
        except (OSError, subprocess.SubprocessError):
            return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("problems", nargs="*", help="Problem IDs to inspect")
    parser.add_argument("--mirror", type=Path, default=DEFAULT_MIRROR)
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args()
    if any(not PROBLEM_ID.fullmatch(problem) for problem in args.problems):
        parser.error("Invalid problem ID")
    mirror = ProofHistory(args.mirror, refresh=args.refresh)
    proofs = {}
    for problem in args.problems:
        path = f"proofs/{problem}.lean"
        proofs[problem] = {"exists_on_main": mirror.path_exists(path), "commits": mirror.commits(path)}
    print(json.dumps({"status": mirror.status, "main": mirror.tip, "proofs": proofs}, indent=2))
    return 0 if mirror.tip else 1


if __name__ == "__main__":
    raise SystemExit(main())
