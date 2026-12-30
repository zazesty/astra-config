#!/usr/bin/env python3
"""archive-agent-logs.py — Non-destructive exporter, secret scrubber, and eval-candidate
miner for local CLI agent logs (Antigravity, Codex, Grok Build).

Outputs to /mnt/HC_Volume_107938454/agent-logs/ by default (mode 0700 dirs, 0600 files).
Intentionally excludes Hermes state.db to keep personal finance data isolated.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import urllib.parse
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_OUT = Path("/mnt/HC_Volume_107938454/agent-logs")
KNOWN_REPOS = [Path("/root/grok-mcp"), Path("/root/astra-config"), Path("/root/zavdi-site")]

SCRUB_PATTERNS = [
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (re.compile(r"\bsk-or-v1-[A-Za-z0-9_-]{16,}\b"), "sk-or-REDACTED"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_-]{16,}\b"), "sk-ant-REDACTED"),
    (re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{20,}\b"), "sk-REDACTED"),
    (re.compile(r"\bxai-[A-Za-z0-9_-]{16,}\b"), "xai-REDACTED"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{25,}\b"), "AIza-REDACTED"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"), "gh-REDACTED"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "github_pat-REDACTED"),
    (re.compile(r"\bre_[A-Za-z0-9_]{20,}\b"), "re-REDACTED"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AKIA-REDACTED"),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{10,}\b"),
        "JWT-REDACTED",
    ),
    (re.compile(r"(?i)(authorization\s*:\s*bearer\s+)\S+"), r"\1REDACTED"),
    (
        re.compile(
            r"""(?i)((?:api[_-]?key|secret|token|password|passwd|webhook_secret|mcp_path)\s*[:=]\s*["']?)([^\s"',;}{]{8,})(["']?)"""
        ),
        r"\1REDACTED\3",
    ),
    (re.compile(r"/mcp/[A-Za-z0-9_-]{12,}"), "/mcp/REDACTED"),
    (
        re.compile(r"https://[a-z0-9.-]+\.ts\.net/[A-Za-z0-9_./-]{12,}"),
        "https://HOST.ts.net/REDACTED",
    ),
]

LEAK_CHECK_REGEXES = [
    re.compile(r"\bsk-or-v1-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bsk-ant-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    re.compile(r"\bAIza[0-9A-Za-z_-]{25,}\b"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
]

HARNESS_XML_STRIP = [
    re.compile(r"<environment_context>[\s\S]*?</environment_context>", re.I),
    re.compile(r"<permissions instructions>[\s\S]*?</permissions instructions>", re.I),
    re.compile(r"<collaboration_mode>[\s\S]*?</collaboration_mode>", re.I),
    re.compile(r"<AGENTS\.md>[\s\S]*?</AGENTS\.md>", re.I),
    re.compile(r"<INSTRUCTIONS>[\s\S]*?</INSTRUCTIONS>", re.I),
    re.compile(r"<turn_aborted>[\s\S]*?</turn_aborted>", re.I),
    re.compile(r"<system-reminder>[\s\S]*?</system-reminder>", re.I),
    re.compile(r"<user_info>[\s\S]*?</user_info>", re.I),
    re.compile(r"<rules>[\s\S]*?</rules>", re.I),
]

USER_REQUEST_RE = re.compile(r"<USER_REQUEST>([\s\S]*?)</USER_REQUEST>")
USER_QUERY_RE = re.compile(r"<user_query>([\s\S]*?)</user_query>")


class Scrubber:
    def __init__(self) -> None:
        literals: set[str] = set()
        self._load_env_file(Path("/etc/grok-mcp.env"), literals, split_commas_for={"MCP_PATH", "MCP_PATH_PINNED"})
        self._load_env_file(Path("/etc/budget-bot.env"), literals)
        for env_path in glob.glob("/root/.local/state/astra/*.env"):
            self._load_env_file(Path(env_path), literals)
        self._load_git_credentials(Path("/root/.git-credentials"), literals)
        self._load_mcp_url(Path("/root/.new-mcp-url"), literals)
        self._load_lines_file(Path("/root/.mcp-redactions.txt"), literals)

        # Keep only literals >= 10 chars, longest first.
        self.literals = sorted((s for s in literals if len(s) >= 10), key=len, reverse=True)
        self.leak_literals = [s for s in self.literals if len(s) >= 12]
        self.redactions = 0

    @staticmethod
    def _load_env_file(path: Path, out: set[str], split_commas_for: set[str] | None = None) -> None:
        if not path.is_file():
            return
        try:
            for raw in path.read_text(errors="ignore").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if not v:
                    continue
                out.add(v)
                if split_commas_for and k in split_commas_for:
                    for part in v.split(","):
                        p = part.strip()
                        if p:
                            out.add(p)
        except OSError:
            pass

    @staticmethod
    def _load_git_credentials(path: Path, out: set[str]) -> None:
        if not path.is_file():
            return
        try:
            for raw in path.read_text(errors="ignore").splitlines():
                line = raw.strip()
                if not line:
                    continue
                parsed = urllib.parse.urlparse(line)
                if parsed.password:
                    out.add(parsed.password)
        except OSError:
            pass

    @staticmethod
    def _load_mcp_url(path: Path, out: set[str]) -> None:
        if not path.is_file():
            return
        try:
            for raw in path.read_text(errors="ignore").splitlines():
                line = raw.strip()
                if not line:
                    continue
                out.add(line)
                parsed = urllib.parse.urlparse(line)
                seg = parsed.path.strip("/").split("/")[-1] if parsed.path else ""
                if seg:
                    out.add(seg)
        except OSError:
            pass

    @staticmethod
    def _load_lines_file(path: Path, out: set[str]) -> None:
        if not path.is_file():
            return
        try:
            for raw in path.read_text(errors="ignore").splitlines():
                line = raw.strip()
                if line and not line.startswith("#"):
                    out.add(line)
        except OSError:
            pass

    def scrub(self, text: str) -> str:
        if not text:
            return text
        for lit in self.literals:
            if lit in text:
                cnt = text.count(lit)
                text = text.replace(lit, "[REDACTED_SECRET]")
                self.redactions += cnt
        for pat, rep in SCRUB_PATTERNS:
            text, cnt = pat.subn(rep, text)
            self.redactions += cnt
        return text


def _iso_from_mtime(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ym_from_iso(iso: str) -> str:
    if len(iso) >= 7 and iso[4] == "-":
        return iso[:7]
    return datetime.now(timezone.utc).strftime("%Y-%m")


def _strip_wrappers(text: str) -> str:
    for pat in HARNESS_XML_STRIP:
        text = pat.sub("", text)
    return text.strip()


def _extract_text_content(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") in ("text", "input_text", "output_text", None):
                t = item.get("text")
                if isinstance(t, str):
                    parts.append(t)
        return "\n".join(parts)
    return ""


def _parse_agy(path: Path) -> dict | None:
    # .../brain/<session_id>/.system_generated/logs/transcript.jsonl
    try:
        session_id = path.parents[2].name
    except IndexError:
        return None
    turns = []
    models: set[str] = set()
    tool_calls = 0
    created_at = None

    with path.open(errors="replace") as f:
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            try:
                d = json.loads(raw)
            except json.JSONDecodeError:
                continue
            ts = d.get("created_at")
            if ts and not created_at:
                created_at = ts
            src = d.get("source")
            typ = d.get("type")
            if src == "USER_EXPLICIT" and typ == "USER_INPUT":
                content = d.get("content") or ""
                if isinstance(content, str):
                    m = USER_REQUEST_RE.search(content)
                    txt = (m.group(1) if m else content).strip()
                    if txt:
                        turns.append({"role": "user", "ts": ts, "text": txt})
            elif typ == "PLANNER_RESPONSE":
                model = d.get("model")
                if model:
                    models.add(str(model))
                tc = d.get("tool_calls")
                if isinstance(tc, list):
                    tool_calls += len(tc)
                content = d.get("content")
                if isinstance(content, str) and content.strip():
                    turns.append(
                        {"role": "assistant", "ts": ts, "model": model, "text": content.strip()}
                    )

    if not any(t["role"] == "user" for t in turns) or not any(t["role"] == "assistant" for t in turns):
        return None
    return {
        "harness": "agy",
        "session_id": session_id,
        "created_at": created_at or _iso_from_mtime(path),
        "cwd": None,
        "git_commit": None,
        "models": sorted(models),
        "tool_call_count": tool_calls,
        "turns": turns,
    }


def _parse_codex(path: Path) -> dict | None:
    session_id = path.stem
    created_at = None
    cwd = None
    git_commit = None
    turns = []
    tool_calls = 0

    with path.open(errors="replace") as f:
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            try:
                d = json.loads(raw)
            except json.JSONDecodeError:
                continue
            typ = d.get("type")
            pl = d.get("payload") if isinstance(d.get("payload"), dict) else {}
            ts = d.get("timestamp")
            if typ == "session_meta":
                session_id = str(pl.get("session_id") or pl.get("id") or session_id)
                created_at = pl.get("timestamp") or ts or created_at
                cwd = pl.get("cwd") or cwd
                g = pl.get("git")
                if isinstance(g, dict):
                    git_commit = g.get("commit_hash") or g.get("sha") or g.get("head") or git_commit
            elif typ == "response_item":
                ptyp = pl.get("type")
                if ptyp in ("function_call", "custom_tool_call"):
                    tool_calls += 1
                elif ptyp == "message":
                    role = pl.get("role")
                    if role in ("user", "assistant"):
                        txt = _extract_text_content(pl.get("content"))
                        if role == "user":
                            txt = _strip_wrappers(txt)
                        else:
                            txt = txt.strip()
                        if txt:
                            turns.append({"role": role, "ts": ts, "text": txt})

    if not any(t["role"] == "user" for t in turns) or not any(t["role"] == "assistant" for t in turns):
        return None
    return {
        "harness": "codex",
        "session_id": session_id,
        "created_at": created_at or _iso_from_mtime(path),
        "cwd": cwd,
        "git_commit": git_commit,
        "models": [],
        "tool_call_count": tool_calls,
        "turns": turns,
    }


def _parse_grok(path: Path) -> dict | None:
    session_id = path.parent.name
    cwd = None
    title = None
    created_at = None
    summary_path = path.parent / "summary.json"
    if summary_path.is_file():
        try:
            s = json.loads(summary_path.read_text(errors="replace"))
            info = s.get("info") if isinstance(s.get("info"), dict) else {}
            session_id = str(info.get("id") or session_id)
            cwd = info.get("cwd") or cwd
            title = s.get("session_summary") or None
            created_at = s.get("created_at") or created_at
        except (OSError, json.JSONDecodeError):
            pass

    turns = []
    tool_calls = 0
    with path.open(errors="replace") as f:
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            try:
                d = json.loads(raw)
            except json.JSONDecodeError:
                continue
            typ = d.get("type")
            if typ == "backend_tool_call":
                tool_calls += 1
            elif typ == "user":
                txt = _extract_text_content(d.get("content"))
                m = USER_QUERY_RE.search(txt)
                if m:
                    txt = m.group(1).strip()
                else:
                    txt = _strip_wrappers(txt)
                if txt:
                    turns.append({"role": "user", "ts": d.get("timestamp"), "text": txt})
            elif typ == "assistant":
                content = d.get("content")
                if isinstance(content, list):
                    for item in content:
                        if isinstance(item, dict) and item.get("type") in ("tool_use", "tool_call"):
                            tool_calls += 1
                txt = _extract_text_content(content).strip()
                if txt:
                    turns.append({"role": "assistant", "ts": d.get("timestamp"), "text": txt})

    if not any(t["role"] == "user" for t in turns) or not any(t["role"] == "assistant" for t in turns):
        return None
    rec = {
        "harness": "grok",
        "session_id": session_id,
        "created_at": created_at or _iso_from_mtime(path),
        "cwd": cwd,
        "git_commit": None,
        "models": [],
        "tool_call_count": tool_calls,
        "turns": turns,
    }
    if title:
        rec["title"] = title
    return rec


_GIT_CACHE: dict[tuple[str, str], str | None] = {}


def _pin_git_commit(rec: dict) -> None:
    if rec.get("git_commit"):
        return
    created = rec.get("created_at") or ""
    if not created:
        return
    cwd = rec.get("cwd") or ""
    target_repo = None
    for repo in KNOWN_REPOS:
        rs = str(repo)
        if cwd and (cwd == rs or cwd.startswith(rs + "/")):
            target_repo = repo
            break
    if not target_repo:
        first = next((t["text"] for t in rec["turns"] if t["role"] == "user"), "")
        for repo in KNOWN_REPOS:
            if repo.name in first:
                target_repo = repo
                break
    if not target_repo or not (target_repo / ".git").exists():
        return
    key = (str(target_repo), created)
    if key not in _GIT_CACHE:
        try:
            out = subprocess.check_output(
                ["git", "-C", str(target_repo), "rev-list", "-1", f"--before={created}", "HEAD"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3,
            ).strip()
            _GIT_CACHE[key] = out or None
        except Exception:
            _GIT_CACHE[key] = None
    if _GIT_CACHE[key]:
        rec["git_commit"] = _GIT_CACHE[key]


def _classify(text: str) -> str:
    low = text.lower()
    if any(k in low for k in ("lean", "theorem", "lemma", "erdos", "proof", "sorry", "mathlib", "conjecture")):
        return "proof-math"
    if any(k in low for k in ("systemd", "timer", "service", "deploy", "restart", "funnel", "tailscale", "crontab", "backup", "hetzner", "volume", "todo", "smoke")):
        return "agentic-ops"
    if any(k in low for k in ("architect", "design", "plan", "tradeoff", "spec", "migrate", "refactor", "should we", "propose")):
        return "architecture-plan"
    if any(k in low for k in ("research", "compare", "benchmark", "eval", "survey", "explain", "what is", "how does", "why does")):
        return "research-analysis"
    return "coding-debug"


def _scrub_record(rec: dict, scrubber: Scrubber) -> dict:
    if rec.get("title"):
        rec["title"] = scrubber.scrub(str(rec["title"]))
    for t in rec["turns"]:
        t["text"] = scrubber.scrub(t["text"])
    return rec


def _first_prompt_and_winning_output(rec: dict) -> tuple[str, str]:
    prompt = next((t["text"] for t in rec["turns"] if t["role"] == "user"), "")
    # Winning output = final substantive assistant message (preferring longest if last is tiny)
    assistants = [t["text"] for t in rec["turns"] if t["role"] == "assistant" and len(t["text"].strip()) > 0]
    if not assistants:
        return prompt, ""
    winning = assistants[-1]
    if len(winning) < 150:
        longest = max(assistants, key=len)
        if len(longest) > len(winning):
            winning = longest
    return prompt, winning


def _score_eval_candidate(prompt: str, output: str, tool_calls: int) -> float:
    plen = len(prompt.strip())
    olen = len(output.strip())
    if plen < 60 or plen > 2000 or olen < 200:
        return -1.0
    low = prompt.strip().lower()
    if low in {"go", "yes", "ok", "ship", "pls list todos", "list todos", "continue"}:
        return -1.0
    score = 0.0
    # Sweet spot prompt length 120-800 chars
    if 120 <= plen <= 800:
        score += 3.0
    else:
        score += 1.0
    # Substantive output
    score += min(olen / 400.0, 4.0)
    # Multi-step agentic signal
    if tool_calls >= 3:
        score += 1.5
    if "\n" in output:
        score += 1.0
    return score


def _write_secure(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def _discover_sources() -> list[tuple[str, Path]]:
    sources: list[tuple[str, Path]] = []
    for p in sorted(glob.glob("/root/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript.jsonl")):
        sources.append(("agy", Path(p)))
    for p in sorted(glob.glob("/root/.codex/sessions/**/*.jsonl", recursive=True)):
        sources.append(("codex", Path(p)))
    for p in sorted(glob.glob("/root/.grok/sessions/*/*/chat_history.jsonl")):
        sources.append(("grok", Path(p)))
    return sources


def _leak_check(out_dir: Path, scrubber: Scrubber) -> list[str]:
    hits: list[str] = []
    for p in out_dir.rglob("*"):
        if not p.is_file() or p.name == "state.json":
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for pat in LEAK_CHECK_REGEXES:
            if pat.search(text):
                hits.append(f"{p}: regex {pat.pattern}")
        for lit in scrubber.leak_literals:
            if lit in text:
                hits.append(f"{p}: literal secret (len={len(lit)})")
    return hits


def main() -> int:
    ap = argparse.ArgumentParser(description="Archive and scrub local CLI agent logs.")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT, help="Output directory")
    ap.add_argument("--force", action="store_true", help="Re-parse all sessions ignoring cache")
    ap.add_argument("--max-eval", type=int, default=40, help="Target number of eval candidates")
    args = ap.parse_args()

    out_dir: Path = args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)

    state_path = out_dir / "state.json"
    state: dict[str, dict] = {}
    if state_path.is_file() and not args.force:
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            state = {}

    scrubber = Scrubber()
    sources = _discover_sources()
    parsers = {"agy": _parse_agy, "codex": _parse_codex, "grok": _parse_grok}

    parsed_new = 0
    skipped_cached = 0
    skipped_empty = 0
    new_state: dict[str, dict] = {}

    for harness, src in sources:
        src_key = str(src)
        st = src.stat()
        cached = state.get(src_key)
        if (
            cached
            and not args.force
            and cached.get("mtime_ns") == st.st_mtime_ns
            and cached.get("size") == st.st_size
            and (out_dir / cached["out_rel"]).is_file()
        ):
            new_state[src_key] = cached
            skipped_cached += 1
            continue

        rec = parsers[harness](src)
        if rec is None:
            skipped_empty += 1
            continue

        _pin_git_commit(rec)
        rec = _scrub_record(rec, scrubber)
        ym = _ym_from_iso(rec["created_at"])
        out_rel = f"sessions/{harness}/{ym}/{rec['session_id']}.json"
        _write_secure(out_dir / out_rel, json.dumps(rec, ensure_ascii=False, indent=2) + "\n")
        new_state[src_key] = {
            "mtime_ns": st.st_mtime_ns,
            "size": st.st_size,
            "out_rel": out_rel,
        }
        parsed_new += 1

    # Rebuild index.jsonl and eval candidates from all exported session files
    index_rows: list[dict] = []
    counts_by_harness: Counter[str] = Counter()
    counts_by_category: Counter[str] = Counter()
    candidates_by_cat: dict[str, list[dict]] = defaultdict(list)

    for info in new_state.values():
        sess_path = out_dir / info["out_rel"]
        if not sess_path.is_file():
            continue
        rec = json.loads(sess_path.read_text(encoding="utf-8"))
        prompt, winning = _first_prompt_and_winning_output(rec)
        cat = _classify(prompt + "\n" + (rec.get("title") or ""))
        counts_by_harness[rec["harness"]] += 1
        counts_by_category[cat] += 1
        index_rows.append(
            {
                "harness": rec["harness"],
                "session_id": rec["session_id"],
                "created_at": rec["created_at"],
                "category": cat,
                "cwd": rec.get("cwd"),
                "git_commit": rec.get("git_commit"),
                "models": rec.get("models") or [],
                "tool_call_count": rec.get("tool_call_count", 0),
                "turn_count": len(rec["turns"]),
                "first_prompt_preview": prompt.replace("\n", " ")[:240],
                "path": info["out_rel"],
            }
        )
        score = _score_eval_candidate(prompt, winning, rec.get("tool_call_count", 0))
        if score > 0:
            candidates_by_cat[cat].append(
                {
                    "score": round(score, 2),
                    "category": cat,
                    "harness": rec["harness"],
                    "session_id": rec["session_id"],
                    "created_at": rec["created_at"],
                    "models": rec.get("models") or [],
                    "git_commit": rec.get("git_commit"),
                    "tool_call_count": rec.get("tool_call_count", 0),
                    "prompt": prompt[:2000],
                    "winning_output": winning[:4000],
                }
            )

    index_rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    _write_secure(
        out_dir / "index.jsonl",
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in index_rows),
    )

    # Select balanced shortlist across categories & harnesses
    selected: list[dict] = []
    cats = ["coding-debug", "proof-math", "agentic-ops", "architecture-plan", "research-analysis"]
    per_cat_target = max(1, args.max_eval // len(cats))
    for cat in cats:
        pool = sorted(candidates_by_cat.get(cat, []), key=lambda x: x["score"], reverse=True)
        # Prefer harness diversity within category
        picked: list[dict] = []
        used_ids: set[str] = set()
        for h in ("grok", "codex", "agy"):
            for item in pool:
                if item["harness"] == h and item["session_id"] not in used_ids and len(picked) < per_cat_target:
                    picked.append(item)
                    used_ids.add(item["session_id"])
                    break
        for item in pool:
            if len(picked) >= per_cat_target:
                break
            if item["session_id"] not in used_ids:
                picked.append(item)
                used_ids.add(item["session_id"])
        selected.extend(picked)

    for idx, item in enumerate(selected, start=1):
        item["id"] = f"eval-{idx:02d}"

    _write_secure(
        out_dir / "eval-candidates.jsonl",
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in selected),
    )

    md_lines = [
        "# Personal Localizability Eval Shortlist",
        "",
        f"Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}  ",
        f"Total exported sessions: **{len(index_rows)}** (`agy`: {counts_by_harness['agy']}, `codex`: {counts_by_harness['codex']}, `grok`: {counts_by_harness['grok']})  ",
        f"Shortlisted candidates: **{len(selected)}**",
        "",
        "> **Note on gaps:** Coding CLI logs rarely test refusal boundaries or creative/nuance compliance. "
        "Add a manual `refusal-nuance` slice (~10 prompts) and a simple pass/fail rubric per item before running local model bakeoffs.",
        "",
    ]
    by_cat: dict[str, list[dict]] = defaultdict(list)
    for item in selected:
        by_cat[item["category"]].append(item)
    for cat in cats:
        items = by_cat.get(cat, [])
        if not items:
            continue
        md_lines.append(f"## {cat} ({len(items)})")
        md_lines.append("")
        for item in items:
            preview = item["prompt"].replace("\n", " ").strip()[:180]
            md_lines.append(
                f"- **{item['id']}** (`{item['harness']}`, tools={item['tool_call_count']}, {item['created_at'][:10]}): {preview}"
            )
        md_lines.append("")
    _write_secure(out_dir / "eval-candidates.md", "\n".join(md_lines))
    _write_secure(state_path, json.dumps(new_state, indent=2) + "\n")

    # Zero-leak self-check
    leaks = _leak_check(out_dir, scrubber)
    if leaks:
        print("LEAK CHECK FAILED:", file=sys.stderr)
        for hit in leaks[:20]:
            print(f"  - {hit}", file=sys.stderr)
        return 2

    manifest = {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "out_dir": str(out_dir),
        "total_sessions": len(index_rows),
        "parsed_new": parsed_new,
        "skipped_cached": skipped_cached,
        "skipped_empty": skipped_empty,
        "counts_by_harness": dict(counts_by_harness),
        "counts_by_category": dict(counts_by_category),
        "eval_candidates": len(selected),
        "redactions_applied_this_run": scrubber.redactions,
        "hermes_excluded": True,
        "claude_code_present": False,
        "leak_check": "PASS",
    }
    _write_secure(out_dir / "manifest.json", json.dumps(manifest, indent=2) + "\n")
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
