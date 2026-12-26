#!/usr/bin/env python3
"""agy-warm-turn.py — Run an agy print turn with warm --conversation reuse.

Maintains a per-phase conversation state file so consecutive turns on the same
model reuse --conversation <id> (preserving KV/prompt cache) while keeping a
static leading prefix on cold starts and falling back cleanly if resume fails.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

AGY_WRAPPER = "/root/astra-config/scripts/agy-wrapper.sh"


def load_state(path: Path | None, model: str, max_age_s: int, max_uses: int) -> tuple[str | None, int, int, int]:
    if path is None or not path.is_file():
        return None, 0, 0, 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None, 0, 0, 0
    if data.get("model") != model:
        return None, 0, 0, 0
    conv_id = data.get("conversation_id")
    updated = float(data.get("updated_epoch", 0))
    uses = int(data.get("uses", 0))
    prev_in = int(data.get("cum_input_tokens", 0))
    prev_cache = int(data.get("cum_cache_read_tokens", 0))
    if not conv_id:
        return None, 0, 0, 0
    if max_age_s > 0 and (time.time() - updated) > max_age_s:
        return None, 0, 0, 0
    if max_uses > 0 and uses >= max_uses:
        return None, 0, 0, 0
    return str(conv_id), uses, prev_in, prev_cache


def save_state(
    path: Path | None,
    model: str,
    conv_id: str,
    uses: int,
    cum_in: int = 0,
    cum_cache: int = 0,
) -> None:
    if path is None or not conv_id:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    payload = {
        "conversation_id": conv_id,
        "model": model,
        "updated_epoch": int(time.time()),
        "uses": uses,
        "cum_input_tokens": cum_in,
        "cum_cache_read_tokens": cum_cache,
    }
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def parse_agy_json(stdout: str) -> dict | None:
    # agy --output-format json prints a single JSON object, possibly after stray lines.
    text = stdout.strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                continue
    return None


def invoke_agy(
    prompt: str,
    model: str,
    print_timeout: str,
    wall_timeout: int,
    conv_id: str | None,
) -> tuple[int, dict | None, str, str]:
    cmd = [
        AGY_WRAPPER,
        "-p",
        prompt,
        "--model",
        model,
        "--print-timeout",
        print_timeout,
        "--output-format",
        "json",
    ]
    if conv_id:
        cmd.extend(["--conversation", conv_id])
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=wall_timeout if wall_timeout > 0 else None,
        )
        parsed = parse_agy_json(proc.stdout)
        return proc.returncode, parsed, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return 124, parse_agy_json(out), out, err


def main() -> int:
    ap = argparse.ArgumentParser(description="Warm-session wrapper around agy -p --output-format json")
    ap.add_argument("--model", required=True)
    ap.add_argument("--static-prefix", default="", help="Static leading instructions (sent on cold start)")
    ap.add_argument("--static-prefix-file", default="", help="File containing static leading instructions")
    ap.add_argument("--prompt", default="", help="Dynamic task prompt for this turn")
    ap.add_argument("--prompt-file", default="", help="File containing dynamic task prompt")
    ap.add_argument("--state-file", default="", help="Path to JSON state file for conversation_id reuse")
    ap.add_argument(
        "--max-age-s",
        type=int,
        default=240,
        help="Max age in seconds to reuse conversation_id (default 240s, strictly inside ~4-5m KV cache TTL)",
    )
    ap.add_argument("--max-uses", type=int, default=6, help="Max turns per conversation before rotating")
    ap.add_argument("--print-timeout", default="23m")
    ap.add_argument("--wall-timeout", type=int, default=1500)
    ap.add_argument("--fresh", action="store_true", help="Ignore any saved conversation_id and start fresh")
    args = ap.parse_args()

    static_prefix = args.static_prefix
    if args.static_prefix_file:
        static_prefix = Path(args.static_prefix_file).read_text(encoding="utf-8")

    dynamic_prompt = args.prompt
    if args.prompt_file:
        dynamic_prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    if not dynamic_prompt:
        dynamic_prompt = sys.stdin.read()

    state_path = Path(args.state_file) if args.state_file else None
    conv_id, prev_uses, prev_in, prev_cache = (None, 0, 0, 0)
    if not args.fresh:
        conv_id, prev_uses, prev_in, prev_cache = load_state(state_path, args.model, args.max_age_s, args.max_uses)

    reused = bool(conv_id)
    if reused:
        full_prompt = dynamic_prompt
    else:
        full_prompt = f"{static_prefix.rstrip()}\n\n{dynamic_prompt.lstrip()}" if static_prefix else dynamic_prompt

    t0 = time.monotonic()
    rc, parsed, raw_out, raw_err = invoke_agy(
        prompt=full_prompt,
        model=args.model,
        print_timeout=args.print_timeout,
        wall_timeout=args.wall_timeout,
        conv_id=conv_id,
    )

    # Self-heal: if resuming a prior conversation failed, retry once cold with full static prefix.
    if reused and (rc != 0 or not parsed or parsed.get("status") != "SUCCESS"):
        print(
            f"[agy-warm] resume failed (conv={conv_id} rc={rc}); retrying fresh with static prefix",
            file=sys.stderr,
        )
        reused = False
        prev_uses = 0
        prev_in = 0
        prev_cache = 0
        t0 = time.monotonic()
        cold_prompt = f"{static_prefix.rstrip()}\n\n{dynamic_prompt.lstrip()}" if static_prefix else dynamic_prompt
        rc, parsed, raw_out, raw_err = invoke_agy(
            prompt=cold_prompt,
            model=args.model,
            print_timeout=args.print_timeout,
            wall_timeout=args.wall_timeout,
            conv_id=None,
        )

    wall_s = time.monotonic() - t0
    if parsed:
        new_conv = str(parsed.get("conversation_id") or conv_id or "")
        status = str(parsed.get("status") or "UNKNOWN")
        usage = parsed.get("usage") or {}
        cum_in = int(usage.get("input_tokens", 0) or 0)
        cum_cache = int(usage.get("cache_read_tokens", 0) or 0)
        turn_in = max(0, cum_in - prev_in) if reused else cum_in
        turn_cache = max(0, cum_cache - prev_cache) if reused else cum_cache
        print(
            f"[agy-warm] model={args.model} conv={new_conv} reused={'yes' if reused else 'no'} "
            f"uses={prev_uses + 1} wall={wall_s:.1f}s turn_in={turn_in} turn_cache={turn_cache} "
            f"cum_in={cum_in} cum_cache={cum_cache} status={status}",
            file=sys.stderr,
        )
        if rc == 0 and status == "SUCCESS" and new_conv:
            save_state(state_path, args.model, new_conv, prev_uses + 1, cum_in, cum_cache)
        response = parsed.get("response", "")
        if response:
            sys.stdout.write(response)
            if not response.endswith("\n"):
                sys.stdout.write("\n")
        return rc

    if raw_out:
        sys.stdout.write(raw_out)
    if raw_err:
        sys.stderr.write(raw_err)
    return rc if rc != 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
