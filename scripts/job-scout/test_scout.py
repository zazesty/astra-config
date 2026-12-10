#!/usr/bin/env python3
"""Unit tests for job-scout filtering, daily cap, weekend rules, and one-click server."""
import datetime as dt
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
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

# 2a. Minimum 2 distinct concrete actions & honest fallbacks when no/low ATS matches
sun = scout.now_pt("2026-12-06")  # Sunday

fri_no_ats = scout.select_daily_items([], empty_state, fri)
fri_no_ats_ids = [i["id"] for i in fri_no_ats]
check("weekday with 0 ATS matches returns >= 2 items", len(fri_no_ats) >= 2)
check("weekday with 0 ATS matches has distinct IDs", len(set(fri_no_ats_ids)) == len(fri_no_ats_ids))
check("weekday with 0 ATS matches includes due recruiter follow-up", any(i["kind"] == "warm" for i in fri_no_ats))
check("weekday with 0 ATS matches has at most 1 warm/call lead", sum(1 for i in fri_no_ats if i["kind"] in ("warm", "call")) <= 1)
check("weekday with 0 ATS matches <= 30 min", sum(i["est_min"] for i in fri_no_ats) <= 30)

# Weekday when warm leads are skipped and 0 ATS matches: shop target + distinct fallback (no duplicate Penumbra)
no_warm_state = {
    "schema": "job-scout/v1",
    "items": {
        "warm-aerotek": {"status": "skipped", "acted_at": "2026-12-04T18:00:00Z"},
        "warm-peopleready": {"status": "skipped", "acted_at": "2026-12-04T18:00:00Z"},
    },
    "last_sent_ids": [],
}
fri_shop_only = scout.select_daily_items([], no_warm_state, fri)
fri_shop_ids = [i["id"] for i in fri_shop_only]
check("weekday shop+fallback returns >= 2 distinct items", len(fri_shop_only) >= 2 and len(set(fri_shop_ids)) == len(fri_shop_ids))
check("weekday shop-penumbra does not pair with fallback-penumbra-portal",
      not ("shop-penumbra-alameda" in fri_shop_ids and "fallback-penumbra-portal" in fri_shop_ids))

# Saturday and Sunday with 0 ATS matches -> >= 2 distinct concrete fallbacks, 0 warm/call leads
sat_no_ats = scout.select_daily_items([], empty_state, sat)
sun_no_ats = scout.select_daily_items([], empty_state, sun)
check("Saturday with 0 ATS matches returns >= 2 distinct items", len(sat_no_ats) >= 2 and len({i["id"] for i in sat_no_ats}) == len(sat_no_ats))
check("Saturday with 0 ATS matches has 0 warm/call leads", all(i["kind"] not in ("warm", "call") for i in sat_no_ats))
check("Sunday with 0 ATS matches returns >= 2 distinct items", len(sun_no_ats) >= 2 and len({i["id"] for i in sun_no_ats}) == len(sun_no_ats))
check("Sunday with 0 ATS matches has 0 warm/call leads", all(i["kind"] not in ("warm", "call") for i in sun_no_ats))

# Saturday with 1 ATS match -> 1 online + 1 fallback = 2 distinct items
sat_one_ats = scout.select_daily_items(fake_online[:1], empty_state, sat)
check("Saturday with 1 ATS match tops up to >= 2 items", len(sat_one_ats) == 2 and sat_one_ats[0]["id"] == "job-0" and sat_one_ats[1]["kind"] == "fallback")

# Floor holds even when all fallbacks were recently done/skipped
exhausted_fb_state = {
    "schema": "job-scout/v1",
    "items": {
        fb["id"]: {"status": "done", "acted_at": "2026-12-05T15:00:00Z"}
        for fb in scout.DEFAULT_FALLBACK_ACTIONS
    },
    "last_sent_ids": [],
}
sun_exhausted = scout.select_daily_items([], exhausted_fb_state, sun)
check("Sunday still returns >= 2 distinct items when fallbacks recently done", len(sun_exhausted) >= 2 and len({i["id"] for i in sun_exhausted}) == len(sun_exhausted))

wed = scout.now_pt("2026-12-09")  # Wednesday
check("Wednesday select_daily_items returns 0 items", scout.select_daily_items(fake_online, empty_state, wed) == [])
_orig_fetch = scout.fetch_online_jobs
_orig_send = scout.send_resend_email
try:
    scout.fetch_online_jobs = lambda _dt: (_ for _ in ()).throw(AssertionError("should not fetch on Wed"))
    scout.send_resend_email = lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not send on Wed"))
    check("Wednesday run_daily skips without fetching or sending", scout.run_daily(dry_run=False, override_date="2026-12-09") == 0)
finally:
    scout.fetch_online_jobs = _orig_fetch
    scout.send_resend_email = _orig_send

# 2b. Snooze eligibility rules (delayed until not-before date, subject to usual email rules)
mon = scout.now_pt("2026-12-07")  # Monday
tue = scout.now_pt("2026-12-08")  # Tuesday
snoozed_state = {
    "schema": "job-scout/v1",
    "items": {
        "warm-aerotek": {"status": "snoozed", "snooze_until": "2026-12-08", "acted_at": "2026-12-04T18:00:00Z"},
        "job-0": {"status": "snoozed", "snooze_until": "2026-12-08", "acted_at": "2026-12-04T18:00:00Z"},
    },
    "last_sent_ids": [],
}
mon_items = scout.select_daily_items(fake_online, snoozed_state, mon)
mon_ids = [i["id"] for i in mon_items]
check("snoozed warm-aerotek excluded before snooze_until", "warm-aerotek" not in mon_ids)
check("snoozed job-0 excluded before snooze_until", "job-0" not in mon_ids)

# On Tuesday (2026-12-08), snooze_until is reached; both become eligible
# Make warm-peopleready skipped so warm-aerotek is the top warm candidate
snoozed_state_tue = {
    "schema": "job-scout/v1",
    "items": {
        "warm-aerotek": {"status": "snoozed", "snooze_until": "2026-12-08", "acted_at": "2026-12-04T18:00:00Z"},
        "warm-peopleready": {"status": "skipped", "acted_at": "2026-12-04T18:00:00Z"},
        "job-0": {"status": "snoozed", "snooze_until": "2026-12-08", "acted_at": "2026-12-04T18:00:00Z"},
    },
    "last_sent_ids": [],
}
tue_items = scout.select_daily_items(fake_online, snoozed_state_tue, tue)
tue_ids = [i["id"] for i in tue_items]
check("snoozed warm-aerotek eligible on snooze_until", "warm-aerotek" in tue_ids)
check("snoozed job-0 eligible on snooze_until", "job-0" in tue_ids)

# Even if snooze_until is reached on Wednesday, Wednesday no-send still applies
snoozed_wed_state = {
    "schema": "job-scout/v1",
    "items": {
        "warm-aerotek": {"status": "snoozed", "snooze_until": "2026-12-09", "acted_at": "2026-12-04T18:00:00Z"},
    },
    "last_sent_ids": [],
}
check("Wednesday no-send overrides snooze_until", scout.select_daily_items(fake_online, snoozed_wed_state, wed) == [])

# 3. Email rendering: no status/progress report, has one-click Done/Snooze/Skip links
cfg = scout.load_or_init_config()
subj, html_body, text_body = scout.render_email(fri_items, cfg, fri)
check("email has Done links", ">Done</a>" in html_body and "/act?" in html_body)
check("email has Snooze links", ">Snooze</a>" in html_body and "/snooze?" in html_body)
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

    # Snooze GET bad sig -> 403
    snooze_bad_ok = False
    try:
        urllib.request.urlopen(f"{base}{cfg['funnel_path']}/snooze?id={target_id}&sig=bad")
    except urllib.error.HTTPError as e:
        snooze_bad_ok = e.code == 403
    check("snooze GET bad HMAC rejected 403", snooze_bad_ok)

    # Snooze GET prefetch -> 204
    pre_snooze_req = urllib.request.Request(scout.snooze_url(local_cfg, target_id), headers={"Purpose": "prefetch"})
    with urllib.request.urlopen(pre_snooze_req) as r:
        check("snooze GET prefetch returns 204", r.status == 204)

    # Snooze GET renders date picker form
    with urllib.request.urlopen(scout.snooze_url(local_cfg, target_id)) as r:
        sbody = r.read().decode()
        check("snooze GET renders date picker", r.status == 200 and 'type="date"' in sbody and 'name="until"' in sbody)

    # Snooze POST past date -> 400
    past_date = (scout.now_pt().date() - dt.timedelta(days=1)).isoformat()
    snooze_sig = scout.sign_token(cfg["hmac_secret"], f"{target_id}:snooze")
    past_data = urllib.parse.urlencode({"id": target_id, "sig": snooze_sig, "until": past_date}).encode()
    past_req = urllib.request.Request(f"{base}{cfg['funnel_path']}/snooze", data=past_data, method="POST")
    past_bad_ok = False
    try:
        urllib.request.urlopen(past_req)
    except urllib.error.HTTPError as e:
        past_bad_ok = e.code == 400
    check("snooze POST past date rejected 400", past_bad_ok)

    # Snooze POST valid future date -> 200 and updates state
    future_date = (scout.now_pt().date() + dt.timedelta(days=3)).isoformat()
    post_data = urllib.parse.urlencode({"id": target_id, "sig": snooze_sig, "until": future_date}).encode()
    post_req = urllib.request.Request(f"{base}{cfg['funnel_path']}/snooze", data=post_data, method="POST")
    with urllib.request.urlopen(post_req) as r:
        pbody = r.read().decode()
        check("snooze POST returns 200 + banner", r.status == 200 and f"Snoozed until {future_date}" in pbody)
    st_after = scout.load_state()["items"][target_id]
    check("state updated to snoozed with snooze_until", st_after.get("status") == "snoozed" and st_after.get("snooze_until") == future_date)

    # Undo from snoozed restores pending and clears snooze_until
    with urllib.request.urlopen(scout.action_url(local_cfg, target_id, "undo")) as r:
        check("undo from snoozed returns 200", r.status == 200)
    st_undone = scout.load_state()["items"][target_id]
    check("undo cleared snooze_until", st_undone.get("status") == "pending" and "snooze_until" not in st_undone)
finally:
    httpd.shutdown()

print(f"\njob-scout tests: {passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
