#!/usr/bin/env python3
"""sovereignty-verifiers.py — Plain SHA-256 weight verifier archive, abliteration
recipe pinner, and weekly Hugging Face model scout.

Stores metadata only (checksums, commit pins, chat templates, recipes) — never
multi-GB model weights. Defaults to /mnt/HC_Volume_107938454/ai-sovereignty/.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_OUT = Path("/mnt/HC_Volume_107938454/ai-sovereignty")
UA = "astra-sovereignty/1.0"
META_FILES = {
    "config.json",
    "tokenizer_config.json",
    "generation_config.json",
    "chat_template.jinja",
    "README.md",
}
MAX_META_BYTES = 5 * 1024 * 1024

DEFAULT_ROSTER = [
    {"repo_id": "NousResearch/Hermes-4.3-36B", "role": "hermes-upstream", "tier": "32GB+"},
    {"repo_id": "NousResearch/Hermes-4.3-36B-GGUF", "role": "hermes-gguf", "tier": "24-32GB"},
    {"repo_id": "NousResearch/Hermes-4-14B", "role": "hermes-lightweight", "tier": "12-16GB"},
    {"repo_id": "NousResearch/Hermes-4-70B", "role": "hermes-large", "tier": "48GB+"},
    {"repo_id": "Qwen/Qwen4-35B-A3B", "role": "qwen-untouched-upstream", "tier": "24-32GB"},
    {"repo_id": "huihui-ai/Huihui-Qwen4-35B-A3B-abliterated-GGUF", "role": "qwen-abliterated-gguf", "tier": "24GB"},
    {"repo_id": "Qwen/Qwen3.8-27B", "role": "qwen-untouched-upstream", "tier": "24-32GB"},
    {"repo_id": "huihui-ai/Huihui-Qwen3.8-27B-abliterated-GGUF", "role": "qwen-abliterated-gguf", "tier": "24GB"},
    {"repo_id": "0bserverx/Qwen3.8-27B-Heretic-Abliterated-Uncensored-GGUF", "role": "qwen-heretic-gguf", "tier": "24GB"},
    {"repo_id": "deepseek-ai/DeepSeek-V4.1-Flash-1214", "role": "deepseek-untouched-upstream", "tier": "multi-gpu"},
    {"repo_id": "huihui-ai/Huihui-DeepSeek-V4.1-Flash-1017-abliterated-GGUF", "role": "deepseek-abliterated-gguf", "tier": "multi-gpu"},
]


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_name(repo_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "__", repo_id)


def _fetch_json(url: str, timeout: int = 20):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _fetch_bytes(url: str, max_bytes: int = MAX_META_BYTES, timeout: int = 20) -> bytes | None:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(max_bytes + 1)
        if len(data) > max_bytes:
            return None
        return data


def _write_secure(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def _write_bytes_secure(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def _load_or_init_roster(out_dir: Path) -> list[dict]:
    roster_path = out_dir / "roster.json"
    if roster_path.is_file():
        return json.loads(roster_path.read_text(encoding="utf-8"))
    _write_secure(roster_path, json.dumps(DEFAULT_ROSTER, indent=2) + "\n")
    return list(DEFAULT_ROSTER)


def _pin_heretic_recipe(out_dir: Path) -> dict:
    info = {
        "repo": "p-e-w/heretic",
        "url": "https://github.com/p-e-w/heretic",
        "pinned_at": _utc_now(),
        "default_branch": "master",
        "commit_sha": None,
        "stars": None,
        "license": None,
    }
    try:
        g = _fetch_json("https://api.github.com/repos/p-e-w/heretic", timeout=15)
        branch = g.get("default_branch") or "master"
        info["default_branch"] = branch
        info["stars"] = g.get("stargazers_count")
        lic = g.get("license")
        info["license"] = lic.get("spdx_id") if isinstance(lic, dict) else None
        c = _fetch_json(f"https://api.github.com/repos/p-e-w/heretic/commits/{branch}", timeout=15)
        info["commit_sha"] = c.get("sha")
    except Exception as e:
        print(f"warning: heretic github pin failed: {e}", file=sys.stderr)

    _write_secure(out_dir / "recipes" / "abliteration-heretic.json", json.dumps(info, indent=2) + "\n")
    sha_line = info["commit_sha"] or "<latest-commit>"
    guide = f"""# Offline Abliteration & GGUF Recipe (Heretic)

Pinned upstream tool: **[{info['repo']}]({info['url']})**  
Pinned commit: `{sha_line}` ({info['stars'] or 'n/a'} stars, license: {info['license'] or 'see repo'})  
Updated: {info['pinned_at']}

This recipe lets you reproduce an abliterated build offline from **untouched upstream weights** even if community GGUF forks disappear from Hugging Face.

## 1. Verify untouched upstream weights

Download the upstream checkpoint (e.g. `Qwen/Qwen3.8-27B` or `Qwen/Qwen4-35B-A3B`) and verify every shard against this archive:

```bash
sha256sum -c models/Qwen__Qwen3.8-27B/SHA256SUMS.txt
```

## 2. Run training-free directional abliteration (`heretic`)

On a GPU workstation (or rented pod) with the pinned commit checked out:

```bash
git clone {info['url']}
cd heretic && git checkout {sha_line}
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
# Run heretic against your verified local checkpoint directory
heretic --model /path/to/verified-upstream-model
```

## 3. Convert & quantize to GGUF (`llama.cpp`)

```bash
python3 llama.cpp/convert_hf_to_gguf.py /path/to/abliterated-output --outfile model-f16.gguf
./llama.cpp/build/bin/llama-quantize model-f16.gguf model-Q4_K_M.gguf Q4_K_M
```

Record your resulting `sha256sum model-Q4_K_M.gguf` alongside this archive if you keep a personal build.
"""
    _write_secure(out_dir / "recipes" / "README.md", guide)
    return info


def _build_one(out_dir: Path, entry: dict) -> dict:
    repo_id = entry["repo_id"]
    url = f"https://huggingface.co/api/models/{urllib.parse.quote(repo_id, safe='/')}?blobs=true"
    data = _fetch_json(url, timeout=25)
    sha = data.get("sha") or ""
    siblings = data.get("siblings") or []
    lfs_files = []
    meta_fetched = []
    safe = _safe_name(repo_id)
    model_dir = out_dir / "models" / safe
    manifest_path = model_dir / "manifest.json"
    prev_sha = None
    if manifest_path.is_file():
        try:
            prev_sha = json.loads(manifest_path.read_text(encoding="utf-8")).get("sha")
        except Exception:
            prev_sha = None

    for s in siblings:
        rf = s.get("rfilename") or ""
        lfs = s.get("lfs")
        if isinstance(lfs, dict) and lfs.get("sha256"):
            lfs_files.append(
                {
                    "filename": rf,
                    "size": s.get("size"),
                    "sha256": lfs["sha256"],
                }
            )
        if rf in META_FILES and sha:
            dest = model_dir / "meta" / rf
            if prev_sha == sha and dest.is_file():
                meta_fetched.append(rf)
                continue
            raw_url = f"https://huggingface.co/{repo_id}/resolve/{sha}/{rf}"
            try:
                blob = _fetch_bytes(raw_url, max_bytes=MAX_META_BYTES, timeout=20)
                if blob is not None:
                    _write_bytes_secure(dest, blob)
                    meta_fetched.append(rf)
            except Exception as e:
                print(f"warning: meta fetch {repo_id}/{rf}: {e}", file=sys.stderr)

    lfs_files.sort(key=lambda x: x["filename"])
    manifest = {
        "repo_id": repo_id,
        "role": entry.get("role", "custom"),
        "tier": entry.get("tier", "unknown"),
        "sha": sha,
        "last_modified": data.get("lastModified"),
        "downloads": data.get("downloads"),
        "likes": data.get("likes"),
        "tags": (data.get("tags") or [])[:20],
        "lfs_file_count": len(lfs_files),
        "lfs_files": lfs_files,
        "meta_files": sorted(meta_fetched),
        "pinned_at": _utc_now(),
    }
    _write_secure(manifest_path, json.dumps(manifest, indent=2) + "\n")
    sums = [f"# {repo_id}@{sha}"]
    sums.extend(f"{f['sha256']}  {f['filename']}" for f in lfs_files)
    _write_secure(model_dir / "SHA256SUMS.txt", "\n".join(sums) + "\n")
    return manifest


def cmd_build(out_dir: Path, only_repo: str | None = None) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)
    roster = _load_or_init_roster(out_dir)

    targets = [e for e in roster if (only_repo is None or e["repo_id"] == only_repo)]
    failures = []
    manifests: list[dict] = []

    for entry in targets:
        try:
            m = _build_one(out_dir, entry)
            manifests.append(m)
            print(f"pinned {entry['repo_id']} ({m['lfs_file_count']} lfs files)")
        except Exception as e:
            failures.append((entry["repo_id"], str(e)))
            print(f"error: failed to pin {entry['repo_id']}: {e}", file=sys.stderr)

    if len(failures) >= 2:
        print(f"fatal: {len(failures)} repos failed to resolve", file=sys.stderr)
        return 1

    # Reload all manifests present on disk for master SHA256SUMS + README
    all_manifests: list[dict] = []
    for entry in roster:
        mp = out_dir / "models" / _safe_name(entry["repo_id"]) / "manifest.json"
        if mp.is_file():
            all_manifests.append(json.loads(mp.read_text(encoding="utf-8")))

    heretic_info = _pin_heretic_recipe(out_dir)

    master_sums = [f"# AI Sovereignty SHA-256 Verifier Manifest (generated {_utc_now()})", ""]
    total_lfs = 0
    for m in all_manifests:
        master_sums.append(f"# {m['repo_id']}@{m['sha']}")
        for f in m["lfs_files"]:
            master_sums.append(f"{f['sha256']}  {m['repo_id']}/{f['filename']}")
            total_lfs += 1
        master_sums.append("")
    _write_secure(out_dir / "SHA256SUMS.txt", "\n".join(master_sums))

    readme_lines = [
        "# AI Sovereignty Verifier Archive",
        "",
        f"Updated: {_utc_now()}  ",
        "Metadata only — **no multi-GB model weights** are stored here. "
        "Contains pinned Hugging Face commit SHAs, LFS SHA-256 checksums, small chat templates/configs, "
        "and the offline Heretic abliteration recipe.",
        "",
        "## Pinned Models",
        "",
        "| Model | Role | Hardware Tier | LFS Files | Commit |",
        "|---|---|---|---|---|",
    ]
    for m in all_manifests:
        short_sha = (m.get("sha") or "")[:10]
        readme_lines.append(
            f"| `{m['repo_id']}` | {m.get('role')} | {m.get('tier')} | {m['lfs_file_count']} | `{short_sha}` |"
        )
    readme_lines.extend(
        [
            "",
            "## How to verify a downloaded model",
            "",
            "```bash",
            "cd /path/to/downloaded-model-dir",
            "sha256sum -c /path/to/ai-sovereignty/models/<safe_name>/SHA256SUMS.txt",
            "```",
            "",
            "## Offline Abliteration Recipe",
            "",
            f"Pinned tool: `p-e-w/heretic` @ `{(heretic_info.get('commit_sha') or '')[:10]}` — see [recipes/README.md](recipes/README.md).",
            "",
            "## Weekly Scout & Promoting Candidates",
            "",
            "Newer or higher-signal models are staged in [candidates.md](candidates.md) without modifying pinned hashes.",
            "To promote a candidate into this pinned roster:",
            "",
            "```bash",
            "python3 /root/astra-config/scripts/sovereignty-verifiers.py promote <owner/model>",
            "```",
            "",
        ]
    )
    _write_secure(out_dir / "README.md", "\n".join(readme_lines))

    total_bytes = sum(p.stat().st_size for p in out_dir.rglob("*") if p.is_file() and ".git" not in p.parts)
    summary = {
        "updated_at": _utc_now(),
        "out_dir": str(out_dir),
        "repos_pinned": len(all_manifests),
        "total_lfs_files_hashed": total_lfs,
        "heretic_commit": heretic_info.get("commit_sha"),
        "archive_bytes": total_bytes,
        "failures": failures,
    }
    _write_secure(out_dir / "summary.json", json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))
    return 0


_AUTO_ADD_SKIP_RE = re.compile(
    r"(Qwen2|Qwen3\.5|Qwen3\.6|-VL-|-FP8$|eagle3|DeepSeek-V4-Flash-0731|"
    r"DeepSeek-V4\.1-Flash-1017$|DeepSeek-V4\.1-Flash$|Vision|Distill-.*-9B|"
    r"Basalt|Strata|^NousResearch/Arete-)",
    re.I,
)
_TRUSTED_ORGS = ("NousResearch/", "Qwen/", "deepseek-ai/")
_UNCENSORED_RE = re.compile(r"(abliterat|heretic|uncensored)", re.I)


def _qualifies_auto_add(cand: dict, existing_ids: set[str]) -> bool:
    rid = cand.get("repo_id") or ""
    if not rid or rid in existing_ids:
        return False
    if _AUTO_ADD_SKIP_RE.search(rid):
        return False
    likes = int(cand.get("likes") or 0)
    dl = int(cand.get("downloads") or 0)
    if rid.startswith(_TRUSTED_ORGS) and likes >= 500 and dl >= 50000:
        return True
    if _UNCENSORED_RE.search(rid) and likes >= 500 and dl >= 100000:
        return True
    return False


def _append_auto_add_log(out_dir: Path, entry: dict) -> None:
    log_path = out_dir / "auto-add-log.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    os.chmod(log_path, 0o600)


def cmd_scout(out_dir: Path, auto_add: bool = False, max_auto_add: int = 3) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)
    roster = _load_or_init_roster(out_dir)
    existing = {e["repo_id"] for e in roster}

    queries = [
        ("NousResearch", {"author": "NousResearch", "sort": "lastModified", "direction": "-1", "limit": 15}),
        ("Qwen", {"author": "Qwen", "sort": "lastModified", "direction": "-1", "limit": 15}),
        ("deepseek-ai", {"author": "deepseek-ai", "sort": "lastModified", "direction": "-1", "limit": 12}),
        ("huihui-ai", {"author": "huihui-ai", "sort": "lastModified", "direction": "-1", "limit": 15}),
        ("abliterated", {"search": "abliterated", "sort": "downloads", "direction": "-1", "limit": 15}),
        ("heretic abliterated", {"search": "heretic abliterated", "sort": "downloads", "direction": "-1", "limit": 12}),
    ]
    seen: dict[str, dict] = {}
    for label, params in queries:
        url = "https://huggingface.co/api/models?" + urllib.parse.urlencode(params)
        try:
            items = _fetch_json(url, timeout=20)
        except Exception as e:
            print(f"warning: scout query {label} failed: {e}", file=sys.stderr)
            continue
        for m in items:
            rid = m.get("id")
            if not rid or rid in existing:
                continue
            dl = int(m.get("downloads") or 0)
            likes = int(m.get("likes") or 0)
            if dl < 5000 and likes < 100:
                continue
            prev = seen.get(rid)
            if prev is None or (likes, dl) > (prev["likes"], prev["downloads"]):
                seen[rid] = {
                    "repo_id": rid,
                    "source_query": label,
                    "downloads": dl,
                    "likes": likes,
                    "last_modified": str(m.get("lastModified") or "")[:10],
                }

    ranked = sorted(seen.values(), key=lambda x: (x["likes"], x["downloads"]), reverse=True)[:20]
    added_ids: list[str] = []
    if auto_add and max_auto_add > 0:
        to_add = [c for c in ranked if _qualifies_auto_add(c, existing)][:max_auto_add]
        for c in to_add:
            rid = c["repo_id"]
            roster.append(
                {
                    "repo_id": rid,
                    "role": "auto-added",
                    "tier": "auto",
                    "added_at": _utc_now(),
                    "source_query": c["source_query"],
                }
            )
            existing.add(rid)
            _write_secure(out_dir / "roster.json", json.dumps(roster, indent=2) + "\n")
            rc = cmd_build(out_dir, only_repo=rid)
            if rc == 0:
                added_ids.append(rid)
                _append_auto_add_log(
                    out_dir,
                    {
                        "added_at": _utc_now(),
                        "repo_id": rid,
                        "source_query": c["source_query"],
                        "likes": c["likes"],
                        "downloads": c["downloads"],
                    },
                )
        if added_ids:
            ranked = [c for c in ranked if c["repo_id"] not in set(added_ids)]
            print(f"auto-added {len(added_ids)} model(s): {', '.join(added_ids)}")

    _write_secure(out_dir / "candidates.json", json.dumps(ranked, indent=2) + "\n")

    lines = [
        "# Scouted Model Candidates",
        "",
        f"Updated: {_utc_now()}  ",
        "Staged only — **does not remove or overwrite pinned hashes**. Promote any winner with:",
        "",
        "```bash",
        "python3 /root/astra-config/scripts/sovereignty-verifiers.py promote <owner/model>",
        "```",
        "",
        "| Repo | Likes | Downloads | Source | Updated |",
        "|---|---|---|---|---|",
    ]
    for c in ranked:
        lines.append(
            f"| `{c['repo_id']}` | {c['likes']} | {c['downloads']} | {c['source_query']} | {c['last_modified'] or 'n/a'} |"
        )
    lines.append("")
    _write_secure(out_dir / "candidates.md", "\n".join(lines))
    print(f"scouted {len(ranked)} candidates -> {out_dir / 'candidates.md'}")
    return 0


def cmd_promote(out_dir: Path, repo_id: str) -> int:
    roster = _load_or_init_roster(out_dir)
    if not any(e["repo_id"] == repo_id for e in roster):
        roster.append({"repo_id": repo_id, "role": "promoted", "tier": "custom"})
        _write_secure(out_dir / "roster.json", json.dumps(roster, indent=2) + "\n")
    return cmd_build(out_dir, only_repo=repo_id)


def _git_sync(out_dir: Path) -> None:
    if not (out_dir / ".git").is_dir():
        return
    try:
        subprocess.run(["git", "-C", str(out_dir), "add", "-A"], check=True)
        diff = subprocess.run(["git", "-C", str(out_dir), "diff", "--cached", "--quiet"])
        if diff.returncode != 0:
            subprocess.run(
                ["git", "-C", str(out_dir), "commit", "-m", "Auto-update sovereignty verifiers / weekly model scout"],
                check=True,
            )
        remotes = subprocess.check_output(
            ["git", "-C", str(out_dir), "remote"], text=True, stderr=subprocess.DEVNULL
        ).split()
        if "origin" in remotes:
            env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
            res = subprocess.run(
                ["git", "-C", str(out_dir), "push", "-u", "origin", "main"],
                env=env,
                capture_output=True,
                text=True,
            )
            if res.returncode != 0:
                print(f"warning: git push failed: {res.stderr.strip()}", file=sys.stderr)
    except Exception as e:
        print(f"warning: git sync skipped: {e}", file=sys.stderr)


def main() -> int:
    ap = argparse.ArgumentParser(description="AI sovereignty SHA-256 verifier archive and weekly scout.")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--git-sync", action="store_true", help="Commit and push changes if out dir is a git repo")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("build")
    p_scout = sub.add_parser("scout")
    p_scout.add_argument("--auto-add", action="store_true", help="Append-only auto-pin qualifying candidates")
    p_scout.add_argument("--max-auto-add", type=int, default=3, help="Max models to auto-add per run")
    sub.add_parser("all")
    p_prom = sub.add_parser("promote")
    p_prom.add_argument("repo_id")
    args = ap.parse_args()

    rc = 0
    if args.cmd == "build":
        rc = cmd_build(args.out)
    elif args.cmd == "scout":
        rc = cmd_scout(args.out, auto_add=args.auto_add, max_auto_add=args.max_auto_add)
    elif args.cmd == "all":
        rc = cmd_build(args.out)
        if rc == 0:
            rc = cmd_scout(args.out)
    elif args.cmd == "promote":
        rc = cmd_promote(args.out, args.repo_id)

    if rc == 0 and args.git_sync:
        _git_sync(args.out)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
