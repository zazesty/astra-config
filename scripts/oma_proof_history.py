#!/usr/bin/env python3
"""Read commit-pinned Left to Solve proof history from a local partial clone."""

import argparse
import fcntl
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
MAIN = "refs/heads/main"
REFRESH = "refs/oma/refresh"


class ProofHistory:
    def __init__(self, path, refresh=True, cache_directory=None, history_timeout=25):
        self.path = Path(path)
        self.cache_directory = cache_directory
        self.history_timeout = history_timeout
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
                with self.path.with_suffix(".lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.refresh_main()
            self.tip = self.git("rev-parse", "--verify", f"{MAIN}^{{commit}}").strip()
            if not OBJECT_ID.fullmatch(self.tip):
                self.tip = None
            self.status = "ready" if self.tip else "missing_main"
        except (OSError, ValueError, subprocess.SubprocessError):
            self.status = "refresh_failed"

    def index(self):
        if len(list((self.path / "objects/pack").glob("*.idx"))) > 1:
            self.git("multi-pack-index", "write", timeout=30)
        self.git("commit-graph", "write", "--reachable", "--changed-paths", "--split", timeout=75)
        self.git("commit-graph", "verify", "--shallow", timeout=20)

    def refresh_main(self):
        before = self.git("rev-parse", "--verify", f"{MAIN}^{{commit}}").strip()
        self.git("fetch", "--ipv4", "--quiet", "--no-tags", "--no-auto-maintenance", "--filter=blob:none",
                 f"--negotiation-tip={MAIN}", UPSTREAM, f"+{MAIN}:{REFRESH}", network=True, timeout=150)
        incoming = self.git("rev-parse", "--verify", f"{REFRESH}^{{commit}}").strip()
        if incoming != before or not (self.path / "objects/info/commit-graphs/commit-graph-chain").is_file():
            self.index()
        if not self.git("ls-tree", "--full-tree", incoming, "--", "tools/check.sh").strip():
            raise ValueError("Refreshed proof history is missing the upstream checker tree entry")
        self.git("update-ref", MAIN, incoming, before)

    @staticmethod
    def command(args, network=False, timeout=10):
        env = {
            **os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_TERMINAL_PROMPT": "0",
        }
        policy = ["-c", "protocol.allow=never"]
        if network:
            policy.extend(["-c", "protocol.https.allow=always", "-c", "credential.helper=",
                           "-c", "fetch.negotiationAlgorithm=skipping"])
        return subprocess.run(["git", *policy, *args],
                              env=env, check=True, capture_output=True, text=True,
                              timeout=timeout).stdout

    def git(self, *args, network=False, timeout=10):
        return self.command(["--git-dir", str(self.path), *args], network, timeout)

    def commits(self, path, limit=101):
        if not self.tip:
            return None
        key = (self.tip, path)
        if key in self.path_histories:
            return self.path_histories[key][:limit]
        cache_file = None
        if self.cache_directory is not None and limit == 101:
            cache_file = self.cache_path(path)
            commits = self.cached_history(cache_file, path, limit)
            if commits is not None:
                self.path_histories[key] = commits
                return commits
        try:
            commits = self.git("log", "--format=%H", f"--max-count={limit}", self.tip, "--", path,
                               timeout=self.history_timeout).splitlines()
        except (OSError, subprocess.SubprocessError):
            return None
        if len(commits) < limit:
            self.path_histories[key] = commits
            if cache_file is not None:
                self.save_history(cache_file, {"tip": self.tip, "commits": commits})
        return commits

    def cache_path(self, path):
        digest = hashlib.sha256(f"{UPSTREAM}:{path}".encode()).hexdigest()
        return self.cache_directory / f"path-history-{digest}"

    def cached_history(self, cache_file, path, limit):
        def complete(commits):
            return isinstance(commits, list) and len(commits) < limit and all(
                isinstance(commit, str) and OBJECT_ID.fullmatch(commit) for commit in commits)

        try:
            cached = json.loads(cache_file.read_text())
            tip, commits = cached["tip"], cached["commits"]
            if complete(commits) and isinstance(tip, str) and OBJECT_ID.fullmatch(tip):
                if tip == self.tip:
                    return commits
                # Reuse complete history only across an unchanged, fast-forwarded path.
                if self.contains(tip) and not self.git("log", "--full-history", "-1", "--format=%H",
                                                       f"{tip}..{self.tip}", "--", path, timeout=8).strip():
                    self.save_history(cache_file, {"tip": self.tip, "commits": commits})
                    return commits
        except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
            pass

        digest = hashlib.sha256(f"{UPSTREAM}:{self.tip}:{path}".encode()).hexdigest()
        try:
            commits = json.loads((self.cache_directory / f"history-{digest}").read_text())
            if complete(commits):
                self.save_history(cache_file, {"tip": self.tip, "commits": commits})
                return commits
        except (OSError, ValueError):
            pass
        return None

    @staticmethod
    def save_history(path, entry):
        staging = None
        try:
            path.parent.mkdir(mode=0o700, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
                staging = Path(file.name)
                json.dump(entry, file)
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


def maintain(path):
    if path.exists():
        return ProofHistory(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not path.exists():
            with tempfile.TemporaryDirectory(prefix="bootstrap-", dir=path.parent) as directory:
                stage = Path(directory) / path.name
                ProofHistory.command(["clone", "--ipv4", "--quiet", "--bare", "--no-tags",
                                      "--single-branch", "--branch", "main", "--filter=blob:none",
                                      UPSTREAM, str(stage)], network=True, timeout=1200)
                mirror = ProofHistory(stage, refresh=False)
                if not mirror.tip or not mirror.path_exists("tools/check.sh"):
                    raise RuntimeError("The staged mirror did not contain upstream main and its checker")
                mirror.index()
                stage.rename(path)
            return ProofHistory(path, refresh=False)
    return ProofHistory(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("problems", nargs="*", help="Problem IDs to inspect")
    parser.add_argument("--mirror", type=Path, default=DEFAULT_MIRROR)
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--maintain", action="store_true", help="bootstrap or refresh the checked mirror")
    parser.add_argument("--cache-directory", type=Path, help="store complete path histories for later reviews")
    parser.add_argument("--history-timeout", type=int, default=25, help="seconds per exact path-history walk")
    args = parser.parse_args()
    if any(not PROBLEM_ID.fullmatch(problem) for problem in args.problems):
        parser.error("Invalid problem ID")
    if args.history_timeout < 1:
        parser.error("--history-timeout must be positive")
    mirror = (maintain(args.mirror) if args.maintain else
              ProofHistory(args.mirror, refresh=args.refresh, cache_directory=args.cache_directory,
                           history_timeout=args.history_timeout))
    proofs = {}
    for problem in args.problems:
        path = f"proofs/{problem}.lean"
        proofs[problem] = {"exists_on_main": mirror.path_exists(path), "commits": mirror.commits(path)}
    print(json.dumps({"status": mirror.status, "main": mirror.tip, "proofs": proofs}, indent=2))
    return 0 if mirror.tip and all(row["commits"] is not None for row in proofs.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
