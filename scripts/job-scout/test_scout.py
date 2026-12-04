#!/usr/bin/env python3
"""Unit tests for job-scout filtering, daily cap, weekend rules, and one-click server."""
import datetime as dt
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

TMP = tempfile.mkdtemp(prefix="job-scout-test-")
os.environ["JOB_SCOUT_STATE_DIR"] = TMP

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scout  # noqa: E402
import server  # noqa: E402

passed = 0
failed = 0


def check(name, cond):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ok  {name}")
    else:
        failed += 1
        print(f"  FAIL {name}")


# 1. Role & industry filters
check("tool & die Hayward included -> Machining",
      (scout.classify_job("Tool and Die Maker", "Hayward, CA", "Acme Medtech") or {}).get("resume") == "Machining")
check("injection mold tech Alameda included -> Machining",
      (scout.classify_job("Injection Mold Maintenance Technician", "Alameda, CA", "MedCo") or {}).get("resume") == "Machining")
check("sheet metal press brake Oakland included -> Machining",
      (scout.classify_job("Sheet Metal Press Brake Operator", "Oakland, CA", "Bay Fab") or {}).get("resume") == "Machining")
check("mfg forklift San Leandro included -> Manufacturing",
      (scout.classify_job("Manufacturing Forklift Operator", "San Leandro, CA", "BioCo") or {}).get("resume") == "Manufacturing")
check("CMM / QC inspector excluded",
      scout.classify_job("CMM Quality Control Inspector", "Hayward, CA", "MedCo") is None)
check("electro-mechanical assembly excluded",
      scout.classify_job("Electro-Mechanical Assembler", "Emeryville, CA", "RoboCo") is None)
check("metal service center fallback excluded",
      scout.classify_job("Warehouse Forklift Operator", "Hayward, CA", "Bay Metal Service Center") is None)
check("defense excluded",
      scout.classify_job("CNC Machinist", "Oakland, CA", "Lockheed Martin Defense") is None)
check("2nd shift excluded",
      scout.classify_job("CNC Operator - 2nd Shift", "Hayward, CA", "MedCo") is None)
check("non-East-Bay excluded",
      scout.classify_job("CNC Machinist", "Austin, TX", "MedCo") is None)

# 2. Weekday vs Saturday rules & Aerotek/PeopleReady never same day
fake_online = [
    {"id": f"job-{i}", "kind": "online", "title": f"CNC Helper {i}", "company": "MedCo (Alameda)",
     "action": "Apply", "resume": "Machining", "est_min": 5, "url": f"https://example.com/{i}", "score": 50 - i}
    for i in range(8)
]
fri = scout.now_pt("2026-12-04")  # Friday
sat = scout.now_pt("2026-12-05")  # Saturday
empty_state = {"schema": "job-scout/v1", "items": {}, "last_sent_ids": []}

fri_items = scout.select_daily_items(fake_online, empty_state, fri)
fri_ids = [i["id"] for i in fri_items]
check("weekday hard cap <= 5 items", len(fri_items) <= 5)
check("weekday <= 30 min", sum(i["est_min"] for i in fri_items) <= 30)
check("weekday includes at most 1 warm/call lead", sum(1 for i in fri_items if i["kind"] in ("warm", "call")) == 1)
check("Aerotek and PeopleReady never same day",
      not ("warm-aerotek" in fri_ids and "warm-peopleready" in fri_ids))

sat_items = scout.select_daily_items(fake_online, empty_state, sat)
check("Saturday has 0 calls / warm leads", all(i["kind"] == "online" for i in sat_items))
check("Saturday hard cap <= 5 items", len(sat_items) == 5)

# 3. Email rendering: no status/progress report, has one-click Done/Skip links
cfg = scout.load_or_init_config()
subj, html_body, text_body = scout.render_email(fri_items, cfg, fri)
check("email has Done links", ">Done</a>" in html_body and "/act?" in html_body)
check("email has Skip links", ">Skip</a>" in html_body)
check("email has checklist link", "/list?" in html_body)
check("email omits status/progress report", "progress report" not in html_body.lower() and "waiting on reply" not in html_body.lower())

# 4. One-click HTTP server test (Done / Skip / Undo / bad sig / prefetch)
st = scout.load_state()
for it in fri_items:
    st["items"][it["id"]] = {**it, "status": "pending"}
st["last_sent_ids"] = [it["id"] for it in fri_items]
scout.save_state(st)

httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(cfg))
port = httpd.server_address[1]
t = threading.Thread(target=httpd.serve_forever, daemon=True)
t.start()
try:
    base = f"http://127.0.0.1:{port}"
    local_cfg = {**cfg, "funnel_base_url": base}
    target_id = fri_items[0]["id"]

    # Prefetch should NOT mark done
    pre_req = urllib.request.Request(scout.action_url(local_cfg, target_id, "done"), headers={"Purpose": "prefetch"})
    with urllib.request.urlopen(pre_req) as r:
        check("prefetch returns 204", r.status == 204)
    check("prefetch did not mutate state", scout.load_state()["items"][target_id]["status"] == "pending")

    # Bad signature rejected
    bad_ok = False
    try:
        urllib.request.urlopen(f"{base}{cfg['funnel_path']}/act?id={target_id}&do=done&sig=bad")
    except urllib.error.HTTPError as e:
        bad_ok = e.code == 403
    check("bad HMAC rejected 403", bad_ok)

    # Real 1-click Done
    with urllib.request.urlopen(scout.action_url(local_cfg, target_id, "done")) as r:
        body = r.read().decode()
        check("one-click done returns 200 + Marked Done", r.status == 200 and "Marked Done" in body)
    check("state updated to done", scout.load_state()["items"][target_id]["status"] == "done")

    # Undo restores pending
    with urllib.request.urlopen(scout.action_url(local_cfg, target_id, "undo")) as r:
        check("undo returns 200", r.status == 200)
    check("undo restored pending", scout.load_state()["items"][target_id]["status"] == "pending")

    # Checklist page loads
    with urllib.request.urlopen(scout.checklist_url(local_cfg)) as r:
        check("checklist page loads 200", r.status == 200 and "Today's Checklist" in r.read().decode())
finally:
    httpd.shutdown()

print(f"\njob-scout tests: {passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
