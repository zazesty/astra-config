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
        if not it:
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
        else:
            d_u = html.escape(scout.action_url(cfg, iid, "done"))
            s_u = html.escape(scout.action_url(cfg, iid, "skip"))
            btns = (
                f'<a href="{d_u}" style="display:inline-block;padding:6px 14px;background:#188038;color:#fff;'
                f'text-decoration:none;border-radius:4px;margin-right:8px;">Done</a>'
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
<body style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;max-width:560px;margin:0 auto;padding:18px;color:#202124;">
  {banner_html}
  <h3 style="margin-top:0;">Today's Checklist</h3>
  <ol style="padding-left:20px;">{body_list}</ol>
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
                        banner = f"Marked Done: {it.get('title', iid)}"
                    elif act == "skip":
                        it["status"] = "skipped"
                        it["acted_at"] = ts
                        banner = f"Skipped: {it.get('title', iid)}"
                    else:
                        it["status"] = "pending"
                        it["acted_at"] = None
                        banner = f"Restored: {it.get('title', iid)}"
                    scout.save_state(state)
                undo_u = scout.action_url(cfg, iid, "undo") if act != "undo" else ""
                self._send(200, render_checklist_page(cfg, state, banner=banner, undo_url=undo_u))
                return

            self._send(404, "Not found", "text/plain")

    return Handler


def main():
    cfg = scout.load_or_init_config()
    port = int(cfg.get("port", 8774))
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(cfg))
    print(f"job-scout-web: listening on 127.0.0.1:{port}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
