#!/usr/bin/env python3
"""Daily East Bay job scout (2-7 items / <=60 min cap, one-click Done/Snooze/Skip links).

State lives outside git in ~/.local/state/job-scout/ (mode 700/600).
Usage:
  scout.py run [--dry-run] [--date YYYY-MM-DD]
  scout.py init-config
"""
import argparse
import datetime as dt
import fcntl
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import sys
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from zoneinfo import ZoneInfo

PT = ZoneInfo("America/Los_Angeles")
STATE_DIR = Path(os.environ.get("JOB_SCOUT_STATE_DIR", "/root/.local/state/job-scout"))
STATE_PATH = STATE_DIR / "state.json"
CONFIG_PATH = STATE_DIR / "config.json"
LOCK_PATH = STATE_DIR / "state.lock"
METRICS_PATH = STATE_DIR / "metrics.jsonl"
ENV_FILE = Path(os.environ.get("NOTIFY_ENV", "/etc/grok-mcp.env"))

MAX_ITEMS = 7
MIN_ITEMS = 2
MAX_MINUTES = 60
STALE_DAYS = 14
WARM_COOLDOWN_DAYS = 7
SHOP_COOLDOWN_DAYS = 14

# Public unauthenticated ATS JSON boards (East Bay & Fremont medtech, precision mfg, hardware)
GREENHOUSE_BOARDS = [
    ("pivotbio", "Pivot Bio"),
    ("zennioptical", "Zenni Optical"),
    ("twistbioscience", "Twist Bioscience"),
    ("natera", "Natera"),
    ("veracyte", "Veracyte"),
    ("freenome", "Freenome"),
    ("lucidmotors", "Lucid Motors"),
    ("flex", "Flex"),
    ("outsetmedical", "Outset Medical"),
    ("neuralink", "Neuralink"),
    ("butterflynetwork", "Butterfly Network"),
    ("formlabs", "Formlabs"),
    ("xometry", "Xometry"),
    ("fictiv", "Fictiv"),
    ("flyzipline", "Zipline"),
]

LEVER_BOARDS = [
    ("sila", "Sila Nanotechnologies"),
    ("rigetti", "Rigetti"),
    ("zoox", "Zoox"),
]

ASHBY_BOARDS = [
    ("machina-labs", "Machina Labs"),
    ("bedrock-robotics", "Bedrock Robotics"),
    ("span", "SPAN"),
]

# Craigslist East Bay static HTML boards (filtered strictly via classify_job)
CRAIGSLIST_BOARDS = [
    ("eby/mnu", "Craigslist East Bay (Mfg)"),
    ("eby/trd", "Craigslist East Bay (Trades)"),
    ("eby/lab", "Craigslist East Bay (Labor/Forklift)"),
]

AVAIL_BLURB = (
    "I'm available full-time 1st-shift Monday–Friday starting Dec 21 "
    "(need to make 6:00 PM class at Laney College in Oakland)."
)


def _tel_digits(phone: str) -> str:
    return re.sub(r"[^\d+]", "", phone or "")


def build_setup_tasks(cfg: dict | None = None) -> list[dict]:
    """One-time setup / reminder tasks (disappear once marked Done; respect not_before & Snooze)."""
    contacts = (cfg or {}).get("contacts") or {}
    pr_name = contacts.get("peopleready_name") or "PeopleReady contact"
    pr_phone = contacts.get("peopleready_phone") or ""
    aero_name = contacts.get("aerotek_name") or ""
    aero_phone = contacts.get("aerotek_phone") or "510-214-1551"
    has_aero_contact = bool(aero_name) and not aero_name.lower().startswith("aerotek ")
    aero_first = aero_name.split()[0] if has_aero_contact else ""

    tasks = [
        {
            "id": "setup-aerotek-phone",
            "kind": "setup",
            "weekday_only": False,
            "title": (
                f"Follow up with {aero_name} (Aerotek)"
                if has_aero_contact
                else "Find Aerotek recruiter's direct phone # & follow up"
            ),
            "company": "Aerotek (Already Onboarded)",
            "phone": aero_phone,
            "call_window": (
                "8:00 AM–4:30 PM M–F"
                if has_aero_contact
                else "8:00 AM–4:30 PM M–F (or check email/texts anytime)"
            ),
            "action": (
                f"Call or text {aero_name} at {aero_phone} to follow up on 1st-shift M–F mfg forklift, metal service center, or shop-helper roles."
                if has_aero_contact
                else (
                    "Search your email/texts from Unspun onboarding for your recruiter's direct #. "
                    f"Fallback: call Aerotek East Bay (Emeryville) at {aero_phone} and ask to be routed to your recruiter."
                )
            ),
            "script": (
                f"Hi{(' ' + aero_first) if aero_first else ''}, I'm already onboarded with Aerotek in the East Bay. I have my forklift cert, "
                "4 years shipping/receiving, and I'm in Laney Machine Tech. "
                f"{AVAIL_BLURB} Do you have steady 1st-shift manufacturing forklift, metal service center, "
                "or shop-helper roles (no pure 3PL or defense)?"
            ),
            "resume": "Manufacturing",
            "est_min": 8,
            "url": "",
        },
        {
            "id": "setup-express-onboard",
            "kind": "setup",
            "weekday_only": False,
            "title": "Onboard with Express Employment Professionals (Staffer #2)",
            "company": "Express Employment Professionals (Fremont / East Bay)",
            "phone": "510-358-2353",
            "call_window": "Apply online anytime; call 8:00 AM–4:30 PM M–F",
            "action": (
                "Step 1: Register & submit your profile at expresspros.com/FremontCA (or ExpressJobs app). "
                "Step 2: Call (510) 358-2353 to book your Employment Specialist intake interview."
            ),
            "script": (
                "Hi, I just submitted my online application and want to book an intake interview. "
                "I have my forklift cert, 4 years shipping/receiving, and I'm in Laney Machine Tech. "
                f"{AVAIL_BLURB} Looking for steady 1st-shift manufacturing/production forklift, "
                "metal service center, or shop-helper placements (no pure 3PL or defense)."
            ),
            "resume": "Manufacturing",
            "est_min": 15,
            "url": "https://www.expresspros.com/FremontCA",
        },
        {
            "id": "setup-ceg-onboard",
            "kind": "setup",
            "weekday_only": False,
            "title": "Onboard with Certified Employment Group (Emeryville — Staffer #3)",
            "company": "Certified Employment Group (Emeryville HQ)",
            "phone": "510-420-3747",
            "call_window": "Apply online anytime; call 8:30 AM–4:30 PM M–F",
            "action": (
                "Step 1: Apply at certifiedemployment.com. Step 2: Call (510) 420-3747 (Emeryville HQ, 2000 Powell St) "
                "to connect with an industrial/manufacturing recruiter."
            ),
            "script": (
                "Hi, I'm local in the East Bay with a forklift cert, 4 years shipping/receiving, biotech ISO 13485/GMP "
                f"experience, and I'm in Laney Machine Tech. {AVAIL_BLURB} What steady 1st-shift M–F manufacturing "
                "forklift, metal service center, or machine-shop helper roles do you have open right now (no pure 3PL or defense)?"
            ),
            "resume": "Manufacturing",
            "est_min": 12,
            "url": "https://www.certifiedemployment.com",
        },
        {
            "id": "setup-peopleready-screen",
            "kind": "setup",
            "weekday_only": True,
            "notes_form": True,
            "title": f"Shit-test call: {pr_name} (PeopleReady — optional Staffer #4)",
            "company": "PeopleReady (East Bay)",
            "phone": pr_phone,
            "call_window": "8:00 AM–4:30 PM M–F (mornings best)",
            "action": (
                "Grab a pen and paper first, then call Robert Frye. "
                "Write down his answers, then click 'Log answers' below to record them (this stays open to check back in until you mark Done or Skip). "
                "Red flag = vague 'just sign up on JobStack' or day-by-day gigs -> Skip."
            ),
            "script": (
                f"Hi {pr_name.split()[0]}, this is Zavdi — you gave me your card. Before I do JobStack onboarding, "
                "3 quick questions: (1) What specific 1st-shift M–F manufacturing forklift or shop-helper roles do you have open right now or filled in the last 30 days, and at what kind of facility? "
                "(2) Are those multi-month / temp-to-hire M–F assignments, or day-by-day JobStack shifts? "
                f"(3) What's the rough pay range and end time — would I be off in time for a 6 PM class in Oakland? ({AVAIL_BLURB})"
            ),
            "resume": "Manufacturing",
            "est_min": 5,
            "url": "",
        },
        {
            "id": "setup-peopleready-onboard",
            "kind": "setup",
            "requires_done": "setup-peopleready-screen",
            "weekday_only": False,
            "title": f"Complete PeopleReady onboarding (JobStack + I-9 with {pr_name})",
            "company": "PeopleReady (Optional Staffer #4)",
            "phone": pr_phone,
            "call_window": "App anytime; branch I-9 M–F",
            "action": (
                "Frye passed the screen! Step 1: Download JobStack for Work app, fill out profile + I-9 Section 1. "
                "Step 2: Go to branch with physical IDs (DL + SS card, or Passport) for I-9 Section 2 and confirm steady 1st-shift M–F mfg placement."
            ),
            "resume": "Manufacturing",
            "est_min": 20,
            "url": "",
        },
        {
            "id": "reminder-walkins-2026-12-17",
            "kind": "reminder",
            "weekday_only": False,
            "not_before": "2026-12-17",
            "title": "Consider adding shop walk-ins back to Job Scout",
            "company": "Job Scout Reminder",
            "action": (
                "Check if your display part is ready for East Bay/Fremont shop walk-ins. "
                "Mark Done once you decide (or Snooze to revisit next week)."
            ),
            "resume": "Machining",
            "est_min": 2,
            "url": "",
        },
    ]
    return tasks


def build_warm_leads(cfg: dict | None = None) -> list[dict]:
    """Recurring 7-day staffer follow-ups (active only after their setup task is marked Done)."""
    contacts = (cfg or {}).get("contacts") or {}
    aero_name = contacts.get("aerotek_name") or ""
    aero_phone = contacts.get("aerotek_phone") or "510-214-1551"
    has_aero_contact = bool(aero_name) and not aero_name.lower().startswith("aerotek ")
    aero_first = aero_name.split()[0] if has_aero_contact else ""
    return [
        {
            "id": "warm-aerotek",
            "kind": "warm",
            "requires_done": "setup-aerotek-phone",
            "weekday_only": True,
            "title": (
                f"Weekly check-in with {aero_name} (Aerotek)"
                if has_aero_contact
                else "Weekly check-in with Aerotek recruiter"
            ),
            "company": "Aerotek (East Bay)",
            "phone": aero_phone,
            "call_window": "8:30–11:00 AM M–F",
            "action": "Quick weekly check-in for new 1st-shift M–F mfg forklift, metal service center, or shop-helper reqs.",
            "script": (
                f"Hi{(' ' + aero_first) if aero_first else ''}, checking in for the week — any new 1st-shift M–F manufacturing forklift, "
                f"material handling, or shop-helper openings? {AVAIL_BLURB} (No pure 3PL or defense.)"
            ),
            "resume": "Manufacturing",
            "est_min": 6,
            "url": "",
        },
        {
            "id": "warm-express",
            "kind": "warm",
            "requires_done": "setup-express-onboard",
            "weekday_only": True,
            "title": "Weekly check-in with Express Employment Professionals",
            "company": "Express Employment Professionals (Fremont / East Bay)",
            "phone": "510-358-2353",
            "call_window": "8:30–11:00 AM M–F",
            "action": "Quick weekly check-in with your Express specialist for steady 1st-shift mfg forklift or shop-helper reqs.",
            "script": (
                "Hi, checking in on my availability for this week — any steady 1st-shift M–F "
                f"manufacturing forklift, metal service center, or shop-helper openings? {AVAIL_BLURB}"
            ),
            "resume": "Manufacturing",
            "est_min": 6,
            "url": "",
        },
        {
            "id": "warm-ceg",
            "kind": "warm",
            "requires_done": "setup-ceg-onboard",
            "weekday_only": True,
            "title": "Weekly check-in with Certified Employment Group (Emeryville)",
            "company": "Certified Employment Group (Emeryville HQ)",
            "phone": "510-420-3747",
            "call_window": "8:30–11:00 AM M–F",
            "action": "Quick weekly check-in with your CEG recruiter for steady 1st-shift East Bay mfg forklift or shop-helper reqs.",
            "script": (
                "Hi, checking in for the week — any steady 1st-shift M–F manufacturing forklift, "
                f"metal service center, or machine-shop helper openings in the East Bay? {AVAIL_BLURB}"
            ),
            "resume": "Manufacturing",
            "est_min": 6,
            "url": "",
        },
    ]


# Verified non-ITAR East Bay & Fremont metal service centers + commercial/medtech fab & machine shops
# (Weekdays only; every item has a real company name, city, phone #, and verbatim 2-sentence script)
DEFAULT_SHOP_TARGETS = [
    # --- Metal Service Centers (top priority: hybrid forklift + on-foot staging/sawing) ---
    {
        "id": "call-coast-aluminum-hayward",
        "kind": "call",
        "weekday_only": True,
        "title": "Call Coast Aluminum & Specialty Metal Supply (Hayward)",
        "company": "Coast Aluminum — Metal Service Center (Hayward)",
        "phone": "510-441-6600",
        "call_window": "8:00–10:30 AM M–F",
        "action": "Ask for the warehouse/operations manager regarding 1st-shift forklift / material handler / saw operator openings.",
        "script": (
            "Hi, could I speak with the warehouse or operations manager? I have my forklift certification, "
            "4 years shipping/receiving experience, and I'm in Laney College Machine Tech. "
            f"{AVAIL_BLURB} Are you hiring for 1st-shift material handling, forklift, or saw/staging support?"
        ),
        "resume": "Manufacturing",
        "est_min": 8,
        "url": "",
    },
    {
        "id": "call-reliance-metalcenter-unioncity",
        "kind": "call",
        "weekday_only": True,
        "title": "Call Reliance Metalcenter (Union City)",
        "company": "Reliance Metalcenter — Metal Service Center (Union City)",
        "phone": "510-476-4400",
        "call_window": "8:00–10:30 AM M–F",
        "action": "Ask for warehouse/operations or HR about 1st-shift material handler / forklift / saw-staging openings.",
        "script": (
            "Hi, I'm calling to ask if your Union City metal center is hiring for 1st-shift material handling, "
            "forklift, or saw/staging support. I'm forklift-certified with 4 years shipping/receiving and enrolled in "
            f"Laney Machine Tech. {AVAIL_BLURB}"
        ),
        "resume": "Manufacturing",
        "est_min": 8,
        "url": "",
    },
    {
        "id": "call-alco-iron-metal-sanleandro",
        "kind": "call",
        "weekday_only": True,
        "title": "Call Alco Iron & Metal (San Leandro)",
        "company": "Alco Iron & Metal — Metal Distributor (San Leandro)",
        "phone": "510-562-1107",
        "call_window": "8:00–10:30 AM M–F",
        "action": "Ask for the yard/warehouse manager about 1st-shift forklift / material handling openings.",
        "script": (
            "Hi, could I speak with the warehouse or yard manager? I'm forklift-certified with 4 years "
            "shipping/receiving and studying Machine Tech at Laney College. "
            f"{AVAIL_BLURB} Do you have any 1st-shift material handling or forklift openings?"
        ),
        "resume": "Manufacturing",
        "est_min": 8,
        "url": "",
    },
    {
        "id": "call-usa-metals-oakland",
        "kind": "call",
        "weekday_only": True,
        "title": "Call USA Metals LLC (Oakland)",
        "company": "USA Metals LLC — Steel & Metal Supply (Oakland)",
        "phone": "510-633-2869",
        "call_window": "8:00–10:30 AM M–F",
        "action": "Ask for the warehouse/shop manager about 1st-shift forklift, steel staging, or order-pulling roles.",
        "script": (
            "Hi, I'm local in Oakland with a forklift cert, 4 years shipping/receiving, and I'm in Laney Machine Tech. "
            f"{AVAIL_BLURB} Are you looking for a 1st-shift material handler, forklift operator, or yard/shop helper?"
        ),
        "resume": "Manufacturing",
        "est_min": 8,
        "url": "",
    },
    {
        "id": "call-metal-specialists-hayward",
        "kind": "call",
        "weekday_only": True,
        "title": "Call Metal Specialists, Inc. (Hayward)",
        "company": "Metal Specialists — Metal Distribution & Fab (Hayward)",
        "phone": "510-782-2225",
        "call_window": "8:00–10:30 AM M–F",
        "action": "Ask for the shop/warehouse manager about 1st-shift material handling, forklift, or fab shop helper roles.",
        "script": (
            "Hi, could I speak with the shop or warehouse manager? I'm forklift-certified with 4 years "
            "shipping/receiving and currently in Laney Machine Tech. "
            f"{AVAIL_BLURB} Are you hiring for 1st-shift material handling or shop-helper support?"
        ),
        "resume": "Manufacturing",
        "est_min": 8,
        "url": "",
    },
    # --- Commercial & Medtech Sheet Metal / Machine / Mold Shops (non-ITAR) ---
    {
        "id": "call-moss-precision-hayward",
        "kind": "call",
        "weekday_only": True,
        "title": "Call Moss Precision, Inc. (Hayward — ISO 9001 Medical/Commercial)",
        "company": "Moss Precision — Sheet Metal & CNC (Hayward)",
        "phone": "510-785-2235",
        "call_window": "8:00–10:30 AM M–F",
        "action": "Ask for HR or the shop manager about 1st-shift material handling, shipping/receiving, or shop-helper openings.",
        "script": (
            "Hi, I'm a Laney Machine Tech student with ISO 13485/GMP biotech background, forklift certification, "
            "and 4 years shipping/receiving. "
            f"{AVAIL_BLURB} Are you hiring for 1st-shift material handling, shipping/receiving, or entry shop-helper roles?"
        ),
        "resume": "Manufacturing",
        "est_min": 8,
        "url": "",
    },
    {
        "id": "call-aft-hayward",
        "kind": "call",
        "weekday_only": True,
        "title": "Call Advanced Fabrication Technology (Hayward — ISO 9001)",
        "company": "Advanced Fabrication Technology — Sheet Metal & CNC (Hayward)",
        "phone": "510-489-6218",
        "call_window": "8:00–10:30 AM M–F",
        "action": "Ask for the shop/production manager about 1st-shift material handling, deburr, or sheet-metal helper roles.",
        "script": (
            "Hi, I'm in Laney College Machine Tech with a forklift cert and 4 years shipping/receiving. "
            f"{AVAIL_BLURB} Are you hiring for 1st-shift material handling, deburr, or sheet-metal shop helper roles?"
        ),
        "resume": "Machining",
        "est_min": 8,
        "url": "",
    },
    {
        "id": "call-ad-precision-fremont",
        "kind": "call",
        "weekday_only": True,
        "title": "Call A&D Precision Inc. (Fremont — Healthcare/Commercial)",
        "company": "A&D Precision — High-Mix Machining (Fremont)",
        "phone": "510-657-6781",
        "call_window": "8:00–10:30 AM M–F",
        "action": "Ask for the shop manager about 1st-shift material handling, shipping/receiving, or entry shop-helper roles.",
        "script": (
            "Hi, I'm in Laney Machine Tech with biotech ISO 13485/GMP background, forklift cert, and 4 years "
            f"shipping/receiving. {AVAIL_BLURB} Are you hiring for 1st-shift material handling or entry shop-helper roles?"
        ),
        "resume": "Machining",
        "est_min": 8,
        "url": "",
    },
    {
        "id": "call-glint-mfg-oakland",
        "kind": "call",
        "weekday_only": True,
        "title": "Call Glint Manufacturing (Oakland — CNC & Fiber Laser)",
        "company": "Glint Manufacturing — CNC & Laser Fab (Oakland)",
        "phone": "510-712-0226",
        "call_window": "8:00–10:30 AM M–F",
        "action": "Ask for the shop manager about 1st-shift material handling, laser/saw helper, or deburr roles.",
        "script": (
            "Hi, I'm a Laney Machine Tech student right here in Oakland with a forklift cert and 4 years "
            f"shipping/receiving. {AVAIL_BLURB} Do you need a 1st-shift shop helper, material handler, or laser/saw support?"
        ),
        "resume": "Machining",
        "est_min": 8,
        "url": "",
    },
    {
        "id": "call-oakland-machine-works",
        "kind": "call",
        "weekday_only": True,
        "title": "Call Oakland Machine Works (Oakland)",
        "company": "Oakland Machine Works — Machining & Fab (Oakland)",
        "phone": "510-893-7644",
        "call_window": "8:00–10:30 AM M–F",
        "action": "Ask for the shop foreman about 1st-shift shop helper, saw/deburr, or material handling roles.",
        "script": (
            "Hi, I'm a Laney Machine Tech student right near downtown Oakland with a forklift cert and 4 years "
            f"shipping/receiving. {AVAIL_BLURB} Are you looking for a 1st-shift shop helper or material handler?"
        ),
        "resume": "Machining",
        "est_min": 8,
        "url": "",
    },
    {
        "id": "call-bayfab-metals-sanleandro",
        "kind": "call",
        "weekday_only": True,
        "title": "Call Bayfab Metals Inc. (San Leandro)",
        "company": "Bayfab Metals — Steel/Aluminum Fab (San Leandro)",
        "phone": "510-568-8950",
        "call_window": "8:00–10:30 AM M–F",
        "action": "Ask for the shop/production manager about 1st-shift forklift/material handling or fab helper roles.",
        "script": (
            "Hi, I have my forklift cert, 4 years shipping/receiving, and I'm in Laney Machine Tech. "
            f"{AVAIL_BLURB} Are you hiring for 1st-shift material handling, forklift, or fab shop helper roles?"
        ),
        "resume": "Manufacturing",
        "est_min": 8,
        "url": "",
    },
    {
        "id": "call-menches-tool-die-hayward",
        "kind": "call",
        "weekday_only": True,
        "title": "Call Menches Tool & Die, Inc. (Hayward)",
        "company": "Menches Tool & Die (Hayward)",
        "phone": "510-476-1160",
        "call_window": "8:00–10:30 AM M–F",
        "action": "Ask for the shop manager about 1st-shift toolroom helper, saw/deburr, or material handling support.",
        "script": (
            "Hi, I'm in Laney College Machine Tech with a forklift cert and 4 years shipping/receiving. "
            f"{AVAIL_BLURB} Do you ever bring on a 1st-shift shop helper or material handler?"
        ),
        "resume": "Machining",
        "est_min": 8,
        "url": "",
    },
    {
        "id": "call-polytek-sanleandro",
        "kind": "call",
        "weekday_only": True,
        "title": "Call Polymeric Technology / Poly-Tek (San Leandro)",
        "company": "Poly-Tek — Industrial Molding & Mfg (San Leandro)",
        "phone": "510-895-6001",
        "call_window": "8:00–10:30 AM M–F",
        "action": "Ask for the production/warehouse manager about 1st-shift forklift, material handling, or production support roles.",
        "script": (
            "Hi, I'm forklift-certified with 4 years shipping/receiving and studying Machine Tech at Laney. "
            f"{AVAIL_BLURB} Are you hiring for 1st-shift production support, material handling, or forklift roles?"
        ),
        "resume": "Manufacturing",
        "est_min": 8,
        "url": "",
    },
]

# No vague "go browse" fallbacks — every item must be a live posting, setup task, or named call
DEFAULT_FALLBACK_ACTIONS: list[dict] = []

CORE_CITIES_RE = re.compile(
    r"\b(oakland|hayward|emeryville|san leandro|alameda|fremont|warm springs)\b", re.I
)
NEARBY_EB_RE = re.compile(
    r"\b(berkeley|san lorenzo|castro valley|union city|newark|richmond|albany|el cerrito|milpitas|santa clara|north san jose)\b",
    re.I,
)

# Role inclusion patterns: hybrid mfg forklift/material handling FIRST, entry machining/shop helper SECOND
MFG_HANDLING_ROLE_RE = re.compile(
    r"\b("
    r"forklift|material\s*handl\w*|shipping\s*(?:and|&|/)\s*receiving|production\s*support|"
    r"manufacturing\s*(?:associate|operator|technician|tech|support)|warehouse\s*(?:associate|operator)|"
    r"metal\s*service|yard\s*(?:worker|operator|hand)|receiving\s*clerk|order\s*puller"
    r")\b",
    re.I,
)
MACHINING_ROLE_RE = re.compile(
    r"\b("
    r"cnc|machinist|machine\s*shop|shop\s*helper|deburr\w*|saw\s*op\w*|mill\s*op\w*|lathe\s*op\w*|"
    r"tool\s*(?:and|&)\s*die|toolmaker|die\s*maker|mold\s*(?:maker|tech|technician|maintenance|setter|setup)|"
    r"injection\s*mold|imm\s*(?:tech|operator|setup)|"
    r"sheet\s*metal|press\s*brake|laser\s*(?:operator|cutter)|waterjet|water\s*jet|turret\s*punch|metal\s*fab(?:ricat\w*)"
    r")\b",
    re.I,
)
CNC_OPERATOR_ONLY_RE = re.compile(r"\bcnc\s+(?:machine\s+)?operator\b", re.I)
METAL_SERVICE_RE = re.compile(
    r"\b(metal\s*service|steel\s*supply|aluminum|bar\s*stock|sheet\s*metal|metal\s*fab\w*)\b", re.I
)

# Hard exclusions (metal service center explicitly ALLOWED; ITAR/defense, 3PL, CMM, electro-mech excluded)
DEFENSE_RE = re.compile(
    r"\b("
    r"defense|dod|department\s+of\s+defense|secret\s+clearance|top\s+secret|ts/sci|itar\b|cmmc\b|nadcap\b|"
    r"lockheed|northrop|raytheon|rtx|bae\s+systems|anduril|general\s+dynamics|l3harris|"
    r"munitions|missile|weapons\s+system"
    r")\b",
    re.I,
)
EXCLUDED_NICHE_RE = re.compile(
    r"\b("
    r"cmm\b|metrology|quality\s*control|qc\s*inspector|qa\s*inspector|quality\s*assurance|"
    r"electro[\s-]*mechanical|3pl\b|third[\s-]*party\s*logistics|"
    r"senior\s*engineer|staff\s*engineer|principal\s*engineer|director|manager|vp\b|"
    r"software\s*engineer|accountant|recruiter|sales\s*rep|"
    r"cdl\b|delivery\s*driver|truck\s*driver|plumber|electrician|hvac\b|carpenter|automotive|auto\s*mechanic|welder\w*|powder[\s-]*coat\s*painter|painter\b"
    r")\b",
    re.I,
)
BAD_SHIFT_RE = re.compile(
    r"\b(2nd\s*shift|second\s*shift|3rd\s*shift|third\s*shift|night\s*shift|graveyard|swing\s*shift|weekend\s*shift|part[\s-]*time)\b",
    re.I,
)
# Schedules ending at 5:30 PM or later conflict with 6:00 PM Laney class in Oakland
LATE_END_RE = re.compile(
    r"(?:[-–—]|\bto\b|\buntil\b)\s*(?:5:[3-5]\d|[6-9](?::\d{2})?|1[0-1](?::\d{2})?)\s*p\.?m\.?\b",
    re.I,
)
# Machining/laser roles requiring 3+ years experience are out of reach for entry Machine Tech student
HIGH_EXP_RE = re.compile(
    r"\b(?:[3-9]|1\d)\+?\s*(?:-\s*\d+\s*)?(?:years?|yrs?)\b",
    re.I,
)
# Positive manufacturing/shop/forklift context required when filtering generic warehouse S&R bodies
MFG_CONTEXT_RE = re.compile(
    r"\b("
    r"manufactur\w*|machin\w*|metal|sheet\s*metal|fabricat\w*|cnc\b|forklift|pallet\s*jack|"
    r"shop\s*floor|raw\s*material|production|medtech|medical|biotech|iso\s*13485|gmp\b|aerospace|semiconductor|hardware|factory|steel|aluminum"
    r")\b",
    re.I,
)
MEDTECH_RE = re.compile(
    r"\b(medtech|medical|biotech|iso\s*13485|gmp|clinical|surgical|diagnostic|healthcare|therapeutics|genomics|bioscience|optical)\b",
    re.I,
)


def now_pt(override_date=None):
    if override_date:
        d = dt.date.fromisoformat(override_date)
        return dt.datetime(d.year, d.month, d.day, 7, 30, tzinfo=PT)
    return dt.datetime.now(PT)


def is_weekend(d_pt):
    return d_pt.weekday() >= 5  # 5=Sat, 6=Sun


@contextmanager
def state_lock():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)
    fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def load_state():
    if not STATE_PATH.is_file():
        return {"schema": "job-scout/v1", "items": {}, "last_sent_ids": [], "last_sent_date": None}
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        data.setdefault("items", {})
        data.setdefault("last_sent_ids", [])
        return data
    except Exception:
        return {"schema": "job-scout/v1", "items": {}, "last_sent_ids": [], "last_sent_date": None}


def save_state(state):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, indent=2) + "\n"
    tmp = STATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(STATE_PATH)


def load_or_init_config():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)
    if CONFIG_PATH.is_file():
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    cfg = {
        "funnel_base_url": "https://zaz-astra.tail5d74e1.ts.net",
        "funnel_path": "/js-" + secrets.token_hex(16),
        "hmac_secret": secrets.token_hex(32),
        "port": 8774,
        "contacts": {
            "aerotek_name": "Aerotek East Bay (Emeryville)",
            "aerotek_phone": "510-214-1551",
        },
    }
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(CONFIG_PATH)
    return cfg


def sign_token(secret: str, payload: str) -> str:
    return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:24]


def verify_token(secret: str, payload: str, sig: str) -> bool:
    expected = sign_token(secret, payload)
    return hmac.compare_digest(expected, sig or "")


def action_url(cfg: dict, item_id: str, action: str) -> str:
    sig = sign_token(cfg["hmac_secret"], f"{item_id}:{action}")
    q = urllib.parse.urlencode({"id": item_id, "do": action, "sig": sig})
    return f"{cfg['funnel_base_url']}{cfg['funnel_path']}/act?{q}"


def snooze_url(cfg: dict, item_id: str) -> str:
    sig = sign_token(cfg["hmac_secret"], f"{item_id}:snooze")
    q = urllib.parse.urlencode({"id": item_id, "sig": sig})
    return f"{cfg['funnel_base_url']}{cfg['funnel_path']}/snooze?{q}"


def notes_url(cfg: dict, item_id: str) -> str:
    sig = sign_token(cfg["hmac_secret"], f"{item_id}:notes")
    q = urllib.parse.urlencode({"id": item_id, "sig": sig})
    return f"{cfg['funnel_base_url']}{cfg['funnel_path']}/notes?{q}"


def checklist_url(cfg: dict) -> str:
    sig = sign_token(cfg["hmac_secret"], "list")
    q = urllib.parse.urlencode({"sig": sig})
    return f"{cfg['funnel_base_url']}{cfg['funnel_path']}/list?{q}"


def classify_job(title: str, location: str, company: str, body: str = ""):
    """Return dict(score, resume, category) if job passes all filters, else None."""
    blob = f"{title} {company} {location} {body}"
    if DEFENSE_RE.search(blob):
        return None
    if EXCLUDED_NICHE_RE.search(title) or EXCLUDED_NICHE_RE.search(company):
        return None
    if BAD_SHIFT_RE.search(title) or BAD_SHIFT_RE.search(body[:800]):
        return None
    if LATE_END_RE.search(title) or (body and LATE_END_RE.search(body[:1200])):
        return None

    in_core = bool(CORE_CITIES_RE.search(location))
    in_nearby = bool(NEARBY_EB_RE.search(location))
    if not (in_core or in_nearby):
        return None

    is_mfg_handling = bool(MFG_HANDLING_ROLE_RE.search(title))
    is_machining = bool(MACHINING_ROLE_RE.search(title))
    if not (is_mfg_handling or is_machining):
        return None

    # Drop veteran-only machining/laser postings (3+ yrs required)
    if is_machining and not is_mfg_handling and HIGH_EXP_RE.search(f"{title} {body}"):
        return None

    # Drop plain warehouse S&H / kitting postings with no manufacturing/metal/forklift context in body
    if body and is_mfg_handling and not is_machining:
        if "labor/forklift" in company.lower() or "warehouse" in title.lower():
            if not MFG_CONTEXT_RE.search(f"{title} {body}"):
                return None

    score = 30 if in_core else 10
    if MEDTECH_RE.search(blob):
        score += 25
    if METAL_SERVICE_RE.search(blob):
        score += 20

    # Priority: Pri A = hybrid mfg forklift / material handling FIRST;
    # Pri B = entry machining / shop helper / sheet metal / mold SECOND;
    # Pri C = pure CNC operator (overflow only).
    if is_mfg_handling:
        score += 25
        resume = "Manufacturing"
        category = "mfg-handling"
        tier = "A"
    elif CNC_OPERATOR_ONLY_RE.search(title):
        score += 8
        resume = "Machining"
        category = "cnc-operator"
        tier = "C"
    else:
        score += 18
        resume = "Machining"
        category = "machining/fab/mold"
        tier = "B"

    return {"score": score, "resume": resume, "category": category, "tier": tier}


def _http_json(url: str, timeout: int = 8):
    req = urllib.request.Request(url, headers={"User-Agent": "astra-job-scout/2.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def _http_text(url: str, timeout: int = 12) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            )
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="ignore")


def extract_craigslist_body(post_html: str) -> str:
    """Extract plain text from Craigslist <section id='postingbody'>."""
    m = re.search(r'<section\s+id="postingbody"[^>]*>(.*?)</section>', post_html, re.S | re.I)
    if not m:
        return ""
    txt = re.sub(r"<[^>]+>", " ", m.group(1))
    txt = html.unescape(txt)
    txt = re.sub(r"QR Code Link to This Post", "", txt, flags=re.I)
    return re.sub(r"\s+", " ", txt).strip()


def parse_craigslist_html(body: str, source_label: str, fetch_body=None) -> list[dict]:
    """Parse static Craigslist search HTML (<li class='cl-static-search-result'>) and filter."""
    results = []
    blocks = re.findall(
        r'<li class="cl-static-search-result"[^>]*title="([^"]+)"[^>]*>(.*?)</li>',
        body,
        re.S,
    )
    for raw_title, inner in blocks:
        title = html.unescape(raw_title).strip()
        href_m = re.search(r'href="([^"]+)"', inner)
        loc_m = re.search(r'<div class="location">\s*([^<]+?)\s*</div>', inner)
        if not href_m:
            continue
        url = html.unescape(href_m.group(1)).strip()
        loc = html.unescape(loc_m.group(1)).strip() if loc_m else ""
        # Craigslist URL slugs often carry the exact city even when location is generic
        slug_loc = f"{loc} {url.replace('-', ' ')}"
        res = classify_job(title, slug_loc, source_label)
        if not res:
            continue
        if fetch_body is not None:
            try:
                post_body = fetch_body(url) or ""
            except Exception:
                post_body = ""
            if post_body:
                res = classify_job(title, slug_loc, source_label, body=post_body)
                if not res:
                    continue
        jid = "cl-" + hashlib.sha1(url.encode()).hexdigest()[:12]
        loc_disp = loc or "East Bay"
        results.append({
            "id": jid,
            "kind": "online",
            "source": "craigslist",
            "tier": res["tier"],
            "title": title,
            "company": f"{source_label} — {loc_disp}",
            "action": f"Apply directly via Craigslist post with {res['resume']} resume (confirm 1st shift M–F, reach Laney by 6 PM).",
            "resume": res["resume"],
            "est_min": 6,
            "url": url,
            "score": res["score"],
        })
    return results


def fetch_online_jobs(now_dt: dt.datetime, source_stats: dict | None = None):
    """Fetch live postings from Greenhouse, Lever, Ashby, and Craigslist East Bay."""
    cutoff = now_dt - dt.timedelta(days=STALE_DAYS)
    found = []
    seen_urls = set()
    stats = source_stats if source_stats is not None else {}
    for key in ("greenhouse", "lever", "ashby", "craigslist"):
        stats[key] = {"ok": 0, "err": 0, "hits": 0}

    def _add(item: dict, src: str):
        u = item.get("url") or ""
        if not u or u in seen_urls:
            return
        seen_urls.add(u)
        found.append(item)
        stats[src]["hits"] += 1

    for slug, company in GREENHOUSE_BOARDS:
        try:
            data = _http_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
            for j in data.get("jobs", []):
                title = str(j.get("title") or "").strip()
                loc = str((j.get("location") or {}).get("name") or "").strip()
                url = str(j.get("absolute_url") or "").strip()
                upd = j.get("updated_at")
                if upd:
                    try:
                        ts = dt.datetime.fromisoformat(upd.replace("Z", "+00:00"))
                        if ts < cutoff:
                            continue
                    except ValueError:
                        pass
                res = classify_job(title, loc, company)
                if res and url:
                    jid = "gh-" + hashlib.sha1(url.encode()).hexdigest()[:12]
                    _add({
                        "id": jid,
                        "kind": "online",
                        "source": "greenhouse",
                        "tier": res["tier"],
                        "title": title,
                        "company": f"{company} ({loc})",
                        "action": f"Apply online with {res['resume']} resume (no cover letter).",
                        "resume": res["resume"],
                        "est_min": 6,
                        "url": url,
                        "score": res["score"],
                    }, "greenhouse")
        except Exception as exc:
            stats["greenhouse"]["err"] += 1
            detail = f"HTTP {exc.code}" if isinstance(exc, urllib.error.HTTPError) else type(exc).__name__
            print(f"job-scout: Greenhouse board {slug} failed ({detail})", file=sys.stderr)
        else:
            stats["greenhouse"]["ok"] += 1

    for slug, company in LEVER_BOARDS:
        try:
            jobs = _http_json(f"https://api.lever.co/v0/postings/{slug}?mode=json")
            stats["lever"]["ok"] += 1
            if not isinstance(jobs, list):
                continue
            for j in jobs:
                title = str(j.get("text") or "").strip()
                cats = j.get("categories") or {}
                loc = str(cats.get("location") or "").strip()
                url = str(j.get("hostedUrl") or "").strip()
                created_ms = j.get("createdAt")
                if isinstance(created_ms, (int, float)):
                    ts = dt.datetime.fromtimestamp(created_ms / 1000.0, tz=dt.timezone.utc)
                    if ts < cutoff:
                        continue
                res = classify_job(title, loc, company)
                if res and url:
                    jid = "lv-" + hashlib.sha1(url.encode()).hexdigest()[:12]
                    _add({
                        "id": jid,
                        "kind": "online",
                        "source": "lever",
                        "tier": res["tier"],
                        "title": title,
                        "company": f"{company} ({loc})",
                        "action": f"Apply online with {res['resume']} resume (no cover letter).",
                        "resume": res["resume"],
                        "est_min": 6,
                        "url": url,
                        "score": res["score"],
                    }, "lever")
        except Exception:
            stats["lever"]["err"] += 1
            continue

    for slug, company in ASHBY_BOARDS:
        try:
            data = _http_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
            stats["ashby"]["ok"] += 1
            for j in data.get("jobs", []):
                title = str(j.get("title") or "").strip()
                loc = str(j.get("location") or "").strip()
                url = str(j.get("jobUrl") or j.get("applyUrl") or "").strip()
                pub = j.get("publishedAt")
                if pub:
                    try:
                        ts = dt.datetime.fromisoformat(pub.replace("Z", "+00:00"))
                        if ts < cutoff:
                            continue
                    except ValueError:
                        pass
                res = classify_job(title, loc, company)
                if res and url:
                    jid = "ab-" + hashlib.sha1(url.encode()).hexdigest()[:12]
                    _add({
                        "id": jid,
                        "kind": "online",
                        "source": "ashby",
                        "tier": res["tier"],
                        "title": title,
                        "company": f"{company} ({loc})",
                        "action": f"Apply online with {res['resume']} resume (no cover letter).",
                        "resume": res["resume"],
                        "est_min": 6,
                        "url": url,
                        "score": res["score"],
                    }, "ashby")
        except Exception:
            stats["ashby"]["err"] += 1
            continue

    def _fetch_cl_body(post_url: str) -> str:
        return extract_craigslist_body(_http_text(post_url, timeout=8))

    for board, label in CRAIGSLIST_BOARDS:
        try:
            body = _http_text(f"https://sfbay.craigslist.org/search/{board}")
            stats["craigslist"]["ok"] += 1
            for item in parse_craigslist_html(body, label, fetch_body=_fetch_cl_body):
                _add(item, "craigslist")
        except Exception:
            stats["craigslist"]["err"] += 1
            continue

    found.sort(key=lambda x: x["score"], reverse=True)
    return found


def _days_since(iso_ts: str | None, now_dt: dt.datetime):
    if not iso_ts:
        return 999
    try:
        ts = dt.datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=dt.timezone.utc)
        return (now_dt.astimezone(dt.timezone.utc) - ts.astimezone(dt.timezone.utc)).total_seconds() / 86400.0
    except ValueError:
        return 999


def is_snoozed_and_waiting(rec: dict | None, now_dt: dt.datetime) -> bool:
    if not rec or rec.get("status") != "snoozed":
        return False
    until = rec.get("snooze_until") or ""
    if not until:
        return False
    return now_dt.date().isoformat() < until


def _not_before_waiting(item: dict, now_dt: dt.datetime) -> bool:
    nb = item.get("not_before") or ""
    if not nb:
        return False
    return now_dt.date().isoformat() < nb


def _item_dedupe_key(item: dict) -> str:
    return item.get("dedupe_key") or item.get("id") or ""


def _item_tier(item: dict) -> str:
    t = item.get("tier")
    if t in ("A", "B", "C"):
        return t
    return "A" if item.get("resume") == "Manufacturing" else "B"


def _interleave_ab_then_c(items: list[dict]) -> list[dict]:
    """Order items ~60% Pri A / ~40% Pri B (A, A, B, A, B, ...), with Pri C strictly as overflow."""
    a = [it for it in items if _item_tier(it) == "A"]
    b = [it for it in items if _item_tier(it) == "B"]
    c = [it for it in items if _item_tier(it) == "C"]
    out: list[dict] = []
    pattern = ("A", "A", "B", "A", "B", "A", "B")
    idx_a = idx_b = 0
    for slot in pattern:
        if slot == "A" and idx_a < len(a):
            out.append(a[idx_a])
            idx_a += 1
        elif slot == "B" and idx_b < len(b):
            out.append(b[idx_b])
            idx_b += 1
    out.extend(a[idx_a:])
    out.extend(b[idx_b:])
    out.extend(c)
    return out


def select_daily_items(
    online_jobs: list[dict],
    state: dict,
    now_dt: dt.datetime,
    warm_leads=None,
    shop_targets=None,
    fallback_actions=None,
    setup_tasks=None,
    cfg: dict | None = None,
):
    """Pick 2..7 distinct actionable items within <=60 min.

    - Weekdays: setup/reminders + due warm staffers + filtered online postings + named metal/shop calls (no 1/day call cap).
    - Weekends: 0 phone calls / warm leads; online postings + non-call setup/reminders only.
    - Zero vague 'go browse' filler.
    """
    setup_tasks = build_setup_tasks(cfg) if setup_tasks is None else setup_tasks
    warm_leads = build_warm_leads(cfg) if warm_leads is None else warm_leads
    shop_targets = DEFAULT_SHOP_TARGETS if shop_targets is None else shop_targets
    fallback_actions = DEFAULT_FALLBACK_ACTIONS if fallback_actions is None else fallback_actions
    tracked = state.get("items", {})
    weekend = is_weekend(now_dt)

    selected = []
    seen_ids = set()
    seen_keys = set()
    minutes = 0

    def can_add(item):
        iid = item.get("id")
        dkey = _item_dedupe_key(item)
        if iid in seen_ids or dkey in seen_keys:
            return False
        return len(selected) < MAX_ITEMS and (minutes + int(item.get("est_min", 6))) <= MAX_MINUTES

    def add_item(item):
        nonlocal minutes
        copy_it = dict(item)
        prev = tracked.get(item["id"])
        if prev and prev.get("notes") and not copy_it.get("notes"):
            copy_it["notes"] = prev["notes"]
        selected.append(copy_it)
        seen_ids.add(item["id"])
        seen_keys.add(_item_dedupe_key(item))
        minutes += int(item.get("est_min", 6))

    # 1. One-time setup tasks & dated reminders (disappear once marked Done or Skipped)
    for task in setup_tasks:
        if len(selected) >= MAX_ITEMS:
            break
        if weekend and task.get("weekday_only", False):
            continue
        if _not_before_waiting(task, now_dt):
            continue
        req_done = task.get("requires_done")
        if req_done:
            req_rec = tracked.get(req_done)
            if not req_rec or req_rec.get("status") != "done":
                continue
        req_skip = task.get("requires_skipped")
        if req_skip:
            req_rec = tracked.get(req_skip)
            if not req_rec or req_rec.get("status") != "skipped":
                continue
        rec = tracked.get(task["id"])
        if rec and rec.get("status") in ("done", "skipped"):
            continue
        if is_snoozed_and_waiting(rec, now_dt):
            continue
        if can_add(task):
            add_item(task)

    # 2. Weekdays only: due recurring warm staffer check-ins (after setup task Done + 7d cooldown)
    if not weekend:
        for w in warm_leads:
            if len(selected) >= MAX_ITEMS:
                break
            req_done = w.get("requires_done")
            if req_done:
                req_rec = tracked.get(req_done)
                if not req_rec or req_rec.get("status") != "done":
                    continue
            rec = tracked.get(w["id"])
            if rec and rec.get("status") == "skipped":
                continue
            if is_snoozed_and_waiting(rec, now_dt):
                continue
            last_touch = (rec or {}).get("acted_at") or (rec or {}).get("last_shown_at")
            days = _days_since(last_touch, now_dt)
            if (
                rec is None
                or rec.get("status") == "snoozed"
                or (rec.get("status") == "done" and days >= WARM_COOLDOWN_DAYS)
                or (rec.get("status") == "pending" and days >= 2)
            ):
                if can_add(w):
                    add_item(w)

    # 3. Fresh filtered online postings (~60% Pri A / ~40% Pri B, Pri C overflow-only)
    eligible_online = []
    for job in online_jobs:
        rec = tracked.get(job["id"])
        if rec and rec.get("status") in ("done", "skipped"):
            continue
        if is_snoozed_and_waiting(rec, now_dt):
            continue
        eligible_online.append(job)
    for job in _interleave_ab_then_c(eligible_online):
        if len(selected) >= MAX_ITEMS:
            break
        if can_add(job):
            add_item(job)

    # 4. Weekdays only: fill remaining slots (up to 7 items / 60 min) with named local metal/shop calls (~60% A / ~40% B)
    if not weekend and len(selected) < MAX_ITEMS:
        shop_ranked = []
        for idx, s in enumerate(shop_targets):
            rec = tracked.get(s["id"])
            if rec and rec.get("status") in ("done", "skipped"):
                continue
            if is_snoozed_and_waiting(rec, now_dt):
                continue
            last_shown = (rec or {}).get("last_shown_at")
            days = _days_since(last_shown, now_dt)
            if rec and rec.get("status") != "snoozed" and days < 3:
                continue
            shop_ranked.append((0 if rec is None else 1, -days, idx, s))
        shop_ranked.sort(key=lambda t: (t[0], t[1], t[2]))
        for s in _interleave_ab_then_c([t[3] for t in shop_ranked]):
            if len(selected) >= MAX_ITEMS:
                break
            if can_add(s):
                add_item(s)

    # 5. Optional fallback hook (empty by default; kept only for custom test overrides)
    if len(selected) < MIN_ITEMS and fallback_actions:
        for fb in fallback_actions:
            if len(selected) >= MIN_ITEMS:
                break
            rec = tracked.get(fb["id"])
            if rec and rec.get("status") == "skipped":
                continue
            if is_snoozed_and_waiting(rec, now_dt):
                continue
            if can_add(fb):
                add_item(fb)

    return selected


def render_email(items: list[dict], cfg: dict, now_dt: dt.datetime):
    """Render concise HTML + text email: idiot-proof action checklist ONLY (no status/progress report)."""
    day_label = now_dt.strftime("%a %b %-d")
    total_min = sum(int(i.get("est_min", 6)) for i in items)
    subject = f"Job actions — {day_label} ({len(items)} items, ~{total_min}m)"

    chk_url = checklist_url(cfg)
    text_lines = [f"Today's job actions ({len(items)} items, ~{total_min} min):", ""]
    html_rows = []

    for idx, it in enumerate(items, 1):
        done_u = action_url(cfg, it["id"], "done")
        snooze_u = snooze_url(cfg, it["id"])
        skip_u = action_url(cfg, it["id"], "skip")
        title_e = html.escape(it["title"])
        comp_e = html.escape(it["company"])
        act_e = html.escape(it["action"])
        res_e = html.escape(it.get("resume", "Manufacturing"))
        est = int(it.get("est_min", 6))
        url = it.get("url") or ""
        phone = it.get("phone") or ""
        call_win = it.get("call_window") or ""
        script = it.get("script") or ""
        notes = (it.get("notes") or "").strip()
        notes_u = notes_url(cfg, it["id"]) if it.get("notes_form") else ""

        link_html = (
            f'<a href="{html.escape(url)}" style="color:#0b57d0;font-weight:600;text-decoration:none;">{title_e}</a>'
            if url
            else f"<strong>{title_e}</strong>"
        )
        phone_html = ""
        if phone:
            tel = _tel_digits(phone)
            win_txt = f" · {html.escape(call_win)}" if call_win else ""
            phone_html = (
                f'<div style="font-size:13px;margin:4px 0;">'
                f'Call: <a href="tel:{html.escape(tel)}" style="color:#0b57d0;font-weight:600;">{html.escape(phone)}</a>'
                f'<span style="color:#555;">{win_txt}</span></div>'
            )
        script_html = ""
        if script:
            script_html = (
                f'<div style="font-size:12.5px;background:#f8f9fa;border-left:3px solid #1a73e8;'
                f'padding:6px 10px;margin:6px 0 8px 0;color:#202124;">'
                f'<strong>Say:</strong> &ldquo;{html.escape(script)}&rdquo;</div>'
            )
        notes_html = ""
        if notes:
            notes_html = (
                f'<div style="font-size:12.5px;background:#fef7e0;border-left:3px solid #f6c343;'
                f'padding:6px 10px;margin:6px 0 8px 0;color:#202124;">'
                f'<strong>Saved notes:</strong> {html.escape(notes)}</div>'
            )
        notes_btn_html = (
            f'<a href="{html.escape(notes_u)}" style="display:inline-block;padding:5px 12px;background:#1a73e8;color:#fff;'
            f'text-decoration:none;border-radius:4px;font-size:13px;margin-right:8px;">Log answers</a>'
            if notes_u
            else ""
        )

        text_lines.append(f"{idx}. [ ] {it['title']} — {it['company']} (~{est}m, Resume: {it.get('resume', 'Manufacturing')})")
        if phone:
            text_lines.append(f"   Phone: {phone}" + (f" ({call_win})" if call_win else ""))
        text_lines.append(f"   {it['action']}")
        if script:
            text_lines.append(f'   Say: "{script}"')
        if notes:
            text_lines.append(f"   Saved notes: {notes}")
        if url:
            text_lines.append(f"   Apply: {url}")
        if notes_u:
            text_lines.append(f"   Log answers: {notes_u}")
        text_lines.append(f"   Done: {done_u}")
        text_lines.append(f"   Snooze: {snooze_u}")
        text_lines.append(f"   Skip: {skip_u}")
        text_lines.append("")

        html_rows.append(
            f"""<li style="margin-bottom:16px;padding-bottom:14px;border-bottom:1px solid #eee;">
  <div>{link_html} <span style="color:#555;">— {comp_e}</span></div>
  {phone_html}
  <div style="font-size:13px;color:#333;margin:4px 0 6px 0;">{act_e} <em>(~{est}m · Resume: {res_e})</em></div>
  {script_html}
  {notes_html}
  <div>
    {notes_btn_html}
    <a href="{html.escape(done_u)}" style="display:inline-block;padding:5px 12px;background:#188038;color:#fff;text-decoration:none;border-radius:4px;font-size:13px;margin-right:8px;">Done</a>
    <a href="{html.escape(snooze_u)}" style="display:inline-block;padding:5px 12px;background:#fef7e0;color:#b06000;border:1px solid #f6c343;text-decoration:none;border-radius:4px;font-size:13px;margin-right:8px;">Snooze</a>
    <a href="{html.escape(skip_u)}" style="display:inline-block;padding:5px 12px;background:#e8eaed;color:#333;text-decoration:none;border-radius:4px;font-size:13px;">Skip</a>
  </div>
</li>"""
        )

    text_lines.append(f"Checklist page: {chk_url}")
    html_body = f"""<!doctype html>
<html><body style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;max-width:640px;margin:0 auto;padding:16px;color:#202124;">
  <h3 style="margin:0 0 12px 0;">Today's job actions ({len(items)} items, ~{total_min}m)</h3>
  <ol style="padding-left:20px;margin:0;">
    {''.join(html_rows)}
  </ol>
  <p style="margin-top:16px;font-size:13px;"><a href="{html.escape(chk_url)}" style="color:#0b57d0;">Open clickable checklist</a></p>
</body></html>"""
    return subject, html_body, "\n".join(text_lines) + "\n"


def record_run_metrics(now_dt: dt.datetime, items: list[dict], source_stats: dict, sent: bool):
    """Append one compact JSONL telemetry row for weekly-kaizen-preflight.py."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    by_kind: dict[str, int] = {}
    for it in items:
        k = it.get("kind") or "unknown"
        by_kind[k] = by_kind.get(k, 0) + 1
    row = {
        "date": now_dt.date().isoformat(),
        "ts": now_dt.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sent": bool(sent),
        "selected_count": len(items),
        "selected_min": sum(int(i.get("est_min", 6)) for i in items),
        "by_kind": by_kind,
        "sources": source_stats,
    }
    with open(METRICS_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")
    try:
        os.chmod(METRICS_PATH, 0o600)
    except OSError:
        pass


def _load_env_file():
    env = {}
    if not ENV_FILE.is_file():
        return env
    for line in ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def evaluate_peopleready_answers(notes: str) -> dict:
    """Ask a fast LLM whether Robert Frye's answers pass with flying colors (PASS), fail (ABORT -> promote CEG), or need follow-up (NEED_INFO)."""
    notes_clean = (notes or "").strip()
    if not notes_clean:
        return {"verdict": "NEED_INFO", "reason": "No answers entered yet — keeping open to check back tomorrow."}

    system_prompt = (
        "You evaluate a job seeker's call notes from screening a PeopleReady recruiter (Robert Frye) in the East Bay. "
        "The job seeker has a HARDCAP of 2 new staffing agencies (Express is #1; PeopleReady is competing against Certified Employment Group for #2). "
        "Decide strictly:\n"
        "- PASS: ONLY if the recruiter passed with FLYING COLORS — concrete active or recent (last 30d) steady Monday–Friday 1st-shift manufacturing/metal-service-center forklift or shop-helper roles (NOT pure 3PL/warehouse, NOT day-by-day JobStack gigs), multi-month or temp-to-hire duration, AND end time allows making a 6:00 PM class in Oakland.\n"
        "- NEED_INFO: ONLY if the notes indicate they haven't actually spoken yet (voicemail, no answer, call back later).\n"
        "- ABORT: Everything else — vague 'yes we have stuff', 'just sign up on JobStack', day-labor / single-shift gigs, pure 3PL warehouse, wrong shift, or lukewarm/unconvincing answers.\n"
        'Return ONLY valid JSON: {"verdict": "PASS" | "ABORT" | "NEED_INFO", "reason": "1-2 crisp sentences explaining why."}'
    )
    env = _load_env_file()
    or_key = os.environ.get("OPENROUTER_API_KEY") or env.get("OPENROUTER_API_KEY")
    gem_key = os.environ.get("GEMINI_API_KEY") or env.get("GEMINI_API_KEY")

    def _parse_json_reply(text: str) -> dict | None:
        m = re.search(r"\{.*\}", text or "", re.S)
        if not m:
            return None
        try:
            obj = json.loads(m.group(0))
            v = str(obj.get("verdict") or "").upper().strip()
            r = str(obj.get("reason") or "").strip()
            if v in ("PASS", "ABORT", "NEED_INFO") and r:
                return {"verdict": v, "reason": r}
        except Exception:
            return None
        return None

    if or_key:
        try:
            payload = json.dumps({
                "model": "google/gemini-3.5-flash-lite",
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": f"Call notes:\n{notes_clean}"},
                ],
                "response_format": {"type": "json_object"},
                "temperature": 0,
            }).encode("utf-8")
            req = urllib.request.Request(
                "https://openrouter.ai/api/v1/chat/completions",
                data=payload,
                headers={
                    "Authorization": f"Bearer {or_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "astra-job-scout/2.0",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.load(resp)
            content = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
            parsed = _parse_json_reply(content)
            if parsed:
                return parsed
        except Exception:
            pass

    if gem_key:
        try:
            payload = json.dumps({
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": f"Call notes:\n{notes_clean}"}]}],
                "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
            }).encode("utf-8")
            url = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"gemini-flash-lite-latest:generateContent?key={urllib.parse.quote(gem_key)}"
            )
            req = urllib.request.Request(
                url,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.load(resp)
            parts = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
            content = "".join(str(p.get("text") or "") for p in parts)
            parsed = _parse_json_reply(content)
            if parsed:
                return parsed
        except Exception:
            pass

    return {
        "verdict": "NEED_INFO",
        "reason": "AI evaluator unreachable right now — saved your notes and kept open so you can retry or decide manually.",
    }


def send_resend_email(subject: str, html_body: str, text_body: str):
    env = _load_env_file()
    api_key = os.environ.get("RESEND_API_KEY") or env.get("RESEND_API_KEY")
    to_addr = os.environ.get("NOTIFY_EMAIL_TO") or env.get("NOTIFY_EMAIL_TO") or "zazesty@gmail.com"
    from_addr = os.environ.get("NOTIFY_EMAIL_FROM") or env.get("NOTIFY_EMAIL_FROM") or "onboarding@resend.dev"
    if not api_key:
        print("job-scout: RESEND_API_KEY missing; skipped send.", file=sys.stderr)
        return False
    payload = json.dumps({
        "from": from_addr,
        "to": [to_addr],
        "subject": subject,
        "html": html_body,
        "text": text_body,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "astra-job-scout/2.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.status in (200, 201)


def run_daily(dry_run: bool = False, override_date: str | None = None):
    now_dt = now_pt(override_date)
    cfg = load_or_init_config()
    source_stats: dict = {}
    online_jobs = fetch_online_jobs(now_dt, source_stats=source_stats)

    with state_lock():
        state = load_state()
        items = select_daily_items(online_jobs, state, now_dt, cfg=cfg)
        if not items:
            if not dry_run:
                record_run_metrics(now_dt, [], source_stats, sent=False)
            print(f"job-scout: 0 eligible items on {now_dt.date().isoformat()}; skipping email.")
            return 0
        subject, html_body, text_body = render_email(items, cfg, now_dt)
        if dry_run:
            print(f"SUBJECT: {subject}\n")
            print(f"SOURCE STATS: {json.dumps(source_stats)}\n")
            print(text_body)
            return 0
        ok = send_resend_email(subject, html_body, text_body)
        record_run_metrics(now_dt, items, source_stats, sent=ok)
        if ok:
            ts = now_dt.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            for it in items:
                prev = state["items"].get(it["id"], {})
                state["items"][it["id"]] = {
                    **it,
                    "status": "pending",
                    "first_shown_at": prev.get("first_shown_at") or ts,
                    "last_shown_at": ts,
                    "acted_at": prev.get("acted_at"),
                    "notes": prev.get("notes") or it.get("notes"),
                }
            state["last_sent_ids"] = [it["id"] for it in items]
            state["last_sent_date"] = now_dt.date().isoformat()
            save_state(state)
            print(f"job-scout: sent {len(items)} items for {now_dt.date().isoformat()}")
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--date", default=None, help="Override PT date YYYY-MM-DD for testing")
    sub.add_parser("init-config")
    args = ap.parse_args()

    if args.cmd == "init-config":
        cfg = load_or_init_config()
        print(json.dumps({"port": cfg["port"], "funnel_path_len": len(cfg["funnel_path"])}))
        return 0
    return run_daily(dry_run=args.dry_run, override_date=args.date)


if __name__ == "__main__":
    sys.exit(main())
