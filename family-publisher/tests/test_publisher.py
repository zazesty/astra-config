"""Unit and synthetic end-to-end tests for family-publisher."""

from __future__ import annotations

import hashlib
import hmac
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from publisher import (
    check_append_only_gate,
    check_julian_access,
    process_job,
    sanitize_markdown,
)
from unpack import UploadValidationError, persist_submission, sanitize_filename
from webhook import verify_signature


def _make_zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


class SecurityAndUnitTests(unittest.TestCase):
    def test_hmac_verification(self):
        secret = "test-secret-123"
        ts = str(int(time.time()))
        sha = hashlib.sha256(b"payload").hexdigest()
        msg = f"{ts}.julian.aunt@example.com.{sha}".encode()
        sig = hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()

        self.assertEqual(verify_signature(secret, ts, "julian", "aunt@example.com", sha, sig), (True, ""))
        self.assertFalse(verify_signature(secret, ts, "julian", "aunt@example.com", sha, "deadbeef")[0])
        old_ts = str(int(time.time()) - 600)
        old_sig = hmac.new(secret.encode(), f"{old_ts}.julian.aunt@example.com.{sha}".encode(), hashlib.sha256).hexdigest()
        self.assertFalse(verify_signature(secret, old_ts, "julian", "aunt@example.com", sha, old_sig)[0])

    def test_disallowed_extensions(self):
        for bad in ("shell.php", "evil.html", "run.sh", "icon.svg", "noext"):
            with self.assertRaises(UploadValidationError):
                sanitize_filename(bad)
        self.assertEqual(sanitize_filename("Grandpa 1974!!.JPG"), "Grandpa-1974.jpg")

    def test_zip_slip_rejected(self):
        bad_zip = _make_zip({"../../etc/evil.txt": b"nope"})
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(UploadValidationError):
                persist_submission(Path(tmp), {}, [("batch.zip", bad_zip)], "user@example.com")

    def test_oversized_single_file_rejected(self):
        huge = b"x" * (25 * 1024 * 1024 + 1)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(UploadValidationError):
                persist_submission(Path(tmp), {}, [("huge.txt", huge)], "user@example.com")

    def test_sanitize_markdown_strips_html(self):
        dirty = "Hello <script>alert(1)</script><b>world</b>\n\n<iframe src='x'></iframe>Poem line"
        cleaned = sanitize_markdown(dirty)
        self.assertNotIn("<script", cleaned)
        self.assertNotIn("<iframe", cleaned)
        self.assertNotIn("<b>", cleaned)
        self.assertIn("Hello", cleaned)
        self.assertIn("Poem line", cleaned)

    def test_append_only_gate_blocks_delete_and_out_of_bounds(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, stdout=subprocess.DEVNULL)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            (repo / "src" / "content" / "archive").mkdir(parents=True)
            (repo / "src" / "content" / "archive" / "keep.md").write_text("hi\n")
            (repo / "README.md").write_text("root\n")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, stdout=subprocess.DEVNULL)

            # Deletion blocked
            subprocess.run(["git", "rm", "src/content/archive/keep.md"], cwd=repo, check=True, stdout=subprocess.DEVNULL)
            with self.assertRaises(RuntimeError):
                check_append_only_gate(repo)
            subprocess.run(["git", "reset", "--hard", "HEAD"], cwd=repo, check=True, stdout=subprocess.DEVNULL)

            # Out-of-bounds add blocked
            (repo / "evil.txt").write_text("nope\n")
            subprocess.run(["git", "add", "evil.txt"], cwd=repo, check=True)
            with self.assertRaises(RuntimeError):
                check_append_only_gate(repo)

    def test_julian_access_probe(self):
        class FakeResp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *args): return False

        class OkRedirectOpener:
            def open(self, req, timeout=20):
                raise urllib.error.HTTPError(
                    req.full_url, 302, "Found",
                    {"Location": "https://team.cloudflareaccess.com/cdn-cgi/access/login/julian"},
                    None,
                )

        class Bad200Opener:
            def open(self, req, timeout=20):
                return FakeResp()

        check_julian_access("https://julian-clan.pages.dev/", opener=OkRedirectOpener())
        with self.assertRaises(RuntimeError):
            check_julian_access("https://julian-clan.pages.dev/", opener=Bad200Opener())

    def test_pages_function_hmac_matches_python(self):
        secret = "shared-secret-xyz"
        ts = "1700000000"
        clan = "rohsenow"
        contributor = "cousin@example.com"
        body = b"hello multipart body"
        body_sha = hashlib.sha256(body).hexdigest()
        py_sig = hmac.new(secret.encode(), f"{ts}.{clan}.{contributor}.{body_sha}".encode(), hashlib.sha256).hexdigest()

        js = (
            "const { webcrypto } = require('node:crypto');\n"
            "const enc = new TextEncoder();\n"
            "(async () => {\n"
            f"  const key = await webcrypto.subtle.importKey('raw', enc.encode({secret!r}), {{name:'HMAC', hash:'SHA-256'}}, false, ['sign']);\n"
            f"  const sig = await webcrypto.subtle.sign('HMAC', key, enc.encode({f'{ts}.{clan}.{contributor}.{body_sha}'!r}));\n"
            "  console.log(Array.from(new Uint8Array(sig)).map(b => b.toString(16).padStart(2,'0')).join(''));\n"
            "})();\n"
        )
        node_sig = subprocess.check_output(
            ["/root/.nvm/versions/node/v22.22.3/bin/node", "-e", js],
            text=True,
        ).strip()
        self.assertEqual(py_sig, node_sig)

    def test_text_only_and_existing_sections(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Empty submission with no files and no text must fail.
            with self.assertRaises(UploadValidationError):
                persist_submission(root / "empty", {}, [], "user@example.com")

            # Link-only / note-only submission must succeed with files == [].
            raw_dir = root / "note-only"
            manifest = persist_submission(
                raw_dir,
                {"title": "Grandpa's Prime Photos Album", "notes": "See https://photos.amazon.com/example"},
                [],
                "grandpa@example.com",
            )
            self.assertEqual(manifest["files"], [])

            seen_sections = {}

            def fake_analyzer(clan, m):
                seen_sections["list"] = m.get("existing_sections")
                return {
                    "section": "family-photos",
                    "title": "Grandpa's Prime Photos Album",
                    "slug": "grandpas-prime-photos-album",
                    "summary": "Shared album link from Grandpa.",
                    "body_markdown": "Album link: [Prime Photos](https://photos.amazon.com/example)",
                    "keep_files": [],
                }

            job = root / "job-note.json"
            job.write_text(json.dumps({
                "job_id": "33333333-3333-3333-3333-333333333333",
                "clan": "rohsenow",
                "contributor": "grandpa@example.com",
                "raw_dir": str(raw_dir),
                "status": "queued",
            }))
            res = process_job(
                job,
                dry_run=True,
                repo_override="/root/rohsenow-clan",
                vertex_fn=fake_analyzer,
                skip_cap=True,
            )
            self.assertEqual(res["status"], "dry-run-ok")
            self.assertEqual(res["files_published"], 0)
            self.assertIsInstance(seen_sections["list"], list)


class LiveVertexEndToEndTests(unittest.TestCase):
    def test_vision_photo_and_zip_dedup_dry_run(self):
        from PIL import Image, ImageDraw

        with tempfile.TemporaryDirectory(prefix="fp-e2e-") as tmp:
            root = Path(tmp)

            # Test A: Synthetic photo with text -> Rohsenow temp clone -> live Vertex Helium
            img_path = root / "lake-1974.png"
            img = Image.new("RGB", (640, 200), (245, 240, 230))
            draw = ImageDraw.Draw(img)
            draw.text((24, 70), "Grandpa Warren at the lake, 1974", fill=(30, 30, 30))
            img.save(img_path, format="PNG")

            raw_a = root / "raw-a"
            persist_submission(
                raw_a,
                {"title": "", "notes": "Scanned from the family album.", "contributorName": "Aunt Sue"},
                [("lake-1974.png", img_path.read_bytes())],
                "sue@example.com",
            )
            job_a = root / "job-a.json"
            job_a.write_text(json.dumps({
                "job_id": "11111111-1111-1111-1111-111111111111",
                "clan": "rohsenow",
                "contributor": "Aunt Sue",
                "raw_dir": str(raw_a),
                "status": "queued",
            }))
            res_a = process_job(job_a, dry_run=True, repo_override="/root/rohsenow-clan", skip_cap=True)
            self.assertEqual(res_a["status"], "dry-run-ok")
            self.assertEqual(res_a["files_published"], 1)
            print(f"[E2E-A] rohsenow photo -> {res_a['route']} ({res_a['title']})")

            # Test B: Synthetic ZIP with 4 poems (2 exact duplicates) -> Julian temp clone -> live Vertex Helium
            poem_one = b"Autumn River\n\nLeaves drift down the quiet creek,\nGold beneath the cedar tree.\n"
            poem_two = b"Morning Coffee\n\nSteam rises in the winter light,\nWarm hands around the ceramic cup.\n"
            poem_three = b"Cedar Hill\n\nWind remembers every name\nCarved along the garden gate.\n"
            zip_bytes = _make_zip({
                "01-autumn-river.txt": poem_one,
                "01-autumn-river-copy.txt": poem_one,
                "02-morning-coffee.txt": poem_two,
                "03-cedar-hill.txt": poem_three,
            })
            raw_b = root / "raw-b"
            persist_submission(
                raw_b,
                {"notes": "Four poem files from the box, one might be a duplicate.", "section": "alice-poems"},
                [("poems.zip", zip_bytes)],
                "zavdi@example.com",
            )
            job_b = root / "job-b.json"
            job_b.write_text(json.dumps({
                "job_id": "22222222-2222-2222-2222-222222222222",
                "clan": "julian",
                "contributor": "zavdi@example.com",
                "raw_dir": str(raw_b),
                "status": "queued",
            }))
            res_b = process_job(job_b, dry_run=True, repo_override="/root/julian-clan", skip_cap=True)
            self.assertEqual(res_b["status"], "dry-run-ok")
            self.assertEqual(res_b["section"], "alice-poems")
            self.assertEqual(res_b["files_published"], 3)
            print(f"[E2E-B] julian zip dedup -> {res_b['route']} ({res_b['files_published']} unique files)")


if __name__ == "__main__":
    unittest.main(verbosity=2)
