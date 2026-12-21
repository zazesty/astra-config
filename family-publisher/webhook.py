#!/usr/bin/env python3
"""HMAC-SHA256 webhook receiver with serialized background queue for family uploads."""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import sys
import threading
import time
import uuid

from config import (
    CLANS,
    MAX_REQUEST_BYTES,
    TIMESTAMP_SKEW_SECONDS,
    VAULT_ROOT,
    WEBHOOK_HOST,
    WEBHOOK_PORT,
)
from publisher import process_job
from unpack import UploadValidationError, parse_multipart, persist_submission

JOB_QUEUE: queue.Queue[Path] = queue.Queue()


def verify_signature(
    secret: str,
    timestamp: str,
    clan: str,
    contributor: str,
    body_sha256: str,
    provided_sig: str,
    *,
    now: float | None = None,
) -> tuple[bool, str]:
    if not secret or not provided_sig or not timestamp:
        return False, "Missing signature headers."
    try:
        ts_val = int(timestamp)
    except ValueError:
        return False, "Invalid timestamp."
    current = time.time() if now is None else now
    if abs(current - ts_val) > TIMESTAMP_SKEW_SECONDS:
        return False, "Timestamp outside replay window."
    message = f"{timestamp}.{clan}.{contributor}.{body_sha256}".encode("utf-8")
    expected = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, provided_sig):
        return False, "Invalid HMAC signature."
    return True, ""


def _worker_loop() -> None:
    while True:
        job_path = JOB_QUEUE.get()
        try:
            print(f"[worker] processing {job_path}", flush=True)
            res = process_job(job_path)
            print(f"[worker] done {res['job_id']} -> {res['status']} ({res.get('route', '')})", flush=True)
        except Exception as exc:
            print(f"[worker] failed {job_path}: {exc}", file=sys.stderr, flush=True)
        finally:
            JOB_QUEUE.task_done()


def _recover_queued_jobs() -> None:
    for clan in CLANS:
        jobs_dir = VAULT_ROOT / clan / "jobs"
        if not jobs_dir.is_dir():
            continue
        for job_file in sorted(jobs_dir.glob("*.json")):
            try:
                data = json.loads(job_file.read_text(encoding="utf-8"))
                if data.get("status") == "queued":
                    JOB_QUEUE.put(job_file)
                    print(f"[startup] requeued {job_file.name}", flush=True)
            except Exception:
                continue


class WebhookHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        print(f"[http] {self.address_string()} - {format % args}", flush=True)

    def _send_json(self, body: dict, status: int) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path.endswith("/health") or path == "/health":
            self._send_json({"ok": True, "queueSize": JOB_QUEUE.qsize()}, 200)
            return
        self._send_json({"error": "Not found."}, 404)

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if not (path.endswith("/webhook") or path == "/webhook"):
            self._send_json({"error": "Not found."}, 404)
            return

        secret = os.environ.get("WEBHOOK_SECRET", "")
        clan = self.headers.get("X-Archive-Clan", "").strip().lower()
        contributor = self.headers.get("X-Archive-Contributor", "").strip()
        timestamp = self.headers.get("X-Archive-Timestamp", "").strip()
        body_sha = self.headers.get("X-Archive-Body-Sha256", "").strip().lower()
        signature = self.headers.get("X-Archive-Signature", "").strip().lower()

        if clan not in CLANS:
            self._send_json({"error": "Unknown clan."}, 400)
            return

        ok, err = verify_signature(secret, timestamp, clan, contributor, body_sha, signature)
        if not ok:
            self._send_json({"error": err}, 403)
            return

        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json({"error": "Invalid Content-Length."}, 400)
            return
        if content_length <= 0 or content_length > MAX_REQUEST_BYTES:
            self._send_json({"error": "Upload size out of range (max 50 MB)."}, 413)
            return

        raw_body = self.rfile.read(content_length)
        if len(raw_body) != content_length:
            self._send_json({"error": "Incomplete upload body."}, 400)
            return

        actual_sha = hashlib.sha256(raw_body).hexdigest()
        if not hmac.compare_digest(actual_sha, body_sha):
            self._send_json({"error": "Body hash mismatch."}, 403)
            return

        job_id = str(uuid.uuid4())
        raw_dir = VAULT_ROOT / clan / "raw" / job_id
        jobs_dir = VAULT_ROOT / clan / "jobs"
        jobs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

        try:
            fields, files = parse_multipart(raw_body, self.headers.get("Content-Type", ""))
            persist_submission(raw_dir, fields, files, contributor)
        except UploadValidationError as exc:
            self._send_json({"error": str(exc)}, 400)
            return
        except Exception as exc:
            self._send_json({"error": f"Failed to store upload: {exc}"}, 500)
            return

        job_path = jobs_dir / f"{job_id}.json"
        job_data = {
            "job_id": job_id,
            "clan": clan,
            "contributor": contributor,
            "raw_dir": str(raw_dir),
            "status": "queued",
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        job_path.write_text(json.dumps(job_data, indent=2) + "\n", encoding="utf-8")
        JOB_QUEUE.put(job_path)
        self._send_json({"ok": True, "jobId": job_id}, 202)


def main() -> None:
    os.umask(0o077)
    VAULT_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    _recover_queued_jobs()
    worker = threading.Thread(target=_worker_loop, daemon=True)
    worker.start()
    server = ThreadingHTTPServer((WEBHOOK_HOST, WEBHOOK_PORT), WebhookHandler)
    print(f"[startup] family-publisher listening on http://{WEBHOOK_HOST}:{WEBHOOK_PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
