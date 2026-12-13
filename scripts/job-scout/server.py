#!/usr/bin/env python3
"""Tiny HTTP server for one-click Done/Skip links and clickable daily checklist."""
import datetime as dt
import html
import json
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scout  # noqa: E402


def is_prefetch(headers) -> bool:
    for h in ("Purpose", "Sec-Purpose", "X-Purpose", "X-Moz"):
        val = (headers.get(h) or "").lower()
        if "prefetch" in val or "preview" in val:
            return True
    ua = (headers.get("User-Agent") or "").lower()
    if any(tok in ua for tok in ("googleimageproxy", "slackbot", "facebookexternalhit", "twitterbot")):
        return True
    return False


def render_checklist_page(cfg: dict, state: dict, banner: str = "", undo_url: str = "") -> str:
    ids = state.get("last_sent_ids") or []
    items_map = state.get("items") or {}
    rows = []
    for iid in ids:
        it = items_map.get(iid)
        if not it or not scout.permitted(it, scout.now_pt()):
            continue
        status = it.get("status", "pending")
        title_e = html.escape(it.get("title", iid))
        comp_e = html.escape(it.get("company", ""))
        url = it.get("url") or ""
        link = f'<a href="{html.escape(url)}" target="_blank">{title_e}</a>' if url else f"<strong>{title_e}</strong>"
        if status == "done":
            badge = '<span style="color:#188038;font-weight:600;">✓ Done</span>'
            u = html.escape(scout.action_url(cfg, iid, "undo"))
            btns = f'{badge} · <a href="{u}" style="color:#555;">Undo</a>'
        elif status == "skipped":
            badge = '<span style="color:#666;">Skipped</span>'
            u = html.escape(scout.action_url(cfg, iid, "undo"))
            btns = f'{badge} · <a href="{u}" style="color:#555;">Undo</a>'
        elif status == "snoozed":
            until_e = html.escape(it.get("snooze_until") or "")
            badge = f'<span style="color:#b06000;font-weight:600;">Snoozed until {until_e}</span>'
            u = html.escape(scout.action_url(cfg, iid, "undo"))
            btns = f'{badge} · <a href="{u}" style="color:#555;">Undo</a>'
        else:
            d_u = html.escape(scout.action_url(cfg, iid, "done"))
            z_u = html.escape(scout.snooze_url(cfg, iid))
            s_u = html.escape(scout.action_url(cfg, iid, "skip"))
            n_btn = ""
            if it.get("notes_form"):
                n_u = html.escape(scout.notes_url(cfg, iid))
                n_btn = (
                    f'<a href="{n_u}" style="display:inline-block;padding:6px 14px;background:#1a73e8;color:#fff;'
                    f'text-decoration:none;border-radius:4px;margin-right:8px;">Log answers</a>'
                )
            btns = (
                f'{n_btn}'
                f'<a href="{d_u}" style="display:inline-block;padding:6px 14px;background:#188038;color:#fff;'
                f'text-decoration:none;border-radius:4px;margin-right:8px;">Done</a>'
                f'<a href="{z_u}" style="display:inline-block;padding:6px 14px;background:#fef7e0;color:#b06000;'
                f'border:1px solid #f6c343;text-decoration:none;border-radius:4px;margin-right:8px;">Snooze</a>'
                f'<a href="{s_u}" style="display:inline-block;padding:6px 14px;background:#e8eaed;color:#333;'
                f'text-decoration:none;border-radius:4px;">Skip</a>'
            )
        rows.append(
            f'<li style="margin-bottom:14px;padding-bottom:12px;border-bottom:1px solid #eee;">'
            f'<div>{link} <span style="color:#555;">— {comp_e}</span></div>'
            f'<div style="margin-top:8px;">{btns}</div></li>'
        )

    banner_html = ""
    if banner:
        undo_part = f' · <a href="{html.escape(undo_url)}" style="color:#0b57d0;">Undo</a>' if undo_url else ""
        banner_html = (
            f'<div style="padding:10px 14px;background:#e6f4ea;border-radius:6px;margin-bottom:16px;">'
            f'{html.escape(banner)}{undo_part}</div>'
        )

    body_list = "".join(rows) if rows else "<p>No active checklist items.</p>"
    return f"""<!doctype html>
<html><head><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Job Checklist</title></head>
<body style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;max-width:560px;margin:0 auto;padding:18px;background-color:#fff;color:#202124;">
  {banner_html}
  <h3 style="margin-top:0;">Today's Checklist</h3>
  <ol style="padding-left:20px;">{body_list}</ol>
</body></html>"""


def render_snooze_page(cfg: dict, iid: str, it: dict, sig: str, error: str = "") -> str:
    today_pt = scout.now_pt().date()
    min_until = today_pt.isoformat()
    default_until = (today_pt + dt.timedelta(days=1)).isoformat()
    title_e = html.escape(it.get("title", iid))
    comp_e = html.escape(it.get("company", ""))
    chk_u = html.escape(scout.checklist_url(cfg))
    err_html = (
        f'<div style="padding:10px 14px;background:#fce8e6;color:#c5221f;border-radius:6px;margin-bottom:16px;">'
        f'{html.escape(error)}</div>'
        if error
        else ""
    )
    return f"""<!doctype html>
<html><head><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Snooze Job Action</title></head>
<body style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;max-width:520px;margin:0 auto;padding:18px;background-color:#fff;color:#202124;">
  {err_html}
  <h3 style="margin-top:0;">Snooze Task</h3>
  <p style="margin:0 0 16px 0;"><strong>{title_e}</strong> <span style="color:#555;">— {comp_e}</span></p>
  <form method="POST">
    <input type="hidden" name="id" value="{html.escape(iid)}">
    <input type="hidden" name="sig" value="{html.escape(sig)}">
    <label for="until" style="display:block;font-size:14px;margin-bottom:6px;">Do not show again before (PT date):</label>
    <input type="date" id="until" name="until" value="{default_until}" min="{min_until}" required
           style="padding:8px 10px;font-size:15px;border:1px solid #dadce0;border-radius:4px;margin-bottom:14px;">
    <div>
      <button type="submit" style="padding:8px 16px;background:#b06000;color:#fff;border:none;border-radius:4px;font-size:14px;cursor:pointer;margin-right:10px;">Snooze</button>
      <a href="{chk_u}" style="color:#555;font-size:14px;text-decoration:none;">Cancel</a>
    </div>
  </form>
</body></html>"""


def render_notes_page(cfg: dict, iid: str, it: dict, sig: str, error: str = "") -> str:
    title_e = html.escape(it.get("title", iid))
    comp_e = html.escape(it.get("company", ""))
    script_e = html.escape(it.get("script") or "")
    existing_e = html.escape(it.get("notes") or "")
    chk_u = html.escape(scout.checklist_url(cfg))
    err_html = (
        f'<div style="padding:10px 14px;background:#fce8e6;color:#c5221f;border-radius:6px;margin-bottom:16px;">'
        f'{html.escape(error)}</div>'
        if error
        else ""
    )
    script_box = (
        f'<div style="font-size:13px;background:#f8f9fa;border-left:3px solid #1a73e8;padding:8px 10px;margin:0 0 14px 0;">'
        f'<strong>Questions:</strong> {script_e}</div>'
        if script_e
        else ""
    )
    return f"""<!doctype html>
<html><head><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Log Answers</title></head>
<body style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;max-width:560px;margin:0 auto;padding:18px;background-color:#fff;color:#202124;">
  {err_html}
  <h3 style="margin-top:0;">Log Answers &amp; Status</h3>
  <p style="margin:0 0 12px 0;"><strong>{title_e}</strong> <span style="color:#555;">— {comp_e}</span></p>
  {script_box}
  <form method="POST">
    <input type="hidden" name="id" value="{html.escape(iid)}">
    <input type="hidden" name="sig" value="{html.escape(sig)}">
    <label for="notes" style="display:block;font-size:14px;font-weight:600;margin-bottom:6px;">What did he say? (roles/facility, steady M–F vs JobStack day-labor, pay &amp; end time)</label>
    <textarea id="notes" name="notes" rows="5" placeholder="Paste or type notes from your call..."
              style="width:100%;box-sizing:border-box;padding:8px 10px;font-size:14px;border:1px solid #dadce0;border-radius:4px;margin-bottom:12px;">{existing_e}</textarea>
    <div style="font-size:14px;margin-bottom:14px;">
      <label style="display:block;margin-bottom:6px;"><strong><input type="radio" name="outcome" value="auto" checked> Let AI evaluate &amp; decide (PASS → add PeopleReady as Staffer #4; else ABORT)</strong></label>
      <label style="display:block;margin-bottom:6px;color:#555;"><input type="radio" name="outcome" value="keep_open"> Manual: save notes &amp; keep open (check back tomorrow)</label>
      <label style="display:block;margin-bottom:6px;color:#555;"><input type="radio" name="outcome" value="done"> Manual: PASS PeopleReady</label>
      <label style="display:block;color:#555;"><input type="radio" name="outcome" value="skip"> Manual: ABORT PeopleReady (skip)</label>
    </div>
    <div>
      <button type="submit" style="padding:8px 16px;background:#1a73e8;color:#fff;border:none;border-radius:4px;font-size:14px;cursor:pointer;margin-right:10px;">Submit &amp; Decide</button>
      <a href="{chk_u}" style="color:#555;font-size:14px;text-decoration:none;">Cancel</a>
    </div>
  </form>
</body></html>"""


def make_handler(cfg: dict):
    mount = cfg["funnel_path"].rstrip("/")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            # Keep logs free of secret paths/tokens
            pass

        def _send(self, code: int, body: str, ctype: str = "text/html; charset=utf-8"):
            raw = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path.rstrip("/")
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/healthz":
                self._send(200, "ok\n", "text/plain")
                return

            # Tailscale Funnel may strip or keep the mount prefix depending on config; support both.
            rel = path[len(mount):] if path.startswith(mount) else path

            if rel.startswith("/apply/"):
                job_id = rel[len("/apply/"):]
                if not scout.POSTING_ID.fullmatch(job_id):
                    self._send(404, "Unknown posting", "text/plain")
                    return
                with scout.state_lock():
                    postings = scout.load_state()["items"].values()
                if not any(it.get("url") == scout.FOUNDATIONAL_BOARD + job_id
                           and scout.permitted(it, scout.now_pt()) for it in postings):
                    self._send(410, "This opening is on hold. No application recommended.", "text/plain")
                    return
                self.send_response(302)
                self.send_header("Location", scout.FOUNDATIONAL_BOARD + job_id + "/application")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return

            if rel == "/list":
                sig = (qs.get("sig") or [""])[0]
                if not scout.verify_token(cfg["hmac_secret"], "list", sig):
                    self._send(403, "Forbidden", "text/plain")
                    return
                with scout.state_lock():
                    state = scout.load_state()
                self._send(200, render_checklist_page(cfg, state))
                return

            if rel == "/act":
                iid = (qs.get("id") or [""])[0]
                act = (qs.get("do") or [""])[0]
                sig = (qs.get("sig") or [""])[0]
                if act not in ("done", "skip", "undo") or not iid:
                    self._send(400, "Bad request", "text/plain")
                    return
                if not scout.verify_token(cfg["hmac_secret"], f"{iid}:{act}", sig):
                    self._send(403, "Forbidden", "text/plain")
                    return
                if is_prefetch(self.headers):
                    self._send(204, "", "text/plain")
                    return

                with scout.state_lock():
                    state = scout.load_state()
                    it = state.get("items", {}).get(iid)
                    if not it:
                        self._send(404, "Item not found", "text/plain")
                        return
                    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    if act == "done":
                        it["status"] = "done"
                        it["acted_at"] = ts
                        it.pop("snooze_until", None)
                        banner = f"Marked Done: {it.get('title', iid)}"
                    elif act == "skip":
                        it["status"] = "skipped"
                        it["acted_at"] = ts
                        it.pop("snooze_until", None)
                        banner = f"Skipped: {it.get('title', iid)}"
                    else:
                        it["status"] = "pending"
                        it["acted_at"] = None
                        it.pop("snooze_until", None)
                        banner = f"Restored: {it.get('title', iid)}"
                    scout.save_state(state)
                undo_u = scout.action_url(cfg, iid, "undo") if act != "undo" else ""
                self._send(200, render_checklist_page(cfg, state, banner=banner, undo_url=undo_u))
                return

            if rel == "/snooze":
                iid = (qs.get("id") or [""])[0]
                sig = (qs.get("sig") or [""])[0]
                if not iid:
                    self._send(400, "Bad request", "text/plain")
                    return
                if not scout.verify_token(cfg["hmac_secret"], f"{iid}:snooze", sig):
                    self._send(403, "Forbidden", "text/plain")
                    return
                if is_prefetch(self.headers):
                    self._send(204, "", "text/plain")
                    return
                with scout.state_lock():
                    state = scout.load_state()
                    it = state.get("items", {}).get(iid)
                if not it:
                    self._send(404, "Item not found", "text/plain")
                    return
                self._send(200, render_snooze_page(cfg, iid, it, sig))
                return

            if rel == "/notes":
                iid = (qs.get("id") or [""])[0]
                sig = (qs.get("sig") or [""])[0]
                if not iid:
                    self._send(400, "Bad request", "text/plain")
                    return
                if not scout.verify_token(cfg["hmac_secret"], f"{iid}:notes", sig):
                    self._send(403, "Forbidden", "text/plain")
                    return
                if is_prefetch(self.headers):
                    self._send(204, "", "text/plain")
                    return
                with scout.state_lock():
                    state = scout.load_state()
                    it = state.get("items", {}).get(iid)
                if not it:
                    self._send(404, "Item not found", "text/plain")
                    return
                self._send(200, render_notes_page(cfg, iid, it, sig))
                return

            self._send(404, "Not found", "text/plain")

        def do_POST(self):
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path.rstrip("/")
            qs = urllib.parse.parse_qs(parsed.query)
            rel = path[len(mount):] if path.startswith(mount) else path

            if rel not in ("/snooze", "/notes"):
                self._send(404, "Not found", "text/plain")
                return

            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send(400, "Bad request", "text/plain")
                return
            if length < 0 or length > 8192:
                self._send(400, "Bad request", "text/plain")
                return
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            form = urllib.parse.parse_qs(raw)

            if rel == "/notes":
                iid = (form.get("id") or qs.get("id") or [""])[0]
                sig = (form.get("sig") or qs.get("sig") or [""])[0]
                notes = (form.get("notes") or [""])[0].strip()[:4000]
                outcome = (form.get("outcome") or ["auto"])[0]
                if not iid or outcome not in ("auto", "keep_open", "done", "skip"):
                    self._send(400, "Bad request", "text/plain")
                    return
                if not scout.verify_token(cfg["hmac_secret"], f"{iid}:notes", sig):
                    self._send(403, "Forbidden", "text/plain")
                    return
                eval_res = None
                if outcome == "auto":
                    eval_res = scout.evaluate_peopleready_answers(notes)
                    v = eval_res.get("verdict")
                    outcome = "done" if v == "PASS" else ("skip" if v == "ABORT" else "keep_open")

                with scout.state_lock():
                    state = scout.load_state()
                    it = state.get("items", {}).get(iid)
                    if not it:
                        self._send(404, "Item not found", "text/plain")
                        return
                    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    it["notes"] = notes
                    it["notes_updated_at"] = ts
                    if eval_res:
                        it["ai_verdict"] = eval_res.get("verdict")
                        it["ai_reason"] = eval_res.get("reason")
                    reason_txt = f" — {eval_res['reason']}" if eval_res and eval_res.get("reason") else ""
                    if outcome == "done":
                        it["status"] = "done"
                        it["acted_at"] = ts
                        it.pop("snooze_until", None)
                        banner = f"PASS → Go with PeopleReady (JobStack + I-9 queued tomorrow){reason_txt}"
                    elif outcome == "skip":
                        it["status"] = "skipped"
                        it["acted_at"] = ts
                        it.pop("snooze_until", None)
                        banner = f"ABORT PeopleReady → skipped (Aerotek / Express / CEG remain active){reason_txt}"
                    else:
                        it["status"] = "pending"
                        banner = f"Saved notes (will check back tomorrow){reason_txt}"
                    scout.save_state(state)
                undo_u = scout.action_url(cfg, iid, "undo") if outcome != "keep_open" else ""
                self._send(200, render_checklist_page(cfg, state, banner=banner, undo_url=undo_u))
                return

            iid = (form.get("id") or qs.get("id") or [""])[0]
            sig = (form.get("sig") or qs.get("sig") or [""])[0]
            until = (form.get("until") or [""])[0].strip()

            if not iid:
                self._send(400, "Bad request", "text/plain")
                return
            if not scout.verify_token(cfg["hmac_secret"], f"{iid}:snooze", sig):
                self._send(403, "Forbidden", "text/plain")
                return
            if len(until) != 10:
                self._send(400, "Invalid snooze date", "text/plain")
                return
            try:
                until_date = dt.date.fromisoformat(until)
            except ValueError:
                self._send(400, "Invalid snooze date", "text/plain")
                return
            if until_date < scout.now_pt().date():
                self._send(400, "Snooze date cannot be in the past", "text/plain")
                return

            with scout.state_lock():
                state = scout.load_state()
                it = state.get("items", {}).get(iid)
                if not it:
                    self._send(404, "Item not found", "text/plain")
                    return
                ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                it["status"] = "snoozed"
                it["snooze_until"] = until
                it["acted_at"] = ts
                scout.save_state(state)

            undo_u = scout.action_url(cfg, iid, "undo")
            banner = f"Snoozed until {until}: {it.get('title', iid)}"
            self._send(200, render_checklist_page(cfg, state, banner=banner, undo_url=undo_u))

    return Handler


def main():
    cfg = scout.load_or_init_config()
    port = int(cfg.get("port", 8774))
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(cfg))
    print(f"job-scout-web: listening on 127.0.0.1:{port}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
