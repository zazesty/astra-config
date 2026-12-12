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
from contextlib import redirect_stderr
from http.server import ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from unittest.mock import patch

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
check("metal service center forklift Hayward INCLUDED -> Manufacturing",
      (scout.classify_job("Warehouse Forklift Operator", "Hayward, CA", "Bay Metal Service Center") or {}).get("resume") == "Manufacturing")
check("Fremont core city included",
      (scout.classify_job("Material Handler / Forklift", "Fremont, CA", "MedTech OEM") or {}).get("score", 0) >= 55)
fork_score = (scout.classify_job("Forklift / Material Handler", "Hayward, CA", "Bay Fab") or {}).get("score", 0)
helper_score = (scout.classify_job("Machine Shop Helper", "Hayward, CA", "Bay Fab") or {}).get("score", 0)
cnc_op_score = (scout.classify_job("CNC Operator", "Hayward, CA", "Bay Fab") or {}).get("score", 0)
check("priority: forklift/material handling > shop helper > CNC operator",
      fork_score > helper_score > cnc_op_score > 0)
check("CMM / QC inspector excluded",
      scout.classify_job("CMM Quality Control Inspector", "Hayward, CA", "MedCo") is None)
check("electro-mechanical assembly excluded",
      scout.classify_job("Electro-Mechanical Assembler", "Emeryville, CA", "RoboCo") is None)
check("defense excluded",
      scout.classify_job("CNC Machinist", "Oakland, CA", "Lockheed Martin Defense") is None)
check("ITAR shop excluded",
      scout.classify_job("CNC Machinist", "Fremont, CA", "Acme ITAR Registered Precision") is None)
check("3PL excluded",
      scout.classify_job("Forklift Operator", "Oakland, CA", "FastTrack 3PL Logistics") is None)
check("2nd shift excluded",
      scout.classify_job("CNC Operator - 2nd Shift", "Hayward, CA", "MedCo") is None)
check("non-East-Bay excluded",
      scout.classify_job("CNC Machinist", "Austin, TX", "MedCo") is None)
check("9am-6pm shift in body excluded (Laney conflict)",
      scout.classify_job("Warehouse Shipping & Receiving Staff", "Fremont, CA", "Craigslist East Bay (Labor/Forklift)",
                         body="Work hours: Mon-Fri: 9:00 am - 6:00 pm. Forklift and manufacturing.") is None)
check("5+ years laser operator excluded",
      scout.classify_job("Laser Operator (Precision Sheet metal)", "Fremont, CA", "Craigslist East Bay (Mfg)",
                         body="5+ years experience running Lasers. Knows Fanuc Controls.") is None)
check("plain warehouse kitting S&H without mfg/forklift context excluded",
      scout.classify_job("Warehouse Shipping & Receiving Staff", "Fremont, CA", "Craigslist East Bay (Labor/Forklift)",
                         body="Kitting and packaging, inventory maintenance, warehouse housekeeping, packing slips.") is None)
check("metal fab Shipping & Receiving with forklift/sheet metal KEPT",
      scout.classify_job("Shipping & Receiving Clerk - Metal Fabrication", "Union City, CA", "Craigslist East Bay (Mfg)",
                         body="Precision metal fabrication team, forklift, raw materials, sheet metal assemblies. Day shift 7am-3:30pm.") is not None)

# 1b. Craigslist static HTML parsing + body re-filtering
sample_cl_html = """
<li class="cl-static-search-result" title="Forklift Operator / Material Handler - 1st Shift">
  <a href="https://www.craigslist.org/view/d/hayward-forklift-operator/abc123">
    <div class="title">Forklift Operator / Material Handler - 1st Shift</div>
    <div class="location">hayward / castro valley</div>
  </a>
</li>
<li class="cl-static-search-result" title="Production Apprentice - SWING SHIFT">
  <a href="https://www.craigslist.org/view/d/san-leandro-swing/def456">
    <div class="location">san leandro</div>
  </a>
</li>
"""
cl_parsed = scout.parse_craigslist_html(sample_cl_html, "Craigslist East Bay (Mfg)")
check("Craigslist parser keeps 1st-shift Hayward forklift and drops swing shift",
      len(cl_parsed) == 1 and cl_parsed[0]["source"] == "craigslist" and "Forklift" in cl_parsed[0]["title"])
cl_filtered = scout.parse_craigslist_html(
    sample_cl_html,
    "Craigslist East Bay (Mfg)",
    fetch_body=lambda _u: "Work hours: Mon-Fri 9:00 am - 6:00 pm",
)
check("Craigslist body fetch drops 9am-6pm posting", len(cl_filtered) == 0)

# Greenhouse errors identify the board and leave later boards fetchable.
greenhouse_stats = {}
greenhouse_stderr = StringIO()
with (
    patch.object(scout, "GREENHOUSE_BOARDS", [
        ("missing", "Missing"), ("unavailable", "Unavailable"),
        ("slow", "Slow"), ("healthy", "Healthy"),
    ]),
    patch.object(scout, "LEVER_BOARDS", []),
    patch.object(scout, "ASHBY_BOARDS", []),
    patch.object(scout, "CRAIGSLIST_BOARDS", []),
    patch.object(scout, "_http_json", side_effect=[
        urllib.error.HTTPError("https://example.com/missing", 404, "Not Found", None, None),
        urllib.error.HTTPError("https://example.com/unavailable", 503, "Unavailable", None, None),
        TimeoutError(),
        {"jobs": []},
    ]),
    redirect_stderr(greenhouse_stderr),
):
    scout.fetch_online_jobs(scout.now_pt(), source_stats=greenhouse_stats)
check("Greenhouse counts successes and failures once per board",
      greenhouse_stats["greenhouse"] == {"ok": 1, "err": 3, "hits": 0})
check("Greenhouse logs board slugs and distinguishes status codes from timeouts",
      greenhouse_stderr.getvalue().splitlines() == [
          "job-scout: Greenhouse board missing failed (HTTP 404)",
          "job-scout: Greenhouse board unavailable failed (HTTP 503)",
          "job-scout: Greenhouse board slow failed (TimeoutError)",
      ])

# 1c. Named Aerotek recruiter contact propagates to setup + warm tasks
aero_cfg = {"contacts": {"aerotek_name": "Joseline Estrada (Light Industrial)", "aerotek_phone": "510-394-8211"}}
aero_setup = [t for t in scout.build_setup_tasks(aero_cfg) if t["id"] == "setup-aerotek-phone"][0]
aero_warm = [t for t in scout.build_warm_leads(aero_cfg) if t["id"] == "warm-aerotek"][0]
check("Aerotek setup uses named recruiter + direct phone",
      "Joseline Estrada" in aero_setup["title"] and aero_setup["phone"] == "510-394-8211" and "Hi Joseline," in aero_setup["script"])
check("Aerotek warm lead uses named recruiter + direct phone",
      "Joseline Estrada" in aero_warm["title"] and aero_warm["phone"] == "510-394-8211" and "Hi Joseline," in aero_warm["script"])

# 2. Weekday (2..7 items, <=60m, no 1/day call cap) vs Weekend (0 calls/warm)
fake_online = [
    {"id": f"job-{i}", "kind": "online", "source": "craigslist", "title": f"Forklift Helper {i}",
     "company": "MedCo (Alameda)", "action": "Apply", "resume": "Manufacturing",
     "est_min": 6, "url": f"https://example.com/{i}", "score": 60 - i}
    for i in range(10)
]
test_cfg = {"contacts": {"peopleready_name": "Robert Frye", "peopleready_phone": "510-237-9470", "aerotek_phone": "510-214-1551"}}
fri = scout.now_pt("2026-12-11")  # Friday (before Dec 17 walk-in reminder)
sat = scout.now_pt("2026-12-12")  # Saturday
sun = scout.now_pt("2026-12-13")  # Sunday
thu17 = scout.now_pt("2026-12-17")  # Thursday Dec 17 (walk-in reminder active)
empty_state = {"schema": "job-scout/v1", "items": {}, "last_sent_ids": []}

fri_items = scout.select_daily_items(fake_online, empty_state, fri, cfg=test_cfg)
fri_ids = [i["id"] for i in fri_items]
check("weekday hard cap <= 7 items", 2 <= len(fri_items) <= 7)
check("weekday <= 60 min", sum(i["est_min"] for i in fri_items) <= 60)
check("weekday includes Aerotek, Express, CEG (#3), and PeopleReady screen (#4) in order",
      {"setup-aerotek-phone", "setup-express-onboard", "setup-ceg-onboard", "setup-peopleready-screen"}.issubset(set(fri_ids))
      and fri_ids.index("setup-ceg-onboard") < fri_ids.index("setup-peopleready-screen")
      and "setup-peopleready-onboard" not in fri_ids)
check("walk-in reminder NOT shown before Dec 17", "reminder-walkins-2026-12-17" not in fri_ids)

thu17_items = scout.select_daily_items(fake_online, empty_state, thu17, cfg=test_cfg)
check("walk-in reminder shown starting Dec 17",
      any(i["id"] == "reminder-walkins-2026-12-17" for i in thu17_items))

sat_items = scout.select_daily_items(fake_online, empty_state, sat, cfg=test_cfg)
check("Saturday has 0 phone calls / warm leads",
      all(i["kind"] not in ("call", "warm") and not i.get("weekday_only") for i in sat_items))
check("Saturday cap <= 7 items and <= 60 min",
      2 <= len(sat_items) <= 7 and sum(i["est_min"] for i in sat_items) <= 60)

# 2a. Weekday with 0 online matches fills multiple named calls (NO 1/day cap, NO vague fallbacks)
fri_no_online = scout.select_daily_items([], empty_state, fri, setup_tasks=[], warm_leads=[], cfg=test_cfg)
check("weekday with 0 online matches fills multiple named calls (no 1/day cap)",
      len(fri_no_online) == 7 and sum(1 for i in fri_no_online if i["kind"] == "call") == 7)
check("weekday with 0 online matches <= 60 min", sum(i["est_min"] for i in fri_no_online) <= 60)
check("all shop call items have phone and verbatim script",
      all(i.get("phone") and i.get("script") for i in fri_no_online if i["kind"] == "call"))
check("no vague fallback items", all(i["kind"] != "fallback" for i in fri_no_online))

wed = scout.now_pt("2026-12-16")  # Wednesday
wed_items = scout.select_daily_items(fake_online, empty_state, wed, cfg=test_cfg)
check("Wednesday behaves as normal weekday (2..7 items, <=60m)",
      2 <= len(wed_items) <= 7 and sum(i["est_min"] for i in wed_items) <= 60)

# 2a-bis. ~60% Pri A / ~40% Pri B mix, Pri C overflow-only
mixed_online = (
    [{"id": f"a-{i}", "kind": "online", "tier": "A", "title": f"Forklift {i}", "company": "Co",
      "action": "Apply", "resume": "Manufacturing", "est_min": 6, "url": f"https://ex.com/a{i}", "score": 80 - i} for i in range(5)]
    + [{"id": f"b-{i}", "kind": "online", "tier": "B", "title": f"Shop Helper {i}", "company": "Co",
        "action": "Apply", "resume": "Machining", "est_min": 6, "url": f"https://ex.com/b{i}", "score": 70 - i} for i in range(5)]
    + [{"id": f"c-{i}", "kind": "online", "tier": "C", "title": f"CNC Operator {i}", "company": "Co",
        "action": "Apply", "resume": "Machining", "est_min": 6, "url": f"https://ex.com/c{i}", "score": 50 - i} for i in range(3)]
)
mixed_pick = scout.select_daily_items(mixed_online, empty_state, sat, setup_tasks=[], warm_leads=[], shop_targets=[])
tier_counts = {t: sum(1 for i in mixed_pick if i.get("tier") == t) for t in ("A", "B", "C")}
check("7-item A/B/C pool picks 4A + 3B + 0C (C overflow-only)",
      tier_counts == {"A": 4, "B": 3, "C": 0})
c_overflow_pick = scout.select_daily_items(mixed_online[:2] + mixed_online[5:6] + mixed_online[10:], empty_state, sat, setup_tasks=[], warm_leads=[], shop_targets=[])
check("Pri C appears only as overflow when A+B < 7",
      sum(1 for i in c_overflow_pick if i.get("tier") == "C") == 3 and len(c_overflow_pick) == 6)

# 2b. Snooze eligibility rules (delayed until not-before date, subject to usual email rules)
mon = scout.now_pt("2026-12-07")  # Monday
tue = scout.now_pt("2026-12-08")  # Tuesday
snoozed_state = {
    "schema": "job-scout/v1",
    "items": {
        "setup-aerotek-phone": {"status": "done", "acted_at": "2026-12-01T18:00:00Z"},
        "setup-peopleready-screen": {"status": "done", "acted_at": "2026-12-01T18:00:00Z"},
        "setup-express-onboard": {"status": "done", "acted_at": "2026-12-01T18:00:00Z"},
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
snoozed_state_tue = {
    "schema": "job-scout/v1",
    "items": {
        "setup-aerotek-phone": {"status": "done", "acted_at": "2026-12-01T18:00:00Z"},
        "setup-peopleready-screen": {"status": "done", "acted_at": "2026-12-01T18:00:00Z"},
        "setup-express-onboard": {"status": "done", "acted_at": "2026-12-01T18:00:00Z"},
        "warm-aerotek": {"status": "snoozed", "snooze_until": "2026-12-08", "acted_at": "2026-12-04T18:00:00Z"},
        "job-0": {"status": "snoozed", "snooze_until": "2026-12-08", "acted_at": "2026-12-04T18:00:00Z"},
    },
    "last_sent_ids": [],
}
tue_items = scout.select_daily_items(fake_online, snoozed_state_tue, tue, cfg=test_cfg)
tue_ids = [i["id"] for i in tue_items]
check("snoozed warm-aerotek eligible on snooze_until", "warm-aerotek" in tue_ids)
check("snoozed job-0 eligible on snooze_until", "job-0" in tue_ids)

# Snooze reaching snooze_until on Wednesday makes the item eligible
snoozed_wed_state = {
    "schema": "job-scout/v1",
    "items": {
        "setup-aerotek-phone": {"status": "done", "acted_at": "2026-12-01T18:00:00Z"},
        "setup-peopleready-screen": {"status": "done", "acted_at": "2026-12-01T18:00:00Z"},
        "setup-express-onboard": {"status": "done", "acted_at": "2026-12-01T18:00:00Z"},
        "warm-aerotek": {"status": "snoozed", "snooze_until": "2026-12-16", "acted_at": "2026-12-04T18:00:00Z"},
    },
    "last_sent_ids": [],
}
wed_snoozed_ids = [i["id"] for i in scout.select_daily_items(fake_online, snoozed_wed_state, wed, cfg=test_cfg)]
check("Wednesday snooze_until makes warm-aerotek eligible", "warm-aerotek" in wed_snoozed_ids)

# 3. Email rendering: no status/progress report, has tel: links, verbatim script, Done/Snooze/Skip links
cfg = scout.load_or_init_config()
subj, html_body, text_body = scout.render_email(fri_items, cfg, fri)
check("email has clickable tel: link", 'href="tel:5102379470"' in html_body)
check("email has verbatim Say: script", "<strong>Say:</strong>" in html_body and 'Say: "' in text_body)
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

    # 6. Notes form GET/POST (pen & paper -> Log answers -> check back tomorrow or Skip)
    pr_id = "setup-peopleready-screen"
    check("email reminds pen and paper + Log answers link",
          "pen and paper" in html_body.lower() and ">Log answers</a>" in html_body and "/notes?" in html_body)
    with urllib.request.urlopen(scout.notes_url(local_cfg, pr_id)) as r:
        nbody = r.read().decode()
        check("notes GET renders textarea and outcome radios",
              r.status == 200 and 'name="notes"' in nbody and 'value="keep_open"' in nbody)

    notes_sig = scout.sign_token(cfg["hmac_secret"], f"{pr_id}:notes")
    keep_data = urllib.parse.urlencode({
        "id": pr_id, "sig": notes_sig, "notes": "Left voicemail; said call back 10am", "outcome": "keep_open"
    }).encode()
    with urllib.request.urlopen(urllib.request.Request(f"{base}{cfg['funnel_path']}/notes", data=keep_data, method="POST")) as r:
        kbody = r.read().decode()
        check("notes POST keep_open returns 200 + banner", r.status == 200 and "check back tomorrow" in kbody)
    pr_st = scout.load_state()["items"][pr_id]
    check("notes saved and item stays pending",
          pr_st.get("status") == "pending" and "Left voicemail" in (pr_st.get("notes") or ""))

    # Saved notes carry into next day's email
    next_items = scout.select_daily_items([], scout.load_state(), fri, cfg=test_cfg)
    _, next_html, _ = scout.render_email(next_items, cfg, fri)
    check("saved notes surface in next day's email", "Left voicemail" in next_html)

    skip_data = urllib.parse.urlencode({
        "id": pr_id, "sig": notes_sig, "notes": "Only day-labor JobStack shifts", "outcome": "skip"
    }).encode()
    with urllib.request.urlopen(urllib.request.Request(f"{base}{cfg['funnel_path']}/notes", data=skip_data, method="POST")) as r:
        check("notes POST skip returns 200", r.status == 200)
    pr_st2 = scout.load_state()["items"][pr_id]
    check("notes POST skip marks item skipped with notes",
          pr_st2.get("status") == "skipped" and "Only day-labor" in (pr_st2.get("notes") or ""))

    # 7. AI auto-evaluate (PeopleReady stands on its own as optional #4; CEG stays active as #3)
    _orig_eval = scout.evaluate_peopleready_answers
    try:
        scout.evaluate_peopleready_answers = lambda _n: {"verdict": "ABORT", "reason": "Day-labor only"}
        auto_abort = urllib.parse.urlencode({"id": pr_id, "sig": notes_sig, "notes": "just sign up on JobStack", "outcome": "auto"}).encode()
        with urllib.request.urlopen(urllib.request.Request(f"{base}{cfg['funnel_path']}/notes", data=auto_abort, method="POST")) as r:
            abody = r.read().decode()
            check("AI ABORT banner skips PeopleReady", r.status == 200 and "ABORT PeopleReady" in abody)
        after_abort_ids = [i["id"] for i in scout.select_daily_items([], scout.load_state(), fri, cfg=test_cfg)]
        check("AI ABORT hides setup-peopleready-onboard while CEG stays active",
              "setup-ceg-onboard" in after_abort_ids and "setup-peopleready-onboard" not in after_abort_ids)

        scout.evaluate_peopleready_answers = lambda _n: {"verdict": "PASS", "reason": "Confirmed steady M-F metal shop forklift 6am-2:30pm"}
        auto_pass = urllib.parse.urlencode({"id": pr_id, "sig": notes_sig, "notes": "steady 6am-2:30pm Hayward metal shop $26/hr temp-to-hire", "outcome": "auto"}).encode()
        with urllib.request.urlopen(urllib.request.Request(f"{base}{cfg['funnel_path']}/notes", data=auto_pass, method="POST")) as r:
            pbody = r.read().decode()
            check("AI PASS banner activates PeopleReady", r.status == 200 and "PASS" in pbody)
        after_pass_ids = [i["id"] for i in scout.select_daily_items([], scout.load_state(), fri, cfg=test_cfg)]
        check("AI PASS activates setup-peopleready-onboard alongside CEG",
              "setup-peopleready-onboard" in after_pass_ids and "setup-ceg-onboard" in after_pass_ids)
    finally:
        scout.evaluate_peopleready_answers = _orig_eval
finally:
    httpd.shutdown()

print(f"\njob-scout tests: {passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
