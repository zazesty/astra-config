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
from contextlib import nullcontext, redirect_stderr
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
check("Newark CA only", scout.local_job_location("Newark, California") and
      not any(scout.local_job_location("Newark, " + state) for state in ["Delaware", "DE", "NJ", "Ohio"]))
check("no Newark Delaware material handling", scout.classify_job("Material Handler", "Newark, Delaware",
      "Bloom Energy", "Stage raw materials for production.") is None)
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
      scout.classify_job("Material Handler / Forklift", "Fremont, CA", "MedTech Manufacturing") is not None)
sys_fit = scout.classify_job("Manufacturing Systems Specialist", "Remote - US", "Fulcrum", "Configure ERP/MES workflows and shop-floor automations for CNC job shops.")
setup_cnc_fit = scout.classify_job("CNC Operator", "Hayward, CA", "Bay Metal Fabrication", "Assist with CNC mill setups, workholding fixtures, and tooling changes.")
helper_fit = scout.classify_job("Machine Shop Helper", "Hayward, CA", "Bay Metal Fabrication")
fork_fit = scout.classify_job("Forklift / Material Handler", "Hayward, CA", "Bay Metal Fabrication")
check("priority: systems/automation (A) > setup-adjacent machining (B) > forklift/handling (C)",
      sys_fit is not None and sys_fit["tier"] == "A" and sys_fit["resume"] == "Systems"
      and setup_cnc_fit is not None and setup_cnc_fit["tier"] == "B" and setup_cnc_fit["resume"] == "Machining"
      and helper_fit is not None and helper_fit["tier"] == "B"
      and fork_fit is not None and fork_fit["tier"] == "C"
      and sys_fit["score"] > fork_fit["score"] > 0)
check("pure button-pushing CNC operator without setup/training signals is dropped",
      scout.classify_job("CNC Operator", "Hayward, CA", "Bay Metal Fabrication", "Load parts, press cycle start, deburr.") is None)
check("remote non-US systems role excluded",
      scout.classify_job("Implementation Specialist", "Remote - Europe", "Tulip", "Deploy MES workflows for manufacturing.") is None)
check("non-manufacturing solutions role excluded",
      scout.classify_job("Solutions Engineer", "Remote - US", "AdTech Co", "Help marketing teams optimize ad spend.") is None)
check("CMM / QC inspector excluded",
      scout.classify_job("CMM Quality Control Inspector", "Hayward, CA", "MedCo") is None)
check("electro-mechanical assembly excluded",
      scout.classify_job("Electro-Mechanical Assembler", "Emeryville, CA", "RoboCo") is None)
check("defense excluded",
      scout.classify_job("CNC Machinist", "Oakland, CA", "Lockheed Martin Defense") is None)
check("ITAR shop excluded",
      scout.classify_job("CNC Machinist", "Fremont, CA", "Acme ITAR Registered Precision") is None)
tier1_msc = scout.classify_job("Forklift Operator", "Hayward, CA", "Bay Metal Service Center", "Operate forklifts and stage bar stock.")
tier23_costco = scout.classify_job("Forklift Operator", "Hayward, CA", "Costco Wholesale", "Operate forklifts to load and move pallets. Day shift 6am-2:30pm.")
tier4_3pl = scout.classify_job("Forklift Operator", "Oakland, CA", "FastTrack 3PL Logistics", "Operate forklifts to load trucks. Day shift 7am-3:30pm.")
check("raw forklift & 3PL forklift allowed with Tier 1 (shop/MSC) > Tier 2/3 (Costco) > Tier 4 (3PL overflow)",
      tier1_msc is not None and tier23_costco is not None and tier4_3pl is not None
      and tier1_msc["score"] > tier23_costco["score"] > tier4_3pl["score"]
      and tier4_3pl["category"] == "forklift/tier4-3pl")
check("Amazon fulfillment & non-forklift package slingers excluded",
      scout.classify_job("Forklift Operator", "Hayward, CA", "Amazon Fulfillment Center", "Operate forklifts.") is None
      and scout.classify_job("Warehouse Associate", "Hayward, CA", "FastTrack 3PL Logistics", "Pick and pack orders on foot.") is None)
check("2nd shift excluded",
      scout.classify_job("CNC Operator - 2nd Shift", "Hayward, CA", "MedCo") is None)
check("non-East-Bay excluded",
      scout.classify_job("CNC Machinist", "Austin, TX", "MedCo") is None)
check("9am-6pm shift in body excluded (Laney conflict)",
      scout.classify_job("Warehouse Shipping & Receiving Staff", "Fremont, CA", "Craigslist East Bay (Labor/Forklift)",
                         body="Work hours: Mon-Fri: 9:00 am - 6:00 pm. Forklift and manufacturing.") is None)
spanish_body = (
    "Estamos buscando un operador de máquina CNC para trabajar en una empresa que fabrica muebles. "
    "Se requiere experiencia previa y capacidad para leer planos. Envíe su nombre y experiencia laboral."
)
english_body = "Operate a forklift and stage materials for the production team. Day shift 7am to 3:30pm."
for schedule in (
    "Tuesday through Friday - 7:30 am to 5:30.",
    "Shift ends at 5:30 p.m.",
    "Hours 07:30–17:30.",
    f"{'Production duties. ' * 80} Shift: 7:30–5:30",
):
    check(f"late finish excluded: {schedule[-55:]}",
          scout.classify_job("Handyman, Installers , Sheet metal", "Hayward", "Belaire", schedule) is None)
for schedule in ("7:30 am to 5:25 pm", "5:30 am to 2 pm", "1:30 am to 5:30 am"):
    check(f"schedule without a late finish stays eligible: {schedule}",
          scout.classify_job("Forklift Operator", "Hayward", "Bay Metal Fabrication", schedule) is not None)
check("Spanish-only job description excluded even with English title",
      scout.classify_job("CNC Machine Operator", "Oakland", "Bay Fab", spanish_body) is None)
check("bilingual description stays eligible",
      scout.classify_job("Operador CNC", "Oakland", "Bay Fab", f"{spanish_body}\n{english_body}") is not None)
alternate_hours = "Day shift: 8:00 AM – 4:30 PM\nSwing shift: 2:00 PM – 10:30 PM"
check("explicit day shift stays eligible when swing is separately offered",
      scout.day_schedule("Material Handler", alternate_hours) == ("8:00 AM – 4:30 PM", 16 * 60 + 30))
check("rotating day and swing job stays excluded",
      scout.day_schedule("Material Handler", f"{alternate_hours}\nMust work both shifts.") is None)
check("a separately advertised 5:30 PM day shift stays excluded",
      scout.day_schedule("Material Handler", alternate_hours.replace("4:30 PM", "5:30 PM")) is None)
check("mixed shifts with ambiguous daytime hours stay excluded",
      scout.day_schedule("Material Handler", "Day shift or swing shift; 8 to 10 hours.") is None)
check("implicit 6 PM and afternoon-to-midnight finishes stay excluded",
      scout.day_schedule("Material Handler", "Shift: 8am to 6:00") is None
      and scout.day_schedule("Material Handler", "Schedule: 3:30 PM to 12:10 AM") is None)

dated_today = scout.now_pt("2026-12-12")
check("ATS postings have no age cap while optional max_days enforces 29-day window",
      scout.recent_posting("2026-09-21", dated_today)
      and scout.recent_posting("2026-11-13", dated_today, max_days=29)
      and not scout.recent_posting("2026-11-12", dated_today, max_days=29))
check("postings with missing dates are unverified",
      not scout.recent_posting(None, dated_today))
hybrid_body = (
    "Responsibilities:\nOperate forklifts to move sheet metal.\n"
    "Stage materials and fixtures for the production line.\nReceive shipments and unload trucks.\n"
    "Qualifications:\nExperience operating CNC mills preferred."
)
hybrid_fit = scout.classify_job("Stockroom Clerk", "Hayward", "Bay Fab", hybrid_body)
generic_fit = scout.classify_job("Material Handler", "Hayward", "Bay Metal Fabrication", "Count boxes. Forklift certification preferred.")
check("stockroom title qualifies when duties are in production (Tier C safety net)",
      hybrid_fit is not None and hybrid_fit["tier"] == "C")
check("hybrid lift and shop-floor duties outrank a certification mention",
      hybrid_fit["score"] > generic_fit["score"] and generic_fit["duty_score"] == 0)
check("qualifications do not claim machine tool experience as an actual duty",
      "Run shop equipment or work directly on parts" not in hybrid_fit["duties"])
operator_fit = scout.classify_job(
    "Operator", "Fremont", "Machine shop",
    "Run CNC mills and deburr the parts. Learn setups and tooling alongside experienced machinists.",
)
check("an operator title needs evidenced shop duties, and hands-on training counts",
      operator_fit is not None and "Learn setup, tooling, or machining on the job" in operator_fit["duties"]
      and scout.classify_job("Operator", "Fremont", "Machine shop", "Answer calls and greet customers.") is None)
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
cl_parsed = scout.parse_craigslist_html(sample_cl_html, "Craigslist East Bay (Mfg)", fetch_body=lambda _: english_body)
check("Craigslist parser keeps 1st-shift Hayward forklift and drops swing shift",
      len(cl_parsed) == 1 and cl_parsed[0]["source"] == "craigslist" and "Forklift" in cl_parsed[0]["title"])
cl_filtered = scout.parse_craigslist_html(
    sample_cl_html,
    "Craigslist East Bay (Mfg)",
    fetch_body=lambda _u: "Work hours: Mon-Fri 9:00 am - 6:00 pm",
)
check("Craigslist body fetch drops 9am-6pm posting", len(cl_filtered) == 0)
check("Craigslist skips postings whose full description is unavailable",
      not scout.parse_craigslist_html(sample_cl_html, "Craigslist East Bay (Mfg)", fetch_body=lambda _u: ""))

# The online sources must supply their description to the same screen.
def source_fixture(title, body, index):
    url = f"https://example.test/{index}"
    today = scout.now_pt()
    return (
        {"title": title, "location": {"name": "Oakland"}, "absolute_url": url,
         "content": f"&lt;p&gt;{body}&lt;/p&gt;", "updated_at": today.isoformat()},
        {"text": title, "categories": {"location": "Oakland"}, "hostedUrl": url,
         "lists": [{"content": f"<li>{body}</li>"}], "createdAt": int(today.timestamp() * 1000)},
        {"title": title, "location": "Oakland", "jobUrl": url, "descriptionPlain": body,
         "publishedAt": today.isoformat()},
    )


gh, lever, ashby = zip(
    source_fixture("Forklift Operator", "Schedule 7:30 am to 5:30", "late"),
    source_fixture("CNC Machine Operator", spanish_body, "spanish"),
    source_fixture("Forklift Operator", english_body, "day"),
)
with (
    patch.object(scout, "GREENHOUSE_BOARDS", [("test", "Greenhouse")]),
    patch.object(scout, "LEVER_BOARDS", [("test", "Lever")]),
    patch.object(scout, "ASHBY_BOARDS", [("test", "Ashby")]),
    patch.object(scout, "CRAIGSLIST_BOARDS", []),
    patch.object(scout, "WORKDAY_BOARDS", []),
    patch.object(scout, "BAMBOOHR_BOARDS", []),
    patch.object(scout, "EXPRESS_BOARDS", []),
    patch.object(scout, "_http_json", side_effect=[
        {"jobs": gh},
        [{**j, "hostedUrl": j["hostedUrl"] + "/lever"} for j in lever],
        {"jobs": [{**j, "jobUrl": j["jobUrl"] + "/ashby"} for j in ashby]},
    ]) as source_requests,
):
    source_matches = scout.fetch_online_jobs(scout.now_pt())
check("Greenhouse requests full descriptions", source_requests.call_args_list[0].args[0].endswith("?content=true"))
check("all ATS sources retain early forklift jobs and reject late or Spanish-only postings",
      {j["url"] for j in source_matches} == {
          "https://example.test/day", "https://example.test/day/lever", "https://example.test/day/ashby",
      })

with patch.object(scout, "_http_json", side_effect=[
    {"result": [{"id": 42, "jobOpeningName": "Stockroom Clerk", "location": {"city": "Hayward", "state": "CA"}}]},
    {"result": {"jobOpening": {"jobOpeningStatus": "Open", "datePosted": "2026-11-13",
                               "description": f"<p>{hybrid_body}</p>"}}},
]):
    bamboo = list(scout.fetch_bamboohr_records("factory", dated_today))
check("BambooHR returns full duties from an active listing at the inclusive 29-day limit",
      len(bamboo) == 1 and bamboo[0][1] == "Hayward, CA" and "Operate forklifts" in bamboo[0][3])

workday_page = {"jobPostings": [
    {"title": "Material Handler (Day Shift)", "locationsText": "Fremont, CA",
     "externalPath": "/job/handling", "postedOn": "Posted 22 Days Ago"},
    {"title": "Material Handler", "locationsText": "Fremont, CA",
     "externalPath": "/job/old", "postedOn": "Posted 30+ Days Ago"},
]}
workday_info = {"jobPostingInfo": {"startDate": "2026-11-20", "location": "Fremont, CA",
                                  "jobDescription": hybrid_body, "externalUrl": "https://example.test/handling"}}
with patch.object(scout, "_http_json", side_effect=[workday_page, workday_info, {}, {}, {}]) as workday_http:
    workday = list(scout.fetch_workday_records("https://example.test", dated_today))
check("Workday resolves the recent listed role and skips fetching the expired candidate",
      len(workday) == 1 and workday[0][2] == "https://example.test/handling" and workday_http.call_count == 5)

express_index = '<h3><a href="https://example.test/job-detail?jobId=42">Material Handler</a></h3>'
express_page = (
    '<script type="application/ld+json">{"@type":"JobPosting","datePosted":"11/30/2026",'
    '"jobLocation":{"address":{"addressLocality":"Hayward","addressRegion":"CA"}},'
    '"description":"Operate forklifts on a production line."}</script>'
)
with patch.object(scout, "_http_text", side_effect=[express_index, express_page]):
    express = list(scout.fetch_express_records("test", dated_today))
check("Express uses the live requisition description and structured date",
      len(express) == 1 and express[0][2] == "https://jobs.expresspros.com/job/42")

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
    patch.object(scout, "WORKDAY_BOARDS", []),
    patch.object(scout, "BAMBOOHR_BOARDS", []),
    patch.object(scout, "EXPRESS_BOARDS", []),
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
    {"id": f"job-{i}", "kind": "online", "source": "greenhouse", "title": f"Forklift Helper {i}",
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

check("silence on ITAR is eligible", scout.permitted(fake_online[0], fri))
check("no proof requirement for local listings", scout.permitted({**fake_online[0], "source": "craigslist"}, fri))
for company in ("Machina Labs", "Xometry", "Example Defense", "A&D Precision — High-Mix Machining (Fremont)"):
    check("excluded employer overrides neutral posting " + company,
          not scout.permitted({**fake_online[0], "company": company, "score": 1000}, fri))
with patch.object(scout, "_http_text", side_effect=["We serve the military.", "We build factories.", OSError()]):
    flags = [scout.advertises_defense("Flex") for _ in range(3)]
check("company claims count, missing evidence does not", flags == [True, False, False])
check("company defense marketing excludes neutral posting", not scout.permitted({**fake_online[0], "defense_marketing": True}, fri))
direct_body = "Run CNC mills and assist with setups.\nWe are not ITAR-registered."
fit = scout.classify_job("Operator", "Fremont", "Example", direct_body)
live = scout.online_job("ashby", "ab-", "Operator", "Fremont", "Example", "https://example.test/job", fit)
check("direct employer explicit non-registration accepted", scout.permitted(live, scout.now_pt()))
check("contradictory statement overrides", not scout.classify_job("Operator", "Fremont", "Example",
      direct_body + "\nITAR compliance required."))
check("no requirement for a position is not site clearance", not scout.NON_REGISTRATION.search("No ITAR required."))
clerk = scout.classify_job("Shipping and Receiving Clerk", "Fremont", "Machine Shop",
    "Operate forklifts to unload trucks. Receive shipments and tooling. First shift.")
operator = scout.classify_job("Operator", "Fremont", "Machine Shop",
    "Run CNC mills. Inspect parts. Learn setups and tooling alongside machinists.")
handler = scout.classify_job("Material Handler", "Fremont", "Machine Shop", hybrid_body)
check("setup-adjacent operator and hybrid handler outrank dock shipping",
      operator["score"] > clerk["score"] and handler["score"] > clerk["score"]
      and operator["tier"] == "B" and handler["tier"] == "C")
check("standing cap is seven", scout.MAX_ITEMS == 7)
check("South Bay manufacturing searched", "sby/mnu" in dict(scout.CRAIGSLIST_BOARDS))
ads = [{**fake_online[i], "url": f"https://www.craigslist.org/view/d/santa-clara-deburr/{i}",
        "source": "craigslist", "posted_timestamp": t} for i,t in enumerate((1000,1071,2000))]
def pick_ads(records):
    return scout.select_daily_items(ads, {"items": records}, sat, setup_tasks=[])
check("near-simultaneous duplicate retains stronger ad", pick_ads({}) == [ads[0], ads[2]])
check("completed duplicate stays hidden", pick_ads({"job-0": {**ads[0], "status":"done"}}) == [ads[2]])
fri_items = scout.select_daily_items(fake_online, empty_state, fri, cfg=test_cfg)
fri_ids = [i["id"] for i in fri_items]
check("weekday hard cap <= 7 items", 2 <= len(fri_items) <= 7)
check("weekday <= 60 min", sum(i["est_min"] for i in fri_items) <= 60)
check("Friday includes Aerotek, CEG and PeopleReady without Express",
      {"setup-aerotek-phone", "setup-ceg-onboard", "setup-peopleready-screen"}.issubset(set(fri_ids)) and "setup-express-onboard" not in fri_ids
      and fri_ids.index("setup-ceg-onboard") < fri_ids.index("setup-peopleready-screen")
      and "setup-peopleready-onboard" not in fri_ids)
check("walk-in reminder NOT shown before Dec 17", "reminder-walkins-2026-12-17" not in fri_ids)

thu17_items = scout.select_daily_items(fake_online, empty_state, thu17, cfg=test_cfg)
check("walk-in reminder stays paused on Dec 17",
      not any(i["id"] == "reminder-walkins-2026-12-17" for i in thu17_items))

sat_items = scout.select_daily_items(fake_online, empty_state, sat, cfg=test_cfg)
check("Saturday has 0 phone calls / warm leads",
      all(i["kind"] not in ("call", "warm") and not i.get("weekday_only") for i in sat_items))
check("Saturday cap <= 7 items and <= 60 min",
      2 <= len(sat_items) <= 7 and sum(i["est_min"] for i in sat_items) <= 60)

for day in (fri, thu17, scout.now_pt("2026-12-21")):
    check("no cold calls, even with no other leads", not scout.select_daily_items(
        [], empty_state, day, setup_tasks=[], warm_leads=[], cfg=test_cfg))
check("no cold calls via email bypass", not scout.permitted(scout.DEFAULT_SHOP_TARGETS[0], fri))

wed = scout.now_pt("2026-12-16")  # Wednesday
wed_items = scout.select_daily_items(fake_online, empty_state, wed, cfg=test_cfg)
check("Wednesday behaves as normal weekday (2..7 items, <=60m)",
      2 <= len(wed_items) <= 7 and sum(i["est_min"] for i in wed_items) <= 60)

# 2a-bis. Online leads rank by evidence and schedule rather than role title family.
mixed_online = (
    [{"id": f"a-{i}", "kind": "online", "tier": "A", "title": f"Forklift {i}", "company": "Co (Oakland, CA)",
      "action": "Apply", "resume": "Manufacturing", "est_min": 6, "url": f"https://ex.com/a{i}", "score": 80 - i} for i in range(5)]
    + [{"id": f"b-{i}", "kind": "online", "tier": "B", "title": f"Shop Helper {i}", "company": "Co (Oakland, CA)",
        "action": "Apply", "resume": "Machining", "est_min": 6, "url": f"https://ex.com/b{i}", "score": 70 - i} for i in range(5)]
    + [{"id": f"c-{i}", "kind": "online", "tier": "C", "title": f"CNC Operator {i}", "company": "Co (Oakland, CA)",
        "action": "Apply", "resume": "Machining", "est_min": 6, "url": f"https://ex.com/c{i}", "score": 50 - i} for i in range(3)]
)
mixed_pick = scout.select_daily_items(mixed_online, empty_state, sat, setup_tasks=[], warm_leads=[], shop_targets=[])
tier_counts = {t: sum(1 for i in mixed_pick if i.get("tier") == t) for t in ("A", "B", "C")}
check("7-item online pool selects the seven highest scores",
      tier_counts == {"A": 5, "B": 2, "C": 0})
c_overflow_pick = scout.select_daily_items(mixed_online[:2] + mixed_online[5:6] + mixed_online[10:], empty_state, sat, setup_tasks=[], warm_leads=[], shop_targets=[])
check("lower-scoring CNC jobs fill available slots",
      sum(1 for i in c_overflow_pick if i.get("tier") == "C") == 3 and len(c_overflow_pick) == 6)
best_cnc = {**mixed_online[10], "score": 120}
shop_pick = scout.select_daily_items(mixed_online[:10] + [best_cnc], empty_state, sat,
                                    setup_tasks=[], warm_leads=[], shop_targets=[])
check("high-value shop duties can outrank the forklift title tier",
      shop_pick[0]["id"] == best_cnc["id"])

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
try:
    scout.render_email(fake_online[:8], cfg, fri)
except ValueError:
    check("manual email cannot exceed seven", True)
else:
    check("manual email cannot exceed seven", False)
subj, html_body, text_body = scout.render_email(fri_items, cfg, fri)
check("email inherits text and background together", all(x not in html_body for x in ("color:", "background:", "bgcolor=", "color-scheme")))
check("non-forklift distribution roles without production evidence excluded",
      scout.classify_job("Material Handler", "Fremont", "Express",
          "Pick orders and organize inventory for distribution.\nQualifications:\nManufacturing experience preferred.") is None
      and scout.classify_job("Shipping and Receiving Clerk", "Fremont", "Express",
          "Pack boxes and print shipping labels.\nQualifications:\nManufacturing experience preferred.") is None)
check("raw distribution forklift passes when forklift operation is an actual duty",
      scout.classify_job("Warehouse Forklift", "Fremont", "Express",
          "Operate forklifts and pallet jacks. Pick orders and organize inventory for distribution.") is not None)
check("Hayward production staging retained", scout.classify_job("Material Handler", "Hayward", "Express",
    "Stage raw materials to support production schedules. Operate forklifts.") is not None)
direct = [{**job, "employer": "Shop A" if i < 4 else "Shop B"} for i, job in enumerate(fake_online[:5])]
digest = scout.select_daily_items(direct[::-1], empty_state, sat, setup_tasks=[])
check("top role per direct employer", [j["id"] for j in digest] == ["job-0", "job-4"])
job_id = "11111111-2222-3333-4444-555555555555"
site = "Foundational Industries (Fremont, CA)"
roles = [{**fake_online[i], "company": site, "employer": "Foundational Industries",
          "url": scout.FOUNDATIONAL_BOARD + job_id, "title": title}
         for i, title in enumerate(("Material Handler", "Operator", "Shipping and Receiving Clerk", "Deburr Technician"))]
allowed = scout.select_daily_items(roles, empty_state, fri, setup_tasks=[], warm_leads=[], shop_targets=[])
check("only two requested Foundational roles", allowed == roles[:2])
_, markup, plain = scout.render_email(allowed, cfg, fri)
check("both email versions keep the board space out of the link",
      all("/apply/" + job_id in body and "%20" not in body for body in (markup, plain)))
express_job = {**fake_online[0], "source": "express", "url": "https://jobs.expresspros.com/job/14623126"}
for blocked in [express_job, roles[2]]:
    try:
        scout.render_email([blocked], cfg, fri)
    except ValueError:
        check("manual resend cannot bypass policy", True)
    else:
        check("manual resend cannot bypass policy", False)
check("Express sourcing paused", not scout.EXPRESS_BOARDS and not scout.permitted(express_job, fri))
sent_state = {"items": {"setup-express-onboard": {"resume_sent": True, "status": "snoozed", "snooze_until": "2026-12-14"}}}
monday = scout.select_daily_items([], sent_state, scout.now_pt("2026-12-14"), cfg=test_cfg)
check("after resume submission the reminder follows up", any(i["title"] == "Follow up with Express Fremont" for i in monday))
check("Monday contact contains no Express posting", all("14623126" not in str(i) for i in monday))
for day in ("2026-12-12", "2026-12-13", "2026-12-15"):
    check("no premature or late Express reminder " + day, all("express" not in i["id"] for i in
          scout.select_daily_items([express_job], sent_state, scout.now_pt(day), cfg=test_cfg)))
check("email has clickable tel: link", 'href="tel:5102379470"' in html_body)
check("email has verbatim Say: script", "<strong>Say:</strong>" in html_body and 'Say: "' in text_body)
check("email has Done links", ">Done</a>" in html_body and "/act?" in html_body)
check("email has Snooze links", ">Snooze</a>" in html_body and "/snooze?" in html_body)
check("email has Skip links", ">Skip</a>" in html_body)
check("email has checklist link", "/list?" in html_body)
check("email omits status/progress report", "progress report" not in html_body.lower() and "waiting on reply" not in html_body.lower())

# Guard the commute boundary at discovery, filtering, selection and final rendering.
import discovery
import json
for town in ("Santa Clara", "Milpitas", "North San Jose", "San José", "Sunnyvale",
             "Fremont / Milpitas", "San Francisco", "Fremont, NE", "Newark, New Jersey"):
    check("outside corridor: " + town, not scout.local_job_location(town)
          and not scout.permitted({**fake_online[0], "location": town}, fri))
for town in (*discovery.CITIES, "Warm Springs", "Albany", "El Cerrito"):
    check("inside corridor: " + town, scout.local_job_location(town + ", CA"))
check("Fremont in URL cannot override Santa Clara job",
      not scout.parse_craigslist_html(sample_cl_html.replace("hayward / castro valley", "Santa Clara"), "Craigslist",
                                     lambda _: english_body))
check("ambiguous regional address needs exact site",
      not scout.local_job_location(scout.resolve_posting_location("San Francisco Bay Area", "Our clients are in Oakland.")))
check("conflicting worksite rejected", not scout.classify_job(
    "Material Handler", "Fremont", "Steel Mill", "Location: Milpitas, CA\n" + english_body))
check("CNC maintenance is outside role scope", not scout.classify_job(
    "CNC Machine Maintenance Technician", "Union City", "Factory", "Repair machine tools."))
check("job missing from latest refresh drops out of reserve",
      not scout.reserve_for([], {"items": {}, "reserve":{"old":fake_online[0]}}, fri))
recent = {"items":{"job-0":{**fake_online[0],"status":"pending","last_shown_at":"2026-12-11T18:00:00Z"}}}
check("new leads outrank repeats and yesterday stays off", [j["id"] for j in
      scout.select_daily_items(fake_online[:2], recent, sat, setup_tasks=[])] == ["job-1"])
check("inventory omits sent, blocked and invitation items",
      list(scout.reserve_for(fake_online[:2]+[{**fake_online[2],"invited":True},
            {**fake_online[3],"location":"Santa Clara"}], recent, sat)) == ["job-1"])
check("standing invitations are not capped at two",
      len(scout.select_daily_items([{**j,"invited":True} for j in fake_online], empty_state,sat,setup_tasks=[]))==min(len(fake_online), scout.MAX_ITEMS))
check("login-wall portals are blocked by permitted()",
      not scout.permitted({**fake_online[0], "source": "workday", "url": "https://synnex.wd5.myworkdayjobs.com/hyvecareers/job/1"}, sat)
      and not scout.permitted({**fake_online[0], "url": "https://careers.mizuhosi.com/job/Union-City-Material-Handler-CA-94587/1423762100/"}, sat)
      and not scout.permitted({**fake_online[0], "url": "https://acme.taleo.net/careersection/job/1"}, sat)
      and not scout.permitted({**fake_online[0], "url": "https://careers-acme.icims.com/jobs/1"}, sat)
      and scout.permitted({**fake_online[0], "url": "https://boards.greenhouse.io/acme/jobs/1"}, sat))
check("explicit intake only", not list(discovery.intake(scout,discovery.EFCO,"Contact us",sat)))
check("walk-ins and phone calls remain hidden on weekends",
      not scout.permitted({"id":"setup-other","kind":"setup","phone":"555"},sat))
check("public aggregator names only",
      list(discovery.aggregator_names(scout, '<li><h4 class="base-search-card__subtitle"><a>ACME Inc</a></h4><span class="job-search-card__location">Oakland, CA</span></li>')) == ["acme"])
check("directory extracts official site", list(discovery.directory_page(
      '<article class="biz"><h3>Machining LLC</h3><p>Park, Fremont, CA 94538</p><a href="http://example.com" rel="nofollow">Website</a></article>',
      "Fremont", "directory"))[0]["site"]=="https://example.com")
boards = discovery.linked_boards([{"name":"Example","info":{"boards":[
    "https://example.bamboohr.com/jobs/","https://jobs.ashbyhq.com/Example",
    "https://boards.greenhouse.io/embed/job_board/js?for=silananotechnologies",
    "https://recruiting.paylocity.com/recruiting/jobs/All/0826371d-4874-445c-9ec6-e5d359f4b3d7/Golden-State-Assembly-LLC",
    "https://test.wd2.myworkdayjobs.com/en-US/Example", "https://example.org/unknown/"]}}])
check("recognized zero-login careers platforms become searchable and workday is skipped",
      "example" in boards["bamboohr"] and "Example" in boards["ashby"]
      and "silananotechnologies" in boards["greenhouse"]
      and any("Golden-State-Assembly-LLC" in k for k in boards["paylocity"])
      and "workday" not in boards)
check("direct HR email careers page produces zero-login invited action",
      len(discovery.email_intake(scout, "Applied Ceramics", "Fremont", "https://www.appliedceramics.net/about/careers/",
                                 '<html><body>Apply now! Send resume to <a href="mailto:hr@apceramics.com">hr@apceramics.com</a></body></html>')) == 1
      and not discovery.email_intake(scout, "Defense Co", "Fremont", "https://defense.example/careers",
                                     '<html><body>ITAR-registered. Send resume to <a href="mailto:hr@defense.example">hr</a></body></html>'))
pl_list = '<script>window.pageData = ' + json.dumps({"Jobs": [
    {"JobId": 123, "JobTitle": "Production Worker", "PublishedDate": "2026-12-01T10:00:00-06:00",
     "JobLocation": {"City": "Hayward", "State": "CA"}}
]}) + ';</script>'
pl_detail = '<script type="application/ld+json">' + json.dumps({"@type": "JobPosting", "description": english_body}) + '</script>'
with patch.object(scout, "_http_text", side_effect=[pl_list, pl_detail]):
    pl_recs = list(scout.fetch_paylocity_records("https://recruiting.paylocity.com/recruiting/jobs/All/abc/Test", sat))
check("Paylocity extractor parses window.pageData and detail JSON-LD",
      len(pl_recs) == 1 and pl_recs[0][0] == "Production Worker" and "Details/123" in pl_recs[0][2])
def vacancy(city, date, text):
    item = {"@type":"JobPosting", "datePosted":date, "title":"Material Handler",
            "jobLocation":{"address":{"addressLocality":city,"addressRegion":"CA"}}, "description":text}
    markup = '<script type="application/ld+json">' + json.dumps(item) + '</script>'
    return list(discovery.postings(scout,"Example","https://example.org/jobs/1",markup,sat))
check("employer postings require a valid date, local site and qualified duties",
      len(vacancy("Newark","2026-12-11",english_body)) == 1
      and not vacancy("Milpitas","2026-12-11",english_body)
      and len(vacancy("Hayward","2026-10-01",english_body)) == 1
      and not vacancy("Hayward","2026-12-11",english_body + " ITAR"))

# Exercise weekly refresh, daily batch rotation and public-source failures offline.
def fixture_page(address):
    if "indeed.com/" in address or "linkedin.com/" in address:
        raise OSError("rate limit")
    if address == discovery.QUARTZ:
        return address, "Fremont, CA currently looking for a CNC Saw Operator, email hr@haywardquartz.com"
    if address == discovery.EFCO:
        return address, "Oakland, CA will train in metal fabrication, fill out a form"
    return address, "<html></html>"

fixture_rows = [{"site":f"https://fabrication-{n}.example.org", "name":f"Metal Fabrication {n}",
                 "city":"Fremont"} for n in range(90)]
with patch.object(discovery, "directory", return_value=fixture_rows) as fetch_directory:
    daily_stats = {}
    actions = discovery.discover(scout, sat, daily_stats, get=fixture_page)
    check("named position intake survives unavailable aggregators (generic forms excluded)",
          len(actions)==1 and actions[0]["title"]=="CNC Saw Operator"
          and daily_stats["linkedin"]["err"] and "indeed" not in daily_stats)
    check("thin reserve expands discovery", daily_stats["directory"]["ok"]==60)
    discovery.discover(scout, sun, daily_stats, low=False, get=fixture_page)
    check("rotate without reloading directory daily", daily_stats["directory"]["ok"]==36
          and fetch_directory.call_count==1)
    check("rotate to unreached employers", all(row.get("checked") for row in json.loads(
        (scout.STATE_DIR / "employers.json").read_text())["employers"]))
    discovery.discover(scout, scout.now_pt("2026-12-19"), daily_stats, get=fixture_page)
    check("weekly directory replenishment", fetch_directory.call_count==2)
check("Fremont employer name can contain South Bay",
      scout.permitted({**fake_online[0],"company":"South Bay Solutions (Fremont, CA)"},sat))
with patch.object(scout, "fetch_online_jobs", return_value=[fake_online[0].copy()]), \
        patch.object(discovery, "discover", return_value=[{**fake_online[0],"id":"same-job",
            "url":fake_online[0]["url"]+"?utm_source=test"}]):
    check("avoid duplicate redirects across sources",len(scout.candidate_pool(sat,{},False))==1)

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

    try:
        urllib.request.urlopen(scout.email_link(local_cfg, roles[0]["url"]))
    except urllib.error.HTTPError as exc:
        check("stale application URL held", exc.code == 410)
    else:
        check("stale application URL held", False)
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

# 8. One-time delivery waits for the requested time and records an idempotent receipt.
target = dated_today.replace(hour=17, minute=0)
delivery_state = {"items": {}}
with (
    patch.object(scout, "state_lock", return_value=nullcontext()),
    patch.object(scout, "load_state", return_value=delivery_state),
    patch.object(scout, "load_or_init_config", return_value=cfg),
    patch.object(scout, "save_state"),
    patch.object(scout, "candidate_pool", return_value=[]),
    patch.object(scout, "select_daily_items", return_value=[]),
    patch.object(scout, "record_run_metrics"),
    patch.object(scout.time, "time", side_effect=[target.timestamp() - 2, target.timestamp(), target.timestamp()]),
    patch.object(scout.time, "sleep") as scheduled_sleep,
    patch.object(scout, "send_resend_email", return_value=True) as scheduled_send,
):
    first = scout.run_daily(send_at=target, delivery_key="test-delivery", send_empty=True)
    second = scout.run_daily(send_at=target, delivery_key="test-delivery", send_empty=True)
check("scheduled send waits for the target and sends an explicit empty digest",
      first == 0 and scheduled_sleep.call_args.args == (2,)
      and "No eligible" in scheduled_send.call_args.args[2])
check("one-time email receipt prevents resending on an invocation retry",
      second == 0 and scheduled_send.call_count == 1 and "test-delivery" in delivery_state["deliveries"])

# 9. Calendar-day 3-day cooldown ignores timer jitter (57s shy of 72h still resurfaces).
jitter_now = dt.datetime(2026, 12, 17, 7, 30, 21, tzinfo=scout.PT)
check("3-day cooldown uses calendar days despite 57s timer jitter",
      scout._days_since("2026-12-14T15:31:18Z", jitter_now) == 3
      and scout._days_since("2026-12-15T15:31:14Z", jitter_now) == 2)

# 10. Empty/error runs email by default with source error details and fatal errors.
def _pool_with_err(now_dt, stats, persist):
    stats["linkedin"] = {"ok": 0, "err": 1, "hits": 0}
    stats["greenhouse"] = {"ok": 22, "err": 0, "hits": 0}
    return []

with (
    patch.object(scout, "state_lock", return_value=nullcontext()),
    patch.object(scout, "load_state", return_value={"items": {}}),
    patch.object(scout, "load_or_init_config", return_value=cfg),
    patch.object(scout, "save_state"),
    patch.object(scout, "candidate_pool", side_effect=_pool_with_err),
    patch.object(scout, "select_daily_items", return_value=[]),
    patch.object(scout, "record_run_metrics"),
    patch.object(scout, "send_resend_email", return_value=True) as err_send,
):
    rc_err = scout.run_daily(override_date="2026-12-17")
check("empty run with scraper errors emails by default and lists failing sources",
      rc_err == 0 and err_send.call_count == 1
      and "source errors" in err_send.call_args.args[0]
      and "linkedin (1 err, 0 ok)" in err_send.call_args.args[2])

with (
    patch.object(scout, "load_or_init_config", return_value=cfg),
    patch.object(scout, "candidate_pool", side_effect=RuntimeError("boom")),
    patch.object(scout, "send_resend_email", return_value=True) as fatal_send,
):
    rc_fatal = scout.run_daily(override_date="2026-12-17")
check("fatal error in run_daily emails error notice and returns 1",
      rc_fatal == 1 and fatal_send.call_count == 1
      and "(error)" in fatal_send.call_args.args[0]
      and "RuntimeError: boom" in fatal_send.call_args.args[2])

# 11. Simple zero-login web application forms are accepted; login & newsletter forms rejected.
simple_form_html = """<html><body><h1>Careers</h1><p>Apply now for open positions.</p>
<form action="/apply"><input type="text" name="name"><input type="email" name="email">
<input type="file" name="resume"><button type="submit">Apply</button></form></body></html>"""
login_form_html = """<html><body><h1>Careers</h1><p>Apply now for open positions.</p>
<form action="/login"><input type="email" name="email"><input type="password" name="pw">
<button type="submit">Sign In</button></form></body></html>"""
newsletter_html = """<html><body><h1>Careers</h1><p>Hiring soon.</p>
<form action="/subscribe"><input type="text" name="name"><input type="email" name="email">
<button type="submit">Subscribe</button></form></body></html>"""
wf_ok = discovery.web_form_intake(scout, "Acosta Mfg", "San Leandro", "https://acostamfg.com/careers", simple_form_html)
wf_login = discovery.web_form_intake(scout, "Portal Corp", "Fremont", "https://portal.example/careers", login_form_html)
wf_news = discovery.web_form_intake(scout, "News Corp", "Fremont", "https://news.example/careers", newsletter_html)
check("simple zero-login web application form produces invited action",
      len(wf_ok) == 1 and wf_ok[0]["title"] == "Simple online application form")
check("password/login web form is rejected", len(wf_login) == 0)
check("non-application newsletter form is rejected", len(wf_news) == 0)

# 12. Systems roles paused, Maintenance Mechanic excluded, metal service centers boosted & seeded.
check("Systems software roles blocked by permitted() while SYSTEMS_ROLES is False",
      not scout.permitted({
          "kind": "online", "source": "greenhouse", "resume": "Systems",
          "location": "US Remote", "company": "Natera (US Remote)",
          "title": "Forward Deployed AI Solutions Engineer", "url": "https://job-boards.greenhouse.io/natera/jobs/1",
      }, dated_today))
hybrid_sys = scout.classify_job(
    "CNC Operator & Manufacturing Systems Technician", "Fremont, CA", "Bay Precision",
    "Run CNC mill setups, workholding fixtures, and automate shop-floor cell workflows."
)
check("hybrid CNC + Systems role stays Machining Tier A and passes permitted()",
      hybrid_sys is not None and hybrid_sys["resume"] == "Machining" and hybrid_sys["tier"] == "A"
      and scout.permitted({
          "kind": "online", "source": "greenhouse", "resume": hybrid_sys["resume"],
          "location": "Fremont, CA", "company": "Bay Precision (Fremont, CA)",
          "title": "CNC Operator & Manufacturing Systems Technician", "url": "https://job-boards.greenhouse.io/bay/jobs/1",
      }, dated_today))
check("Maintenance Mechanic excluded from job classification",
      scout.classify_job("Maintenance Mechanic", "Oakland, CA", "EBMUD", "Repair pumps and valves.") is None)
msc_fit = scout.classify_job("Forklift Operator", "Hayward, CA", "Bay Metal Service Center", "Stage production parts.")
gen_fit = scout.classify_job("Forklift Operator", "Hayward, CA", "Acme Manufacturing", "Stage production parts.")
check("metal service center forklift outranks generic manufacturing forklift",
      msc_fit is not None and gen_fit is not None and msc_fit["score"] > gen_fit["score"])
seeded = discovery.directory(lambda *a, **kw: "")
check("curated East Bay metal service centers are seeded in directory()",
      any(r["name"] == "Alco Iron & Metal" for r in seeded)
      and any(r["name"] == "EMJ Metals" for r in seeded))

# 13. 10s timeout default and JS-shell rendering detection.
import inspect
check("public_page defaults to 10s timeout",
      inspect.signature(discovery.public_page).parameters["timeout"].default == 10)
check("needs_js_render detects empty Angular/React shells",
      discovery.needs_js_render("<html><body><app-root></app-root><script src='main.js'></script></body></html>")
      and discovery.needs_js_render("<html><body><div id='root'></div></body></html>"))
check("needs_js_render skips populated static HTML",
      not discovery.needs_js_render("<html><body><div id='root'>" + ("CNC machinist job " * 30) + "</div></body></html>"))

# 14. Generic intake disabled in employer_scan; Craigslist sub-regions & role regex fixes.
check("generic EFCO/MOSS interest forms are skipped by intake()",
      not list(discovery.intake(scout, discovery.EFCO, "Oakland, CA will train metal fabrication fill out", sat))
      and not list(discovery.intake(scout, discovery.MOSS, "Applications will be accepted", sat)))
_, scan_jobs = discovery.employer_scan(
    scout, {"name": "Acosta Mfg", "city": "San Leandro", "site": "https://acostamfg.com"}, sat,
    lambda u: (u, '<a href="/careers">Careers</a>') if u.endswith("acostamfg.com") else (u, simple_form_html),
)
check("employer_scan does not emit generic web_form_intake void listings", len(scan_jobs) == 0)
check("local_job_location accepts Craigslist sub-region labels like oakland west",
      scout.local_job_location("oakland west")
      and scout.local_job_location("oakland east")
      and scout.local_job_location("oakland downtown")
      and scout.local_job_location("berkeley north / hills")
      and not scout.local_job_location("Oakland County, MI"))
check("MFG_HANDLING_ROLE_RE matches spaced fork lift, plural warehouse associates, and mfg ops associate",
      scout.potential_role("FORK LIFT DRIVER NEEDED - FULL TIME")
      and scout.potential_role("WAREHOUSE ASSOCIATES - MORNING")
      and scout.potential_role("Manufacturing Operations Associate - Inventory, Shipping & RMA")
      and scout.potential_role("Lift Operator"))

# 15. Direct LinkedIn job postings parser + login-wall filter + duplicate description dedupe.
li_search_html = """<ul>
<li>
  <a class="base-card__full-link" href="https://www.linkedin.com/jobs/view/forklift-1?trk=public"></a>
  <h3 class="base-search-card__title">Forklift Operator - 1st Shift</h3>
  <h4 class="base-search-card__subtitle">Costco Wholesale</h4>
  <span class="job-search-card__location">Hayward, CA</span>
  <time datetime="2026-12-11"></time>
</li>
<li>
  <a class="base-card__full-link" href="https://www.linkedin.com/jobs/view/forklift-dup?trk=public"></a>
  <h3 class="base-search-card__title">Forklift Operator - 1st Shift</h3>
  <h4 class="base-search-card__subtitle">Costco Wholesale EMEA</h4>
  <span class="job-search-card__location">Hayward, CA</span>
  <time datetime="2026-12-11"></time>
</li>
<li>
  <a class="base-card__full-link" href="https://www.linkedin.com/jobs/view/forklift-wd?trk=public"></a>
  <h3 class="base-search-card__title">Forklift Operator</h3>
  <h4 class="base-search-card__subtitle">Workday Corp</h4>
  <span class="job-search-card__location">Fremont, CA</span>
  <time datetime="2026-12-11"></time>
</li>
</ul>"""
li_detail_ok = '<div class="show-more-less-html__markup">Operate a forklift on 1st shift 6:00 am to 2:30 pm.</div>'
li_detail_wd = '<code id="applyUrl"><!--"https://acme.wd5.myworkdayjobs.com/job/1"--></code>' + li_detail_ok
li_pages = {
    "https://www.linkedin.com/jobs/view/forklift-1": li_detail_ok,
    "https://www.linkedin.com/jobs/view/forklift-dup": li_detail_ok,
    "https://www.linkedin.com/jobs/view/forklift-wd": li_detail_wd,
}
li_jobs = discovery.fetch_linkedin_jobs(
    scout, li_search_html, dated_today, get=lambda u: (u, li_pages[u]), max_details=5, delay=0
)
check("LinkedIn direct postings keep valid East Bay forklift, dedupe identical copy, and skip Workday applyUrl",
      len(li_jobs) == 1 and li_jobs[0]["source"] == "linkedin"
      and li_jobs[0]["employer"] == "Costco Wholesale"
      and li_jobs[0]["url"] == "https://www.linkedin.com/jobs/view/forklift-1")

# 16. Counterbalance-only (reach truck excluded) and Tier 2 calm direct (Costco) > Tier 3 tempo (FreshPoint).
check("reach-truck postings excluded (counterbalance only)",
      scout.classify_job("Stand-Up Reach Truck Operator", "Hayward, CA", "Bay Warehouse", "Operate stand-up reach truck.") is None
      and scout.classify_job("Forklift Operator", "Hayward, CA", "Bay Warehouse", "Operate stand-up reach truck in narrow aisles.") is None
      and scout.classify_job("Forklift Operator", "Hayward, CA", "Bay Warehouse", "Operate sit-down counterbalance forklift (reach truck a plus).") is not None)
t2_costco = scout.classify_job("Forklift Operator", "Hayward, CA", "Costco Wholesale", "Operate forklifts. Day shift 6am-2:30pm.")
t3_tempo = scout.classify_job("Forklift Operator", "Hayward, CA", "FreshPoint, Inc.", "Operate forklifts in cold storage produce distribution. Day shift 6am-2:30pm.")
check("Tier 2 calm direct (Costco) outranks Tier 3 high-tempo distribution (FreshPoint)",
      t2_costco is not None and t3_tempo is not None
      and t2_costco["category"] == "forklift/tier2-calm"
      and t3_tempo["category"] == "forklift/tier3-tempo"
      and t2_costco["score"] > t3_tempo["score"])
calm_shop = scout.classify_job(
    "CNC Operator", "Hayward, CA", "Bay Medtech",
    "Assist with CNC setups on high-mix low-volume ISO 13485 medical device prototypes. Day shift 7am-3:30pm.",
)
chaos_shop = scout.classify_job(
    "CNC Operator", "Hayward, CA", "Bay Stamping",
    "Assist with CNC setups in a fast-paced high-volume production line with mandatory overtime. Day shift 7am-3:30pm.",
)
check("global low-chaos preference ranks high-mix/methodical roles above fast-paced/high-volume roles",
      calm_shop is not None and chaos_shop is not None and calm_shop["score"] > chaos_shop["score"])
calm_emp = scout.classify_job("CNC Operator", "Fremont, CA", "Outset Medical", "Assist with CNC setups. Day shift 7am-3:30pm.")
chaos_emp = scout.classify_job("CNC Operator", "Fremont, CA", "Neuralink", "Assist with CNC setups. Day shift 7am-3:30pm.")
check("employer reputation ranks calm/structured employers above high-churn employers on identical listings",
      calm_emp is not None and chaos_emp is not None and calm_emp["score"] > chaos_emp["score"])

print(f"\njob-scout tests: {passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
