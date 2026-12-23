"""Signed one-click email approval and member invite flow for Cloudflare Access."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import html
import json
import os
from pathlib import Path
import re
import time
import urllib.error
import urllib.parse
import urllib.request

EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
DEFAULT_APPROVAL_TTL_SEC = 7 * 86400
DEFAULT_APPROVER_EMAIL = "zazesty@gmail.com"
DEFAULT_GROUP_IDS = {
    "rohsenow": "a1d89906-c1f6-42f9-85f4-b634f2f59fc9",
    "julian": "f312514a-77f1-4ca8-bdfa-8bab3a835322",
}


def validate_email(raw: str) -> str:
    email = (raw or "").strip().lower()
    if not email or len(email) > 254 or not EMAIL_RE.match(email):
        raise ValueError("Please enter a valid email address.")
    return email


def get_group_id(clan: str) -> str:
    c = clan.strip().lower()
    env_key = f"{c.upper()}_ACCESS_GROUP_ID"
    return os.environ.get(env_key, DEFAULT_GROUP_IDS.get(c, "")).strip()


def resolve_approver_email(clan: str, approver_label: str = "") -> str:
    c = clan.strip().lower()
    raw_map = os.environ.get(f"{c.upper()}_APPROVERS_JSON", "").strip()
    if raw_map and approver_label:
        try:
            mapping = json.loads(raw_map)
            if isinstance(mapping, dict):
                for k, v in mapping.items():
                    if k.strip().lower() == approver_label.strip().lower() and v:
                        return str(v).strip()
        except ValueError:
            pass
    return os.environ.get(f"{c.upper()}_APPROVER_EMAIL", DEFAULT_APPROVER_EMAIL).strip()


def record_audit(
    vault_root: Path,
    *,
    clan: str,
    action: str,
    email: str,
    by: str,
    name: str = "",
    note: str = "",
) -> None:
    vault_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    audit_path = vault_root / "access-audit.jsonl"
    entry = {
        "ts": dt.datetime.now(dt.timezone.utc).isoformat(),
        "clan": clan.strip().lower(),
        "action": action,
        "email": email.strip().lower(),
        "by": by.strip().lower(),
        "name": name.strip()[:120],
        "note": note.strip()[:300],
    }
    with audit_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    try:
        audit_path.chmod(0o600)
    except OSError:
        pass


def sign_approval_token(
    secret: str,
    clan: str,
    email: str,
    *,
    ttl_sec: int = DEFAULT_APPROVAL_TTL_SEC,
    now: float | None = None,
    approver_label: str = "",
) -> str:
    if not secret:
        raise ValueError("Missing WEBHOOK_SECRET.")
    clean_email = validate_email(email)
    exp = int((time.time() if now is None else now) + ttl_sec)
    payload_obj = {"clan": clan.strip().lower(), "email": clean_email, "exp": exp}
    if approver_label.strip():
        payload_obj["approver"] = approver_label.strip()[:60]
    payload = json.dumps(payload_obj, separators=(",", ":"), sort_keys=True).encode("utf-8")
    b64 = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    sig = hmac.new(secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def verify_approval_token(
    secret: str,
    token: str,
    *,
    now: float | None = None,
) -> dict:
    if not secret or not token or "." not in token:
        raise ValueError("Invalid approval link.")
    b64, sig = token.split(".", 1)
    expected = hmac.new(secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig.strip().lower()):
        raise ValueError("Invalid approval signature.")
    pad = "=" * (-len(b64) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8"))
    except Exception as exc:
        raise ValueError("Malformed approval payload.") from exc
    if not isinstance(data, dict) or "email" not in data or "exp" not in data or "clan" not in data:
        raise ValueError("Incomplete approval payload.")
    current = time.time() if now is None else now
    if int(data["exp"]) < int(current):
        raise ValueError("Approval link has expired.")
    data["email"] = validate_email(str(data["email"]))
    return data


def _load_resend_config() -> tuple[str, str]:
    api_key = os.environ.get("RESEND_API_KEY", "").strip()
    sender = os.environ.get("NOTIFY_EMAIL_FROM", "").strip()
    if not api_key or not sender:
        env_path = Path("/etc/grok-mcp.env")
        if env_path.is_file():
            for line in env_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k == "RESEND_API_KEY" and not api_key:
                    api_key = v
                elif k == "NOTIFY_EMAIL_FROM" and not sender:
                    sender = v
    return api_key, sender or "onboarding@resend.dev"


def send_approval_email(
    *,
    approver_email: str,
    requester_name: str,
    requester_email: str,
    relation: str,
    approve_url: str,
    clan: str = "rohsenow",
    approver_label: str = "",
    opener=None,
) -> dict:
    api_key, sender = _load_resend_config()
    if not api_key:
        raise RuntimeError("RESEND_API_KEY is not configured.")
    for_tag = f" (for {approver_label.strip()})" if approver_label.strip() else ""
    subject = f"[{clan.title()} Archive] Access request{for_tag} from {requester_name or requester_email}"
    scope_desc = "the private Julian Clan Archive" if clan == "julian" else "the Rohsenow Clan Archive (/upload, /invite, and /atwater)"
    text = (
        f"New access request for {scope_desc}:\n\n"
        f"Name: {requester_name or '(not provided)'}\n"
        f"Email: {requester_email}\n"
        f"Who they know: {approver_label or '(not specified)'}\n"
        f"Relation / note: {relation or '(not provided)'}\n\n"
        f"Approve with one click (valid 7 days):\n{approve_url}\n\n"
        "If you do not recognize this person, simply ignore this email."
    )
    body = json.dumps({
        "from": sender,
        "to": [approver_email],
        "subject": subject,
        "text": text,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "family-publisher/1.0",
        },
    )
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        raise RuntimeError(f"Resend returned HTTP {exc.code}: {detail}") from exc


def approve_access_email(
    *,
    account_id: str,
    access_token: str,
    group_id: str,
    email: str,
    opener=None,
) -> dict:
    clean_email = validate_email(email)
    if not account_id or not access_token or not group_id:
        raise RuntimeError("CLOUDFLARE_ACCESS_TOKEN, CLOUDFLARE_ACCOUNT_ID, or access group ID is not set.")

    base_url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/access/groups/{group_id}"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "User-Agent": "family-publisher/1.0",
    }
    open_fn = opener or urllib.request.urlopen

    try:
        with open_fn(urllib.request.Request(base_url, headers=headers, method="GET"), timeout=20) as resp:
            current = json.loads(resp.read().decode("utf-8"))["result"]
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        raise RuntimeError(f"Cloudflare GET group failed (HTTP {exc.code}): {detail}") from exc

    include = list(current.get("include") or [])
    existing = {
        (rule.get("email") or {}).get("email", "").strip().lower()
        for rule in include
        if isinstance(rule, dict) and isinstance(rule.get("email"), dict)
    }
    if clean_email in existing:
        return {"email": clean_email, "already_approved": True, "count": len(include)}

    include.append({"email": {"email": clean_email}})
    update_payload = {
        "name": current["name"],
        "include": include,
        "exclude": current.get("exclude") or [],
        "require": current.get("require") or [],
    }
    try:
        req = urllib.request.Request(
            base_url,
            data=json.dumps(update_payload).encode("utf-8"),
            headers=headers,
            method="PUT",
        )
        with open_fn(req, timeout=20) as resp:
            json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        raise RuntimeError(f"Cloudflare PUT group failed (HTTP {exc.code}): {detail}") from exc

    return {"email": clean_email, "already_approved": False, "count": len(include)}


def build_approve_url(webhook_url: str, token: str) -> str:
    base = webhook_url.strip().rstrip("/")
    if base.endswith("/webhook"):
        base = base[: -len("/webhook")]
    return f"{base}/approve-access?token={urllib.parse.quote(token, safe='')}"


def render_approval_html(title: str, message: str) -> bytes:
    body = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{html.escape(title)}</title>
  <style>
    body {{ font-family: Georgia, serif; max-width: 38rem; margin: 3rem auto; padding: 0 1.25rem; line-height: 1.6; color: #222; }}
    h1 {{ font-size: 1.5rem; margin-bottom: 0.75rem; }}
    .card {{ border: 1px solid #d6d3cd; border-radius: 6px; padding: 1.5rem; background: #faf9f6; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>{html.escape(title)}</h1>
    <p>{html.escape(message)}</p>
  </div>
</body>
</html>
"""
    return body.encode("utf-8")
