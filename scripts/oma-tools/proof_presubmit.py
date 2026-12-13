#!/usr/bin/env python3
"""Bind Left to Solve acceptance to the exact Lean proof bytes being pushed."""

from __future__ import annotations

import argparse
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import uuid

PROOF = re.compile(r"proofs/([A-Za-z0-9_.-]+)\.lean")
MARKER = "# Managed by astra OMA proof presubmit"
BRANCH = "refs/heads/oma/"
# This proof exercises shared statement staging with a small Mathlib import.
WARMUP_PROOF = "proofs/mo-104833.lean"
WARMUP_FALLBACK_PROOF = "proofs/OeisA158110.a_0.lean"
WARMUP_MARKER = Path("/tmp/oma_mathlib_warm")


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True, timeout=25).strip("\n")


def worktree_hash(repo: Path, path: str) -> str:
    file = repo / path
    if not stat.S_ISREG(file.lstat().st_mode):
        raise ValueError(f"{path} must be a regular Lean file")
    return git(repo, "hash-object", "--path", path, "--", path)


def base_of(repo: Path, commit: str) -> str:
    return git(repo, "merge-base", commit, "refs/remotes/upstream/main")


def proof_paths(repo: Path, base: str, commit: str) -> list[str]:
    diff = git(repo, "diff", "--no-renames", "--name-status", "-z", base, commit)
    records = diff.rstrip("\0").split("\0")
    if not diff or len(records) % 2:
        raise ValueError("Submission has no proof changes or an unreadable diff")
    paths = []
    for operation, path in zip(records[::2], records[1::2]):
        if operation != "A" or not PROOF.fullmatch(path):
            raise ValueError(f"Submission may only add proof files: {operation} {path}")
        tree_entry = git(repo, "ls-tree", commit, "--", path)
        if not tree_entry.startswith("100644 blob "):
            raise ValueError(f"{path} must be committed as an ordinary Lean file")
        paths.append(path)
    return paths


def atomic_store(path: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        name = Path(temp.name)
        try:
            temp.write(data)
            temp.close()
            name.replace(path)
        finally:
            name.unlink(missing_ok=True)


def require_stable(repo: Path, head: str, path: str, blob: str) -> None:
    if head != git(repo, "rev-parse", "HEAD") or blob != worktree_hash(repo, path):
        raise ValueError(f"{path} or its checkout changed during verification")
    if subprocess.run(["git", "diff", "--quiet", "HEAD", "--"], cwd=repo, timeout=25).returncode:
        raise ValueError("Tracked files changed after checkout. Use a clean worktree for proof checks.")


class CheckerTimeout(TimeoutError):
    pass


def timing_path(repo: Path) -> Path:
    return Path(git(repo, "rev-parse", "--path-format=absolute", "--git-path", "oma-run-timing.jsonl"))


def boot_id() -> str:
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def require_scout_clearance(git_dir: Path, base: str, path: str) -> None:
    try:
        active = json.loads((git_dir / "oma-active-scout.json").read_text())
    except FileNotFoundError:
        return
    if active["boot"] != boot_id() or time.time() - active["at"] > 3 * 3600:
        return
    try:
        state = json.loads((git_dir / "oma-nightly-scout.json").read_text())
    except FileNotFoundError:
        state = {}
    target = Path(path).stem
    if (state.get("run_id") != active["run_id"] or state.get("base") != base
            or target not in state.get("cleared", [])):
        raise ValueError(
            f"{target} has no scout clearance for this run; use nightly_scout.py --run-id "
            f"{active['run_id']} --prioritize {target} before starting a new check"
        )


def record_timing(path: Path, proof: str, event: str) -> None:
    try:
        with path.open("a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            stream.write(json.dumps({"proof": proof, "event": event, "at": time.time()}) + "\n")
            stream.flush()
    except OSError as exc:
        print(f"OMA timing: {exc}", file=sys.stderr)


def timing_summary(path: Path, run_id: str) -> dict:
    with path.open() as stream:
        fcntl.flock(stream, fcntl.LOCK_SH)
        start, *events = [json.loads(line) for line in stream]
    if start["run_id"] != run_id:
        raise ValueError("OMA timing belongs to an earlier run")
    checks = [row for row in events if row["event"] == "check"]
    accepted = [row for row in events if row["event"] == "accepted"]
    distinct = len({row["proof"] for row in checks})
    return {
        "run_id": run_id,
        "first_check_seconds": round(min(row["at"] for row in checks) - start["at"], 1) if checks else None,
        "first_accept_seconds": round(min(row["at"] for row in accepted) - start["at"], 1) if accepted else None,
        "checks": len(checks),
        "distinct_targets": distinct,
        "retries": len(checks) - distinct,
        "accepted": len({row["proof"] for row in accepted}),
    }


def opened_prs_since(repo: Path, started: float) -> list[str]:
    path = repo / ".oma" / "my_drafts" / "submission-events.jsonl"
    urls = set()
    try:
        with path.open() as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                    if row.get("status") == "opened" and datetime.fromisoformat(row["at"]).timestamp() >= started:
                        urls.add(row["url"])
                except (KeyError, TypeError, ValueError):
                    continue
    except FileNotFoundError:
        pass
    return sorted(urls)


def run_checker(repo: Path, path: str, verdict: Path, deadline: int | None) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["PATH"] = f"{Path.home() / '.elan' / 'bin'}:{env.get('PATH', '')}"
    command = [str(repo / "tools/check.sh"), path, str(verdict)]
    options = dict(cwd=repo, env=env, stdin=subprocess.DEVNULL,
                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if deadline is None:
        return subprocess.run(command, timeout=600, **options)

    # The VM has a system manager but no user D-Bus socket. Drop privileges in
    # the transient service and pass only the environment the checker needs.
    if os.geteuid() == 0:
        raise ValueError("Run the managed Lean checker as the VM user")
    unit = f"oma-proof-{uuid.uuid4().hex}.service"
    keep = ("HOME", "PATH", "OMA_FC", "OMA_FC_TEMPLATE", "OMA_FC_SHARED_SOURCES", "OMA_CHECK_GIT_SOURCE")
    variables = [f"--setenv={name}={env[name]}" for name in keep if name in env]
    runner = [
        "sudo", "-n", "systemd-run", "--system", "--wait", "--pipe", "--collect", "--service-type=exec",
        "--expand-environment=no",
        f"--unit={unit}", f"--uid={os.geteuid()}", f"--gid={os.getegid()}",
        f"--working-directory={repo}", f"--property=RuntimeMaxSec={deadline}s",
        "--property=TimeoutStopSec=5s", "--property=KillMode=control-group",
        "--property=NoNewPrivileges=yes", *variables, "--", *command,
    ]
    env["LC_ALL"] = "C"
    try:
        result = subprocess.run(runner, timeout=deadline + 25, **options)
    except (subprocess.TimeoutExpired, KeyboardInterrupt):
        try:
            subprocess.run(
                ["sudo", "-n", "systemctl", "--system", "stop", unit],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass  # RuntimeMaxSec still bounds the checker once the unit starts.
        raise
    # systemd-run returns 1 on a runtime timeout, distinct from its normal
    # checker result only in the unit summary it prints after the check exits.
    if result.returncode and re.search(r"(?m)^Finished with result: timeout\s*$", result.stdout):
        details = [line for line in result.stdout.splitlines()
                   if "check times:" in line or "Selective library staging fell back" in line]
        message = f"{path}: TIMEOUT ({deadline}s; checker cgroup stopped)"
        raise CheckerTimeout("\n".join([message, *details]))
    return result


def warmup(repo: Path) -> None:
    marker = WARMUP_MARKER
    checker_repo = Path(os.environ.get("OMA_FC") or repo / ".oma" / "formal-conjectures")
    base = git(repo, "rev-parse", "HEAD")
    catalog = json.loads((repo / "data" / "catalog.json").read_text())
    upstream = catalog["meta"]["upstreamCommit"]
    boot = boot_id()
    proof = WARMUP_PROOF if (repo / WARMUP_PROOF).is_file() else WARMUP_FALLBACK_PROOF
    key = {"boot": boot, "base": base, "upstream": upstream, "probe": proof}
    toolchain = checker_repo / "lean-toolchain"
    if marker.is_file() and toolchain.is_file() and (checker_repo / "OMAStatements").is_dir():
        if marker.read_text() == json.dumps({**key, "toolchain": toolchain.read_text()}):
            print("OMA_WARMUP cached")
            return
    marker.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix="oma-warmup-") as directory:
        verdict_path = Path(directory) / "verdict.json"
        result = run_checker(repo, proof, verdict_path, 180)
        for line in result.stdout.splitlines():
            if "check times:" in line:
                print(f"OMA_WARMUP {line}")
        verdict = json.loads(verdict_path.read_text()) if verdict_path.is_file() else {}
        if result.returncode or verdict.get("verdict") != "accepted" or verdict.get("file") != proof:
            raise ValueError(f"Warmup probe {proof} failed: {verdict.get('reason') or result.stdout[-400:]}")
        if not toolchain.is_file() or not (checker_repo / "OMAStatements").is_dir():
            raise ValueError("Warmup passed but the shared statement library is unavailable")
        atomic_store(marker, json.dumps({**key, "toolchain": toolchain.read_text()}).encode())
        print(f"OMA_WARMUP accepted {proof}")


def check_proof(
    repo: Path, base: str, path: str, expected: str | None = None, *, batch: bool = False,
    deadline: int | None = None,
) -> bool:
    if not PROOF.fullmatch(path):
        raise ValueError(f"Invalid proof path: {path}")
    head = git(repo, "rev-parse", "HEAD")
    if batch and head != base:
        raise ValueError("Batch proof checks must start on the upstream base")
    blob = worktree_hash(repo, path)
    if expected and blob != expected:
        raise ValueError(f"{path} differs from the outgoing commit")
    receipt_dir = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-path", "oma-presubmit"))
    receipt_dir.mkdir(mode=0o700, exist_ok=True)
    if (receipt_dir.parent / "oma-active-scout.json").exists() and re.search(r"\.R\d+\.H\d+(?:\.|$)", path):
        raise ValueError("Nightly runs only allow full problems")
    record = {"base": base, "path": path, "blob": blob}
    record_bytes = json.dumps(record, sort_keys=True).encode()
    key = hashlib.sha256(record_bytes).hexdigest()
    receipt = receipt_dir / key
    events = receipt_dir.parent / "oma-run-timing.jsonl"
    with (receipt_dir / "checker.lock").open("a") as checker_lock, (receipt_dir / f"{key[:2]}.lock").open("a") as proof_lock:
        fcntl.flock(checker_lock, fcntl.LOCK_SH if batch else fcntl.LOCK_EX)
        fcntl.flock(proof_lock, fcntl.LOCK_EX)
        require_stable(repo, head, path, blob)
        try:
            cached = json.loads(receipt.read_bytes()) == record
        except (FileNotFoundError, ValueError):
            cached = False
        if not cached:
            if batch:
                require_scout_clearance(receipt_dir.parent, base, path)
            with tempfile.TemporaryDirectory(prefix="check-", dir=receipt_dir) as directory:
                verdict_path = Path(directory) / "verdict.json"
                if deadline is None and not batch and os.environ.get("OMA_USE_CHECKER_CGROUP") == "1":
                    deadline = 600
                if batch and events.is_file():
                    record_timing(events, path, "check")
                result = run_checker(repo, path, verdict_path, deadline)
                verdict = json.loads(verdict_path.read_text()) if verdict_path.is_file() else {}
            if result.returncode or verdict.get("verdict") != "accepted" or verdict.get("file") != path:
                reason = verdict.get("reason") or "Upstream checker produced no valid acceptance"
                lines = (verdict.get("log") or result.stdout).splitlines()
                errors = [line for line in lines if "error:" in line][:15]
                details = "\n".join([*errors, *lines[-25:]])[:4500]
                raise ValueError(f"{path} did not pass the upstream Lean checker: {reason}\n{details}")
            require_stable(repo, head, path, blob)
            atomic_store(receipt, record_bytes)
            if batch and events.is_file():
                record_timing(events, path, "accepted")
        if batch:
            proof = (repo / path).read_bytes()
            copied_blob = subprocess.check_output(
                ["git", "hash-object", "--path", path, "--stdin"], cwd=repo, input=proof, timeout=25,
            ).decode().strip()
            if copied_blob != blob:
                raise ValueError(f"{path} changed before backing up the accepted proof")
            draft = repo / ".oma" / "my_drafts" / Path(path).name
            draft.parent.mkdir(parents=True, exist_ok=True)
            atomic_store(draft, proof)
    return not cached


def gate_commit(repo: Path, commit: str) -> None:
    if commit != git(repo, "rev-parse", "HEAD"):
        raise ValueError("Check out the outgoing proof commit before pushing")
    base = base_of(repo, commit)
    for path in proof_paths(repo, base, commit):
        check_proof(repo, base, path, git(repo, "rev-parse", f"{commit}:{path}"))


def gate_updates(repo: Path, updates: str) -> None:
    for row in updates.splitlines():
        local, outgoing, remote, _ = row.split()
        if local == "(delete)" or not remote.startswith(BRANCH):
            continue
        gate_commit(repo, outgoing)


def install_hook(repo: Path) -> None:
    hook = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-path", "hooks/pre-push"))
    git_dir = Path(git(repo, "rev-parse", "--absolute-git-dir"))
    if not hook.resolve().is_relative_to(git_dir.resolve()):
        raise ValueError(f"Repository uses an external hooks directory: {hook}")
    hook.parent.mkdir(parents=True, exist_ok=True)
    prior = hook.with_name("pre-push.before-oma")
    if hook.exists() and MARKER not in hook.read_text(errors="replace"):
        if prior.exists():
            raise ValueError(f"Cannot preserve a second existing pre-push hook at {prior}")
        os.link(hook, prior)
    script = (
        "#!/bin/sh\n" + MARKER + "\n"
        'set -eu\ninput=$(mktemp)\ntrap \'rm -f "$input"\' EXIT\ncat > "$input"\n'
        f"{shlex.quote(sys.executable)} {shlex.quote(str(Path(__file__).resolve()))} hook < \"$input\"\n"
        f"if [ -x {shlex.quote(str(prior))} ]; then "
        f"{shlex.quote(str(prior))} \"$@\" < \"$input\"; fi\n"
    )
    with tempfile.NamedTemporaryFile(mode="w", dir=hook.parent, delete=False) as temp:
        temp.write(script)
    os.chmod(temp.name, 0o755)
    os.replace(temp.name, hook)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--checker-timeout", type=int,
                        help="Run each Lean checker in a timed systemd cgroup")
    parser.add_argument("mode", choices=["check", "batch-check", "hook", "install", "warmup",
                                         "timing-start", "timing", "timing-finish", "wait-check"])
    parser.add_argument("ids", nargs="*")
    args = parser.parse_args()
    if args.checker_timeout is not None and (args.checker_timeout < 1 or args.mode not in ("batch-check", "check")):
        parser.error("--checker-timeout requires a positive number of seconds in a check mode")
    try:
        if args.mode == "install":
            install_hook(args.repo)
        elif args.mode == "warmup":
            warmup(args.repo)
        elif args.mode in ("timing-start", "timing", "timing-finish", "wait-check"):
            if len(args.ids) != 1:
                parser.error("timing commands require a run ID")
            events = timing_path(args.repo)
            marker = events.parent / "oma-active-scout.json"
            if args.mode == "wait-check":
                deadline = time.monotonic() + 300
                while time.monotonic() < deadline:
                    try:
                        if timing_summary(events, args.ids[0])["checks"]:
                            return 0
                    except json.JSONDecodeError:
                        pass  # A concurrent append can be partial.
                    time.sleep(.1)
                return 124
            if args.mode == "timing-start":
                start = {"run_id": args.ids[0], "at": time.time()}
                atomic_store(events, (json.dumps(start) + "\n").encode())
                active = {**start, "run_id": int(args.ids[0]), "boot": boot_id()}
                atomic_store(marker, json.dumps(active).encode())
            else:
                report = timing_summary(events, args.ids[0])
                if args.mode == "timing-finish":
                    with events.open() as stream:
                        started = json.loads(stream.readline())["at"]
                    report["opened_prs"] = opened_prs_since(args.repo, started)
                    marker.unlink(missing_ok=True)
                print(json.dumps(report))
        elif args.mode == "hook":
            gate_updates(args.repo, sys.stdin.read())
        elif args.ids:
            batch = args.mode == "batch-check"
            if batch and len(args.ids) != 1:
                parser.error("batch-check requires exactly one problem ID")
            base = base_of(args.repo, "HEAD")
            for pid in args.ids:
                ran_checker = check_proof(
                    args.repo, base, f"proofs/{pid}.lean", batch=batch, deadline=args.checker_timeout,
                )
        else:
            parser.error("check requires one or more problem IDs")
    except CheckerTimeout as error:
        print(error, file=sys.stderr)
        return 124
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"OMA proof presubmit blocked: {error}", file=sys.stderr)
        return 1
    if args.mode == "batch-check":
        receipt = "receipt ready" if ran_checker else "receipt reused"
        print(f"{args.ids[0]}: ACCEPTED ({receipt})")
    elif args.mode == "check":
        print("ACCEPTED: proof presubmit receipts recorded")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
