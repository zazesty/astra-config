"""Multipart parsing, safe ZIP extraction, validation, and HEIC conversion."""

from __future__ import annotations

import email
import email.policy
import hashlib
import io
import json
import mimetypes
from pathlib import Path
import re
import subprocess
import tempfile
import zipfile

from config import (
    ALLOWED_EXTS,
    IMAGE_EXTS,
    MAX_BATCH_BYTES,
    MAX_BATCH_FILES,
    MAX_SINGLE_FILE_BYTES,
    MAX_ZIP_FILES,
    MAX_ZIP_UNPACK_BYTES,
    SUBPROCESS_PATH,
)

DISALLOWED_EXTS = {"php", "phtml", "phar", "exe", "sh", "bash", "html", "htm", "js", "mjs", "svg", "bat", "cmd", "ps1"}


class UploadValidationError(ValueError):
    """Raised when an upload violates safety, type, or size limits."""


def sanitize_filename(name: str) -> str:
    """Keep a readable, safe basename with no path traversal or weird chars."""
    base = name.replace("\\", "/").split("/")[-1].strip()
    if not base or base in {".", ".."}:
        raise UploadValidationError("Invalid filename.")
    stem, dot, ext = base.rpartition(".")
    if not dot:
        raise UploadValidationError(f"File must have an extension: {base}")
    ext_l = ext.lower()
    if ext_l in DISALLOWED_EXTS or ext_l not in ALLOWED_EXTS:
        raise UploadValidationError(f"Unsupported file type: .{ext_l}")
    clean_stem = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-._") or "file"
    return f"{clean_stem[:80]}.{ext_l}"


def parse_multipart(raw_body: bytes, content_type: str) -> tuple[dict[str, str], list[tuple[str, bytes]]]:
    """Parse multipart/form-data using stdlib email.parser (Python 3.13 safe)."""
    if not content_type.lower().startswith("multipart/form-data"):
        raise UploadValidationError("Expected multipart/form-data.")
    header_block = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1")
    msg = email.message_from_bytes(header_block + raw_body, policy=email.policy.default)
    if not msg.is_multipart():
        raise UploadValidationError("Malformed multipart body.")

    fields: dict[str, str] = {}
    files: list[tuple[str, bytes]] = []
    for part in msg.iter_parts():
        cd = part.get("Content-Disposition", "")
        if not cd:
            continue
        name = part.get_param("name", header="Content-Disposition")
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if filename:
            files.append((filename, payload))
        elif name:
            fields[name] = payload.decode("utf-8", errors="replace").strip()
    return fields, files


def _convert_heic_to_jpeg(heic_path: Path, out_jpg: Path) -> None:
    env = {"PATH": SUBPROCESS_PATH, "LANG": "C.UTF-8"}
    with tempfile.TemporaryDirectory() as tmp:
        tmp_png = Path(tmp) / "converted.png"
        subprocess.run(
            ["heif-convert", str(heic_path), str(tmp_png)],
            check=True,
            env=env,
            timeout=60,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        candidates = sorted(Path(tmp).glob("converted*.png"))
        if not candidates:
            raise UploadValidationError(f"Could not convert HEIC file: {heic_path.name}")
        from PIL import Image

        with Image.open(candidates[0]) as img:
            img.convert("RGB").save(out_jpg, format="JPEG", quality=90)


def _safe_extract_zip(zip_bytes: bytes, zip_name: str) -> list[tuple[str, bytes]]:
    extracted: list[tuple[str, bytes]] = []
    total_unpacked = 0
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as exc:
        raise UploadValidationError(f"Invalid ZIP archive: {zip_name}") from exc

    with zf:
        for info in zf.infolist():
            member_name = info.filename
            if info.is_dir():
                continue
            normalized = member_name.replace("\\", "/")
            if normalized.startswith("/") or normalized.startswith(".."):
                raise UploadValidationError(f"Unsafe path in ZIP: {member_name}")
            parts = normalized.split("/")
            if ".." in parts:
                raise UploadValidationError(f"Zip-slip path rejected: {member_name}")
            if "__MACOSX" in parts or parts[-1] == ".DS_Store":
                continue
            # Reject symlinks (Unix mode 0120000)
            unix_mode = (info.external_attr >> 16) & 0o170000
            if unix_mode == 0o120000:
                raise UploadValidationError(f"Symlink in ZIP rejected: {member_name}")
            if len(extracted) >= MAX_ZIP_FILES:
                raise UploadValidationError(f"ZIP exceeds max {MAX_ZIP_FILES} files.")
            if info.file_size > MAX_SINGLE_FILE_BYTES:
                raise UploadValidationError(f"ZIP member exceeds 25 MB limit: {member_name}")
            total_unpacked += info.file_size
            if total_unpacked > MAX_ZIP_UNPACK_BYTES:
                raise UploadValidationError("ZIP unpacked size exceeds 100 MB limit.")

            safe_name = sanitize_filename(parts[-1])
            if safe_name.lower().endswith(".zip"):
                raise UploadValidationError("Nested ZIP archives are not allowed.")
            data = zf.read(info)
            if not data:
                continue
            total_unpacked = max(total_unpacked, len(data))
            extracted.append((parts[-1], data))
    if not extracted:
        raise UploadValidationError(f"ZIP archive contained no supported files: {zip_name}")
    return extracted


def _unique_name(safe_name: str, used: set[str]) -> str:
    if safe_name not in used:
        used.add(safe_name)
        return safe_name
    stem, dot, ext = safe_name.rpartition(".")
    idx = 2
    while True:
        candidate = f"{stem}-{idx}{dot}{ext}"
        if candidate not in used:
            used.add(candidate)
            return candidate
        idx += 1


def guess_mime(filename: str) -> str:
    ext = filename.rsplit(".", 1)[-1].lower()
    mapping = {
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "png": "image/png",
        "webp": "image/webp",
        "heic": "image/heic",
        "pdf": "application/pdf",
        "txt": "text/plain",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    }
    return mapping.get(ext) or mimetypes.guess_type(filename)[0] or "application/octet-stream"


def persist_submission(
    raw_dir: Path,
    fields: dict[str, str],
    uploaded_files: list[tuple[str, bytes]],
    contributor_email: str,
) -> dict:
    """Validate, unpack ZIPs, save untouched originals, convert HEIC, write manifest.json."""
    has_text = bool(fields.get("notes", "").strip() or fields.get("title", "").strip())
    if not uploaded_files and not has_text:
        raise UploadValidationError("Please upload at least one file or include a note/link.")
    if len(uploaded_files) > MAX_BATCH_FILES:
        raise UploadValidationError(f"At most {MAX_BATCH_FILES} files per upload (or use a ZIP).")

    total_raw = sum(len(data) for _, data in uploaded_files)
    if total_raw > MAX_BATCH_BYTES:
        raise UploadValidationError("Total upload size exceeds 50 MB.")

    raw_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    publish_dir = raw_dir / "publishable"
    publish_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    expanded: list[tuple[str, bytes, str | None]] = []
    for orig_name, data in uploaded_files:
        if not data:
            continue
        safe = sanitize_filename(orig_name)
        raw_path = raw_dir / safe
        raw_path.write_bytes(data)
        if safe.lower().endswith(".zip"):
            for member_orig, member_bytes in _safe_extract_zip(data, orig_name):
                expanded.append((member_orig, member_bytes, orig_name))
        else:
            if len(data) > MAX_SINGLE_FILE_BYTES:
                raise UploadValidationError(f"File exceeds 25 MB limit: {orig_name}")
            expanded.append((orig_name, data, None))

    if uploaded_files and not expanded and not has_text:
        raise UploadValidationError("No non-empty supported files found.")

    used_names: set[str] = set()
    seen_sha: dict[str, str] = {}
    items: list[dict] = []

    for orig_name, data, from_zip in expanded:
        safe = _unique_name(sanitize_filename(orig_name), used_names)
        sha = hashlib.sha256(data).hexdigest()
        dup_of = seen_sha.get(sha)
        if dup_of is None:
            seen_sha[sha] = safe

        ext = safe.rsplit(".", 1)[-1].lower()
        pub_name = safe
        pub_path = publish_dir / safe
        pub_path.write_bytes(data)

        if ext == "heic":
            jpg_name = _unique_name(safe.rsplit(".", 1)[0] + ".jpg", used_names)
            jpg_path = publish_dir / jpg_name
            _convert_heic_to_jpeg(pub_path, jpg_path)
            pub_path.unlink(missing_ok=True)
            pub_name = jpg_name
            ext = "jpg"

        items.append(
            {
                "original_name": orig_name,
                "stored_name": pub_name,
                "local_path": str(publish_dir / pub_name),
                "from_zip": from_zip,
                "mime_type": guess_mime(pub_name),
                "is_image": ext in IMAGE_EXTS,
                "size_bytes": (publish_dir / pub_name).stat().st_size,
                "sha256": sha,
                "exact_duplicate_of": dup_of,
            }
        )

    contributor_name = fields.get("contributorName", "").strip()
    contributor = contributor_name or contributor_email or "Family member"

    manifest = {
        "contributor": contributor,
        "contributor_email": contributor_email,
        "title_hint": fields.get("title", "").strip(),
        "notes": fields.get("notes", "").strip(),
        "section_hint": fields.get("section", "").strip(),
        "files": items,
    }
    (raw_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest
