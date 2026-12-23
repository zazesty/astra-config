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
import urllib.parse
import uuid

from access_requests import (
    approve_access_email,
    build_approve_url,
    get_group_id,
    record_audit,
    render_approval_html,
    resolve_approver_email,
    send_approval_email,
    sign_approval_token,
    validate_email,
    verify_approval_token,
)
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

    def _send_html(self, raw: bytes, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path.endswith("/health") or path == "/health":
            self._send_json({"ok": True, "queueSize": JOB_QUEUE.qsize()}, 200)
            return
        if path.endswith("/approve-access") or path == "/approve-access":
            qs = urllib.parse.parse_qs(parsed.query)
            token = (qs.get("token") or [""])[0].strip()
            secret = os.environ.get("WEBHOOK_SECRET", "")
            try:
                claims = verify_approval_token(secret, token)
            except ValueError as exc:
                self._send_html(render_approval_html("Approval link invalid", str(exc)), 400)
                return
            clan = claims["clan"]
            if clan not in CLANS:
                self._send_html(render_approval_html("Unsupported clan", f"Unknown clan: {clan}"), 400)
                return
            access_token = os.environ.get("CLOUDFLARE_ACCESS_TOKEN", "").strip()
            account_id = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
            group_id = get_group_id(clan)
            try:
                res = approve_access_email(
                    account_id=account_id,
                    access_token=access_token,
                    group_id=group_id,
                    email=claims["email"],
                )
            except Exception as exc:
                print(f"[access] approval failed for {claims['email']} ({clan}): {exc}", file=sys.stderr, flush=True)
                self._send_html(
                    render_approval_html("Approval could not be completed", str(exc)),
                    502,
                )
                return
            approver_by = claims.get("approver") or "email-link"
            record_audit(
                VAULT_ROOT,
                clan=clan,
                action="email_approve",
                email=res["email"],
                by=approver_by,
            )
            if res["already_approved"]:
                msg = f"{res['email']} is already on the {clan.title()} allowlist ({res['count']} total)."
            else:
                msg = f"Approved! {res['email']} can now sign in to the {clan.title()} Clan Archive ({res['count']} total)."
            print(f"[access] {msg}", flush=True)
            self._send_html(render_approval_html("Access approved", msg), 200)
            return
        self._send_json({"error": "Not found."}, 404)

    def _read_signed_json(self) -> tuple[str, str, dict] | None:
        secret = os.environ.get("WEBHOOK_SECRET", "")
        clan = self.headers.get("X-Archive-Clan", "").strip().lower()
        contributor = self.headers.get("X-Archive-Contributor", "").strip()
        timestamp = self.headers.get("X-Archive-Timestamp", "").strip()
        body_sha = self.headers.get("X-Archive-Body-Sha256", "").strip().lower()
        signature = self.headers.get("X-Archive-Signature", "").strip().lower()

        if clan not in CLANS:
            self._send_json({"error": "Unknown clan."}, 400)
            return None
        ok, err = verify_signature(secret, timestamp, clan, contributor, body_sha, signature)
        if not ok:
            self._send_json({"error": err}, 403)
            return None
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json({"error": "Invalid Content-Length."}, 400)
            return None
        if content_length <= 0 or content_length > 16384:
            self._send_json({"error": "Request body out of range."}, 413)
            return None
        raw_body = self.rfile.read(content_length)
        if not hmac.compare_digest(hashlib.sha256(raw_body).hexdigest(), body_sha):
            self._send_json({"error": "Body hash mismatch."}, 403)
            return None
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except Exception:
            self._send_json({"error": "Invalid JSON body."}, 400)
            return None
        if not isinstance(payload, dict):
            self._send_json({"error": "JSON object expected."}, 400)
            return None
        return clan, contributor, payload

    def _handle_access_request(self) -> None:
        parsed = self._read_signed_json()
        if parsed is None:
            return
        clan, _, payload = parsed
        if str(payload.get("website") or "").strip():
            self._send_json({"ok": True}, 202)
            return
        try:
            req_email = validate_email(str(payload.get("email") or ""))
        except ValueError as exc:
            self._send_json({"error": str(exc)}, 400)
            return
        req_name = str(payload.get("name") or "").strip()[:120]
        approver_label = str(payload.get("approver") or "").strip()[:60]
        relation = str(payload.get("relation") or "").strip()[:500]
        approver_email = resolve_approver_email(clan, approver_label)
        webhook_url = os.environ.get("WEBHOOK_URL", "").strip()
        secret = os.environ.get("WEBHOOK_SECRET", "")
        if not webhook_url:
            self._send_json({"error": "WEBHOOK_URL not configured on publisher."}, 500)
            return
        token = sign_approval_token(secret, clan, req_email, approver_label=approver_label)
        approve_url = build_approve_url(webhook_url, token)
        try:
            send_approval_email(
                approver_email=approver_email,
                requester_name=req_name,
                requester_email=req_email,
                relation=relation,
                approve_url=approve_url,
                clan=clan,
                approver_label=approver_label,
            )
        except Exception as exc:
            print(f"[access] email send failed for {req_email} ({clan}) -> {approver_email}: {exc}", file=sys.stderr, flush=True)
            self._send_json({"error": "Could not deliver approval email right now."}, 502)
            return
        print(f"[access] sent {clan} approval email to {approver_email} (for {approver_label or 'default'}) for {req_email}", flush=True)
        self._send_json({"ok": True}, 202)

    def _handle_invite(self) -> None:
        parsed = self._read_signed_json()
        if parsed is None:
            return
        clan, inviter, payload = parsed
        try:
            inviter_email = validate_email(inviter)
        except ValueError:
            self._send_json({"error": "Signed-in family email is required to invite."}, 403)
            return
        try:
            invitee_email = validate_email(str(payload.get("email") or ""))
        except ValueError as exc:
            self._send_json({"error": str(exc)}, 400)
            return
        invitee_name = str(payload.get("name") or "").strip()[:120]
        note = str(payload.get("note") or "").strip()[:300]
        access_token = os.environ.get("CLOUDFLARE_ACCESS_TOKEN", "").strip()
        account_id = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
        group_id = get_group_id(clan)
        try:
            res = approve_access_email(
                account_id=account_id,
                access_token=access_token,
                group_id=group_id,
                email=invitee_email,
            )
        except Exception as exc:
            print(f"[invite] failed {inviter_email} -> {invitee_email} ({clan}): {exc}", file=sys.stderr, flush=True)
            self._send_json({"error": "Could not add email to allowlist right now."}, 502)
            return
        record_audit(
            VAULT_ROOT,
            clan=clan,
            action="invite",
            email=res["email"],
            by=inviter_email,
            name=invitee_name,
            note=note,
        )
        print(f"[invite] {inviter_email} invited {res['email']} to {clan} (already={res['already_approved']})", flush=True)
        self._send_json({"ok": True, "email": res["email"], "alreadyApproved": res["already_approved"]}, 200)

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path.endswith("/access-request") or path == "/access-request":
            self._handle_access_request()
            return
        if path.endswith("/invite") or path == "/invite":
            self._handle_invite()
            return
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
