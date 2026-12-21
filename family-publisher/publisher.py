"""Append-only Astro publisher: writes .md + originals, builds, gates, and pushes."""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request

from config import CLANS, DAILY_JOB_CAP, SUBPROCESS_PATH, VAULT_ROOT
from vertex_client import analyze_submission

SLUG_RE = re.compile(r"[^a-z0-9]+")
RAW_HTML_TAG_RE = re.compile(r"<\s*/?\s*[a-zA-Z][^>]*>")
DANGEROUS_BLOCK_RE = re.compile(
    r"<\s*(script|style|iframe|object|embed)[^>]*>.*?<\s*/\s*\1\s*>",
    re.IGNORECASE | re.DOTALL,
)


def slugify(value: str, fallback: str = "contribution") -> str:
    slug = SLUG_RE.sub("-", (value or "").lower()).strip("-")[:64]
    return slug or fallback


def sanitize_markdown(text: str) -> str:
    """Strip dangerous HTML blocks and raw HTML tags while preserving Markdown."""
    cleaned = DANGEROUS_BLOCK_RE.sub("", text or "")
    cleaned = RAW_HTML_TAG_RE.sub("", cleaned)
    return cleaned.strip()


def _yaml_str(value: str) -> str:
    return json.dumps((value or "").strip(), ensure_ascii=False)


def _render_frontmatter(
    title: str,
    section: str,
    date_str: str,
    contributor: str,
    summary: str,
    files: list[dict],
    job_id: str,
) -> str:
    lines = [
        "---",
        f"title: {_yaml_str(title)}",
        f"section: {_yaml_str(section)}",
        f"date: {_yaml_str(date_str)}",
        f"contributor: {_yaml_str(contributor)}",
    ]
    if summary:
        lines.append(f"summary: {_yaml_str(summary)}")
    lines.append(f"jobId: {_yaml_str(job_id)}")
    if files:
        lines.append("files:")
        for f in files:
            lines.append(f"  - path: {_yaml_str(f['path'])}")
            lines.append(f"    originalName: {_yaml_str(f['originalName'])}")
            lines.append(f"    mimeType: {_yaml_str(f['mimeType'])}")
            lines.append(f"    isImage: {'true' if f.get('isImage') else 'false'}")
            if f.get("caption"):
                lines.append(f"    caption: {_yaml_str(f['caption'])}")
    else:
        lines.append("files: []")
    lines.append("---")
    return "\n".join(lines) + "\n\n"


def _run(args: list[str], cwd: Path, capture: bool = False, timeout: int = 300) -> str:
    env = os.environ.copy()
    env["PATH"] = SUBPROCESS_PATH
    result = subprocess.run(
        args,
        cwd=cwd,
        env=env,
        timeout=timeout,
        check=True,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
    )
    return result.stdout if capture else ""


def check_append_only_gate(repo_dir: Path) -> None:
    """Abort if any staged change deletes/modifies files or leaves archive/uploads."""
    deleted = _run(
        ["git", "diff", "--cached", "--diff-filter=D", "--name-only"],
        repo_dir,
        capture=True,
    ).strip()
    if deleted:
        raise RuntimeError(f"Append-only gate blocked deletion(s): {deleted}")

    status_out = _run(
        ["git", "diff", "--cached", "--name-status", "--no-renames"],
        repo_dir,
        capture=True,
    ).strip()
    if not status_out:
        raise RuntimeError("Append-only gate: no staged files to commit.")

    for line in status_out.splitlines():
        status, rel_path = line.split("\t", 1)
        if status != "A":
            raise RuntimeError(f"Append-only gate blocked non-add change ({status}): {rel_path}")
        if not (rel_path.startswith("src/content/archive/") or rel_path.startswith("public/uploads/")):
            raise RuntimeError(f"Append-only gate blocked out-of-bounds path: {rel_path}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def check_julian_access(url: str, access_host: str | None = None, opener=None) -> None:
    """Verify signed-out GET redirects to Cloudflare Access."""
    http = opener or urllib.request.build_opener(_NoRedirect())
    req = urllib.request.Request(
        url,
        method="GET",
        headers={"User-Agent": "Mozilla/5.0 (compatible; FamilyArchiveCheck/1.0)"},
    )
    try:
        with http.open(req, timeout=20) as resp:
            raise RuntimeError(f"Julian URL returned {resp.status} instead of Access redirect: {url}")
    except urllib.error.HTTPError as err:
        location = err.headers.get("Location", "")
        target = urllib.parse.urlsplit(location)
        host_ok = (
            target.hostname == access_host
            if access_host
            else bool(target.hostname and target.hostname.endswith(".cloudflareaccess.com"))
        )
        if err.code in {302, 303, 307} and target.scheme == "https" and host_ok and target.path.startswith("/cdn-cgi/access/"):
            return
        raise RuntimeError(f"Julian URL did not redirect to Access ({err.code} -> {location}): {url}") from err


def check_and_increment_daily_cap(vault_root: Path = VAULT_ROOT, cap: int = DAILY_JOB_CAP) -> None:
    state_dir = vault_root / "state"
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    counts_path = state_dir / "daily_counts.json"
    today = dt.date.today().isoformat()
    counts = json.loads(counts_path.read_text(encoding="utf-8")) if counts_path.exists() else {}
    current = int(counts.get(today, 0))
    if current >= cap:
        raise RuntimeError(f"Daily job cap ({cap}) reached for {today}.")
    counts[today] = current + 1
    counts_path.write_text(json.dumps(counts, indent=2) + "\n", encoding="utf-8")


def _update_job(job_path: Path, **updates) -> dict:
    data = json.loads(job_path.read_text(encoding="utf-8"))
    data.update(updates)
    data["updated_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    job_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return data


def _resolve_unique_slug(repo_dir: Path, base_slug: str, job_id: str) -> str:
    slug = base_slug
    if not (repo_dir / "src" / "content" / "archive" / f"{slug}.md").exists():
        return slug
    short_id = job_id.split("-")[0][:8]
    candidate = f"{slug[:54]}-{short_id}"
    idx = 2
    while (repo_dir / "src" / "content" / "archive" / f"{candidate}.md").exists():
        candidate = f"{slug[:50]}-{short_id}-{idx}"
        idx += 1
    return candidate


def _deploy_julian(checkout: Path, published_asset_paths: list[str]) -> dict:
    if not (os.environ.get("CLOUDFLARE_API_TOKEN") and os.environ.get("CLOUDFLARE_ACCOUNT_ID")):
        return {
            "deployed": False,
            "warning": "GitHub main updated; Direct Upload skipped until CLOUDFLARE_API_TOKEN and CLOUDFLARE_ACCOUNT_ID are set.",
        }
    output = _run(
        ["npx", "--yes", "wrangler", "pages", "deploy", "dist", "--project-name", "julian-clan", "--branch", "main"],
        checkout,
        capture=True,
    )
    match = re.search(r"https://[a-z0-9-]+\.julian-clan\.pages\.dev", output)
    if not match:
        raise RuntimeError("Could not parse immutable deployment URL from wrangler output.")
    deploy_url = match.group(0)
    access_host = os.environ.get("JULIAN_ACCESS_HOST") or None
    check_julian_access("https://julian-clan.pages.dev/", access_host)
    check_julian_access(f"{deploy_url}/", access_host)
    for asset_path in published_asset_paths[:2]:
        check_julian_access(f"{deploy_url}{asset_path}", access_host)
    return {"deployed": True, "deploy_url": deploy_url}


def _discover_existing_sections(repo_dir: Path) -> list[str]:
    """Return sorted unique section slugs already used in src/content/archive/*.md."""
    archive_dir = repo_dir / "src" / "content" / "archive"
    if not archive_dir.is_dir():
        return []
    found: set[str] = set()
    section_re = re.compile(r'^section:\s*"?([a-z0-9]+(?:-[a-z0-9]+)*)"?\s*$', re.MULTILINE)
    for md_file in archive_dir.glob("*.md"):
        try:
            text = md_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if text.startswith("---"):
            parts = text.split("---", 2)
            if len(parts) >= 3:
                match = section_re.search(parts[1])
                if match:
                    found.add(match.group(1))
    return sorted(found)


def process_job(
    job_path: Path,
    *,
    dry_run: bool = False,
    repo_override: str | None = None,
    vertex_fn=None,
    skip_cap: bool = False,
) -> dict:
    job = _update_job(job_path, status="processing")
    clan = job["clan"]
    job_id = job["job_id"]
    raw_dir = Path(job["raw_dir"])
    manifest = json.loads((raw_dir / "manifest.json").read_text(encoding="utf-8"))

    try:
        if not skip_cap:
            check_and_increment_daily_cap()

        project = CLANS[clan]
        remote = repo_override or f"https://github.com/zazesty/{project}.git"

        with tempfile.TemporaryDirectory(prefix="family-pub-") as tmp:
            checkout = Path(tmp) / project
            _run(["git", "clone", "--no-tags", "--single-branch", "--branch", "main", remote, str(checkout)], Path(tmp))

            manifest["existing_sections"] = _discover_existing_sections(checkout)
            analyzer = vertex_fn or analyze_submission
            ai = analyzer(clan, manifest)

            section = slugify(manifest.get("section_hint") or ai.get("section") or "family-memories", "family-memories")
            title = (manifest.get("title_hint") or ai.get("title") or "Family Contribution").strip()[:160]
            base_slug = slugify(ai.get("slug") or title, f"entry-{job_id[:8]}")
            summary = (ai.get("summary") or "").strip()[:400]
            body_md = sanitize_markdown(ai.get("body_markdown") or "")
            if not body_md:
                body_md = manifest.get("notes") or f"Contributed by {manifest['contributor']}."

            by_stored = {f["stored_name"]: f for f in manifest["files"]}
            keep_specs = ai.get("keep_files")
            kept_entries: list[tuple[dict, str]] = []
            if isinstance(keep_specs, list) and keep_specs:
                seen_kept: set[str] = set()
                for spec in keep_specs:
                    fname = (spec.get("filename") or "").strip() if isinstance(spec, dict) else ""
                    if fname in by_stored and fname not in seen_kept:
                        seen_kept.add(fname)
                        kept_entries.append((by_stored[fname], (spec.get("caption") or "").strip()))
            if not kept_entries and manifest["files"]:
                kept_entries = [(f, "") for f in manifest["files"] if not f.get("exact_duplicate_of")]

            slug = _resolve_unique_slug(checkout, base_slug, job_id)
            upload_dir = checkout / "public" / "uploads" / slug
            published_files: list[dict] = []
            asset_paths: list[str] = []

            if kept_entries:
                upload_dir.mkdir(parents=True, exist_ok=True)
                for fmeta, caption in kept_entries:
                    src = Path(fmeta["local_path"])
                    dst = upload_dir / fmeta["stored_name"]
                    shutil.copy2(src, dst)
                    web_path = f"/uploads/{slug}/{fmeta['stored_name']}"
                    asset_paths.append(web_path)
                    published_files.append(
                        {
                            "path": web_path,
                            "originalName": fmeta["original_name"],
                            "mimeType": fmeta["mime_type"],
                            "isImage": bool(fmeta["is_image"]),
                            "caption": caption,
                        }
                    )

            md_path = checkout / "src" / "content" / "archive" / f"{slug}.md"
            md_path.parent.mkdir(parents=True, exist_ok=True)
            frontmatter = _render_frontmatter(
                title=title,
                section=section,
                date_str=dt.date.today().isoformat(),
                contributor=manifest["contributor"],
                summary=summary,
                files=published_files,
                job_id=job_id,
            )
            md_path.write_text(frontmatter + body_md + "\n", encoding="utf-8")

            _run(["git", "add", "--", f"src/content/archive/{slug}.md"] + ([f"public/uploads/{slug}"] if kept_entries else []), checkout)
            check_append_only_gate(checkout)

            # Reuse local repo node_modules if available, but clear Astro's content cache first
            # so temporary builds never leak stale collections across runs.
            local_nm = Path(f"/root/{project}/node_modules")
            if local_nm.is_dir() and not (checkout / "node_modules").exists():
                (checkout / "node_modules").symlink_to(local_nm)
            else:
                _run(["npm", "ci", "--no-audit", "--no-fund"], checkout)

            shutil.rmtree(checkout / ".astro", ignore_errors=True)
            shutil.rmtree(checkout / "node_modules" / ".astro", ignore_errors=True)
            _run(["npm", "run", "build"], checkout)
            shutil.rmtree(checkout / "node_modules" / ".astro", ignore_errors=True)

            rendered_html = checkout / "dist" / "archive" / section / slug / "index.html"
            if not rendered_html.is_file() or rendered_html.stat().st_size == 0:
                raise RuntimeError(f"Expected rendered page missing: {rendered_html}")
            for web_path in asset_paths:
                asset_file = checkout / "dist" / web_path.lstrip("/")
                if not asset_file.is_file() or asset_file.stat().st_size == 0:
                    raise RuntimeError(f"Expected published asset missing: {asset_file}")

            _run(
                [
                    "git",
                    "-c",
                    "user.name=Family Archive Publisher",
                    "-c",
                    "user.email=family-archive-publisher@users.noreply.github.com",
                    "commit",
                    "-m",
                    f"Archive: {title} ({job_id[:8]})",
                ],
                checkout,
            )
            commit_sha = _run(["git", "rev-parse", "HEAD"], checkout, capture=True).strip()

            deploy_info = {}
            if not dry_run:
                _run(["git", "push", "origin", f"{commit_sha}:refs/heads/main"], checkout)
                if clan == "julian":
                    deploy_info = _deploy_julian(checkout, asset_paths)

            result = _update_job(
                job_path,
                status="published" if not dry_run else "dry-run-ok",
                section=section,
                slug=slug,
                title=title,
                route=f"/archive/{section}/{slug}/",
                files_published=len(published_files),
                commit=commit_sha,
                dedup_notes=ai.get("dedup_notes", ""),
                deploy=deploy_info,
            )
            return result
    except Exception as exc:
        _update_job(job_path, status="failed", error=str(exc))
        raise
