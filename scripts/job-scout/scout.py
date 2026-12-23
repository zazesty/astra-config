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
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from zoneinfo import ZoneInfo

import discovery
from langdetect import DetectorFactory, LangDetectException, detect_langs

DetectorFactory.seed = 0

PT = ZoneInfo("America/Los_Angeles")
STATE_DIR = Path(os.environ.get("JOB_SCOUT_STATE_DIR", "/root/.local/state/job-scout"))
STATE_PATH = STATE_DIR / "state.json"
CONFIG_PATH = STATE_DIR / "config.json"
LOCK_PATH = STATE_DIR / "state.lock"
METRICS_PATH = STATE_DIR / "metrics.jsonl"
ENV_FILE = Path(os.environ.get("NOTIFY_ENV", "/etc/grok-mcp.env"))

MAX_ITEMS = 7
RESERVE_TARGET = 20
# School hold. Do not restart unsolicited outreach on a calendar date.
COLD_OUTREACH = False
# Pause long-cycle Systems/software roles while prioritizing hands-on forklift & shop tracks.
SYSTEMS_ROLES = False
MIN_ITEMS = 2
MAX_MINUTES = 60
STALE_DAYS = 29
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
    ("oldcastlebuildingenvelope", "Oldcastle BuildingEnvelope"),
    ("silananotechnologies", "Sila Nanotechnologies"),
    ("figureai", "Figure AI"),
    ("ginkgobioworks", "Ginkgo Bioworks"),
    ("tulip", "Tulip"),
    ("paperlessparts", "Paperless Parts"),
    ("samsara", "Samsara"),
]

LEVER_BOARDS = [
    ("penumbrainc", "Penumbra"),
    ("rigetti", "Rigetti"),
    ("zoox", "Zoox"),
    ("ambirobotics", "Ambi Robotics"),
    ("bluebottlecoffee", "Blue Bottle Coffee"),
]

ASHBY_BOARDS = [
    ("machina-labs", "Machina Labs"),
    ("bedrock-robotics", "Bedrock Robotics"),
    ("span", "SPAN"),
    ("1x", "1X"),
    ("Foundational Industries", "Foundational Industries"),
    ("twelve", "Twelve"),
    ("fulcrum", "Fulcrum"),
    ("standardbots", "Standard Bots"),
]

# Workday forces account creation — excluded under the no-login policy.
WORKDAY_BOARDS: list[tuple[str, str]] = []
BAMBOOHR_BOARDS = [
    ("southbaysolutions", "South Bay Solutions"),
    ("pivotalsys", "Pivotal Systems"),
    ("olsonsteel", "Olson Steel"),
]
PAYLOCITY_BOARDS = [
    ("https://recruiting.paylocity.com/recruiting/jobs/All/c3eb3108-ec6a-4180-8380-697d7de90a59/AEM", "Davis Instruments"),
    ("https://recruiting.paylocity.com/recruiting/jobs/All/0826371d-4874-445c-9ec6-e5d359f4b3d7/Golden-State-Assembly-LLC", "Golden State Assembly"),
    ("https://recruiting.paylocity.com/recruiting/jobs/All/06b3cfd5-88b3-498c-847c-9e1687852028/Plasma-Therm-LLC", "CHA Industries"),
]
EXPRESS_BOARDS = []  # Agency is handling placements. Keep only the due follow-up.

# Search both regions, retaining the same city and schedule filters.
CRAIGSLIST_BOARDS = [
    ("eby/mnu", "Craigslist East Bay (Mfg)"),
    ("eby/trd", "Craigslist East Bay (Trades)"),
    ("eby/lab", "Craigslist East Bay (Labor/Forklift)"),
    ("sby/mnu", "Craigslist South Bay (Mfg)"),
    ("sby/trd", "Craigslist South Bay (Trades)"),
    ("sby/lab", "Craigslist South Bay (Labor/Forklift)"),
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
            "weekday_only": True,
            "not_before": "2026-12-14",
            "title": "Follow up with Express Fremont",
            "company": "Express Employment Professionals (Fremont / East Bay)",
            "phone": "510-358-2353",
            "call_window": "8 AM–4:30 PM Monday",
            "action": "If you haven’t heard back, confirm receipt and ask about next steps.",
            "script": ("Hi, I sent my résumé and preferences. Did you receive them, and is there "
                       "anything else you need from me? Please exclude all ITAR-registered shops."),
            "resume": "On file",
            "est_min": 5,
            "url": "",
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


# East Bay and Fremont shop outreach targets. Apply employer exclusions before selection.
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
    r"\b(berkeley|san lorenzo|castro valley|union city|newark|richmond|albany|el cerrito)\b",
    re.I,
)

# Role inclusion patterns:
# Tier A: Systems / Automation / Robotics / Mfg-Tech Implementation
# Tier B: Setup-adjacent Machining / Prototype / Fab / Mold
# Tier C: Hybrid Mfg Forklift / Material Handling (survival safety net)
SYSTEMS_AUTO_ROLE_RE = re.compile(
    r"\b("
    r"automation\s+(?:technician|tech|specialist|integrat\w*|engineer)|"
    r"(?:robotics|cobot|mechatronics)\s+(?:technician|tech|integrat\w*|specialist|deployment|field)|"
    r"manufacturing\s+systems(?:\s+(?:technician|tech|specialist|analyst|engineer|admin\w*))?|"
    r"(?:erp|mes|shop[\s-]*floor\s+systems?)\s+(?:implementation|specialist|admin\w*|analyst|consultant)|"
    r"(?:solutions|implementation|deployment|field\s+application|forward[\s-]*deployed|customer\s+solutions)\s+"
    r"(?:engineer|specialist|technician|tech|architect)|"
    r"(?:internal\s+tools|ai\s+ops|ai\s+automation|workflow\s+automation|industrial\s+automation|controls\s+tech\w*)"
    r")\b",
    re.I,
)
SYSTEMS_MFG_CONTEXT_RE = re.compile(
    r"\b(?:manufactur\w*|machine\s*shop|cnc\b|robotics?|cobot|automation|erp\b|mes\b|"
    r"industrial|hardware|factory|shop\s*floor|plc\b|mtconnect|opc[\s-]*ua|cad\b|cam\b|"
    r"tulip|fulcrum|paperless\s+parts|standard\s+bots|samsara|fictiv|formlabs|zipline)\b",
    re.I,
)
SETUP_ADJACENT_RE = re.compile(
    r"\b(?:set[\s-]*ups?|apprentice\w*|trainee|prototype|r&d|research\s+and\s+development|"
    r"cam\b|fusion\s*360|mastercam|program(?:ming|mer)|tooling|workholding|fixtur\w*|high[\s-]*mix)\b",
    re.I,
)
REMOTE_US_RE = re.compile(
    r"\b(?:remote|work\s+from\s+home|anywhere\s+in\s+(?:the\s+)?u\.?s\.?a?)\b",
    re.I,
)
NON_US_REMOTE_RE = re.compile(
    r"\b(?:uk|united\s+kingdom|canada|europe|emea|apac|latam|india|germany|france|australia|mexico|brazil|japan|singapore)\b",
    re.I,
)
SENIOR_SYS_EXP_RE = re.compile(r"\b(?:[5-9]|1\d)\+?\s*(?:-\s*\d+\s*)?(?:years?|yrs?)\b", re.I)

MFG_HANDLING_ROLE_RE = re.compile(
    r"\b("
    r"fork\s*lift|lift\s+operator|material\s*handl\w*|shipping\s*(?:and|&|/)\s*receiving|production\s*support|"
    r"manufacturing\s*(?:operations?\s*)?(?:associates?|operators?|technicians?|techs?|support)|"
    r"warehouse\s*(?:associates?|operators?)|"
    r"metal\s*service|yard\s*(?:worker|operator|hand)|receiving\s*clerk|order\s*puller"
    r")\b",
    re.I,
)
LIFT_TITLE_RE = re.compile(r"\b(?:fork\s*lift|lift\s+operator|counterbalance)\b", re.I)
REACH_TRUCK_RE = re.compile(
    r"\b(?:reach\s*truck\w*|stand[\s-]*up\s*(?:reach|fork\s*lift|lift)|cherry\s*picker|turret\s*truck)\b",
    re.I,
)
COUNTERBALANCE_RE = re.compile(r"\b(?:sit[\s-]*down|counterbalance)\b", re.I)
CALM_DIRECT_RE = re.compile(
    r"\b(?:costco|peet'?s|blue\s+bottle|trader\s+joe'?s|whole\s+foods|ikea|rei\b)\b",
    re.I,
)
HIGH_TEMPO_DIST_RE = re.compile(
    r"\b(?:cold\s*(?:storage|chain)|produce|perishable|freshpoint|sysco|us\s*foods|international\s+paper|"
    r"corrugated|high[\s-]*volume\s+(?:distribution|warehouse)|fast[\s-]*paced\s+distribution)\b",
    re.I,
)
CALM_METHODICAL_RE = re.compile(
    r"\b(?:high[\s-]*mix|low[\s-]*volume|prototype|r&d|research\s+and\s+development|"
    r"iso\s*13485|gmp\b|medtech|medical\s+device|precision\s+machin\w*|first[\s-]*article|"
    r"custom\s+(?:parts?|fabrication|machining))\b",
    re.I,
)
CHAOS_TEMPO_RE = re.compile(
    r"\b(?:fast[\s-]*paced|high[\s-]*volume|quotas?|mandatory\s+overtime|forced\s+overtime|"
    r"high[\s-]*speed\s+(?:production|line)|metrics[\s-]*driven|piece[\s-]*rate)\b",
    re.I,
)
CALM_REPUTATION_EMPLOYERS_RE = re.compile(
    r"\b(?:costco|peet'?s|blue\s+bottle|trader\s+joe'?s|rei\b|"
    r"penumbra|outset\s+medical|veracyte|twist\s+bioscience|natera|butterfly\s+network|"
    r"formlabs|sila\s+nanotechnologies|davis\s+instruments|hayward\s+quartz|"
    r"moss\s+precision|mizuho\s+osi|span\b|twelve\b)\b",
    re.I,
)
CHAOS_REPUTATION_EMPLOYERS_RE = re.compile(
    r"\b(?:tesla|neuralink|sysco|us\s*foods|freshpoint|international\s+paper|"
    r"fedex|ups\b|xpo\s*logistics|dhl\s*supply|ryder|maersk|tellworks|geodis|gxo|"
    r"chewy|instacart|doordash)\b",
    re.I,
)
THIRD_PARTY_LOGISTICS_RE = re.compile(
    r"\b(?:3pl\b|third[\s-]*party\s*logistics|logistics\s*(?:provider|solutions|services)|"
    r"freight\s*forwarding|drayage|transload\w*|maersk|tellworks|xpo\s*logistics|dhl\s*supply|ryder|geodis|gxo)\b",
    re.I,
)
PRODUCTION_SUPPORT_ROLE_RE = re.compile(
    r"\b(?:materials? (?:coordinator|specialist|technician)|stockroom|stock clerk|stores clerk"
    r"|inventory (?:control|clerk|specialist|coordinator|associate)|kit(?:ter|ting)|material runner|tugger"
    r"|(?:shipping|receiving) (?:associate|clerk|coordinator)|ship\s*/\s*receiving"
    r"|warehouseperson|water spider|warehouse (?:technician|clerk|worker)"
    r"|production (?:associate|clerk|operator|technician|worker))\b",
    re.I,
)
SHOP_SUPPORT_ROLE_RE = re.compile(
    r"\b(?:shop (?:assistant|hand)|fabrication (?:helper|assistant)|finishing technician|"
    r"metal finisher|sawyer|machine operator)\b|^operator$",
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
    r"electro[\s-]*mechanical|"
    r"amazon\b|fulfillment\s*center|package\s*handler|parcel\s*sorter|fedex\s*ground|ups\s*package|"
    r"senior\s*engineer|staff\s*engineer|principal\s*engineer|director|manager|vp\b|"
    r"software\s*engineer|accountant|recruiter|sales\s*rep|"
    r"cdl\b|delivery\s*driver|truck\s*driver|plumber|electrician|hvac\b|carpenter|automotive|auto\s*mechanic|maintenance\s*mechanic|facilities\s*(?:tech\w*|mechanic|maintenance)|welder\w*|powder[\s-]*coat\s*painter|painter\b"
    r")\b",
    re.I,
)
BAD_SHIFT_RE = re.compile(
    r"\b(2nd\s*shift|second\s*shift|3rd\s*shift|third\s*shift|night\s*shift|graveyard|swing\s*shift|weekend\s*shift|part[\s-]*time)\b",
    re.I,
)
# Schedules ending at 5:30 PM or later conflict with 6:00 PM Laney class in Oakland
LATE_END_RE = re.compile(
    r"(?:[-–—]|\b(?:to|until|ends?(?:\s+at)?|off\s+(?:at|by))\b)\s*"
    r"(?:(?:0?5:[3-5]\d|(?:0?[6-9]|1[01])(?::[0-5]\d)?)\s*p(?:\.?m)?\b"
    r"|(?:17:[3-5]\d|(?:1[89]|2[0-3]):[0-5]\d)\b)",
    re.I,
)
# Ads sometimes give a daytime start but leave the end's PM implicit.
IMPLICIT_LATE_END_RE = re.compile(
    r"(?:\b(?:0?[1-9]|1[0-2])(?::[0-5]\d)?\s*(?:[ap](?:\.?m\.?)?\s*)?(?:[-–—]|\bto\b)"
    r"|\b(?:until|ends?(?:\s+at)?|off\s+(?:at|by))\b)"
    r"\s*0?5:[3-5]\d\b(?!\s*[ap](?:\.?m)?\b)",
    re.I,
)
DAY_SHIFT_RE = re.compile(r"\b(?:day(?:time)?|first|1st)\s+shift\b", re.I)
SHIFT_CONTEXT_RE = re.compile(
    r"\b(?:shift|schedule|hours|mon(?:day)?\s*(?:[-–—]|to|through|thru)\s*fri(?:day)?)\b",
    re.I,
)
ROTATING_SHIFT_RE = re.compile(
    r"\b(?:rotating shifts?|rotate (?:between|through) shifts?|"
    r"(?:must|required to)\s+(?:be able to\s+|be available to\s+)?work\s+(?:all|both|any) shifts?)\b",
    re.I,
)
CLOCK_RANGE_RE = re.compile(
    r"(?<![\w./])(?P<start>[0-2]?\d(?::[0-5]\d)?)\s*(?P<start_period>[ap](?:\.?m\.?)?)?"
    r"\s*(?:[-–—]|\bto\b)\s*"
    r"(?P<end>[0-2]?\d(?::[0-5]\d)?)\s*(?P<end_period>[ap](?:\.?m\.?)?)?(?![\w:])",
    re.I,
)
# Machining/laser roles requiring 3+ years experience are out of reach for entry Machine Tech student
HIGH_EXP_RE = re.compile(
    r"\b(?:[3-9]|1\d)\+?\s*(?:-\s*\d+\s*)?(?:years?|yrs?)\b",
    re.I,
)
# Positive manufacturing/shop/forklift context required when filtering generic warehouse S&R bodies
MFG_CONTEXT_RE = re.compile(
    r"\b(?:metal service|steel supply|metal fab\w*|sheet metal|bar stock|steel plate|"
    r"machine shop|cnc|machined parts|factory|fabrication shop|production (?:team|support|"
    r"schedules?|materials?|equipment|areas?|operations?|workers?|cells?)|"
    r"(?:support\w*|supply\w*|for|to|feed\w*) (?:the )?production|line replenishment)\b", re.I,
)
MEDTECH_RE = re.compile(
    r"\b(medtech|medical|biotech|iso\s*13485|gmp|clinical|surgical|diagnostic|healthcare|therapeutics|genomics|bioscience|optical)\b",
    re.I,
)
PRODUCTION_SITE_RE = re.compile(
    r"\b(?:manufactur\w*|fabricat\w*|machine shop|shop floor|production (?:line|floor)|"
    r"semiconductor|food processing|roasting plant|raw materials|finished goods|gmp)\b",
    re.I,
)
FORKLIFT_DUTY_RE = re.compile(
    r"\b(?:operat\w*|driv\w*|us(?:e|ing)|load\w*|unload\w*|mov\w*)\b"
    r"[^.!?\n]{0,85}\b(?:fork\s*lift\w*|counterbalance|powered industrial trucks?)\b"
    r"|\bfork\s*lifts?\b[^.!?\n]{0,30}\b(?:operat\w*|driv\w*)\b"
    r"|\bfork\s*lift (?:operation|operating|driving)\b",
    re.I,
)
STAGING_DUTY_RE = re.compile(
    r"\b(?:stag\w*|kit(?:s|ting)?|replenish\w*|issu\w*|deliver\w*|pull\w*|bring\w*|"
    r"supply\w*|supplies|organize\w*)\b[^.!?\n]{0,110}\b"
    r"(?:materials?|parts|components|tooling|fixtures|production|work orders?|assemblies)\b"
    r"|\b(?:material staging|production kitting|line replenishment)\b",
    re.I,
)
STOCK_DUTY_RE = re.compile(
    r"\b(?:receiv\w*|verif\w*|inspect\w*|unload\w*|pack\w*|pick\w*)\b"
    r"[^.!?\n]{0,90}\b(?:parts|components|materials?|shipments?|freight|orders?|trucks?|stock)\b",
    re.I,
)
SHOP_DUTY_RE = re.compile(
    r"\b(?:set\s*up|operat\w*|us(?:e|ing)|utiliz\w*|run\w*|adjust\w*)\b[^.!?\n]{0,85}\b"
    r"(?:saws?|lathes?|mills?|press brakes?|cnc|machine tools?)\b"
    r"|\b(?:deburr\w*|cut(?:ting)? stock|cut raw material|tool changes?)\b",
    re.I,
)
NONUNIFORM_DUTY_RE = re.compile(
    r"\b(?:sheet (?:metal|plate)|bar stock|tooling|fixtures|steel plate|oversi[sz]ed loads|"
    r"irregular loads|prototype parts|raw steel|glass racks|bar and plate|tubing)\b",
    re.I,
)
MEASUREMENT_DUTY_RE = re.compile(
    r"\b(?:read\w*|interpret\w*|us(?:e|ing)|verif\w*|measur\w*)\b[^.!?\n]{0,85}\b"
    r"(?:blueprints?|engineering drawings?|calipers?|micrometers?|part dimensions?)\b",
    re.I,
)
TRAINING_DUTY_RE = re.compile(
    r"\b(?:learn\w*|train\w*|shadow\w*|coach\w*|mentor\w*)\b[^.!?\n]{0,85}\b"
    r"(?:setups?|tooling|programming|programs|machin\w*|metrology|shop equipment)\b",
    re.I,
)
DUTY_SECTION_RE = re.compile(
    r"^\s*(?:qualifications?|requirements?|education|experience|what (?:you.ll bring|we.look for)|"
    r"minimum (?:requirements|qualifications)|preferred (?:skills|qualifications)|skills|competencies|benefits)(?:\s|:|$)",
    re.I,
)
DUTY_HEADING_RE = re.compile(
    r"^\s*(?:responsibilities|duties|what you(?:.ll| will) do|what to expect|essential functions|"
    r"the job you will perform|role overview|job (?:summary|duties)|summary)(?:\s|:|$)",
    re.I,
)
REQUIREMENT_LINE_RE = re.compile(
    r"\b(?:experience|certification|certified|license|licen[cs]ure|familiarity)\b"
    r"[^.!?\n]{0,45}\b(?:preferred|required|needed|a plus|desirable)\b"
    r"|^\s*[-•*]?\s*(?:experience|certification|ability|knowledge|familiarity)\b",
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


# Keep the original posting URL as the stable identity for Done/Snooze.
# Mail clients can rewrite the space in this board name. Only accept a UUID.
FOUNDATIONAL_BOARD = "https://jobs.ashbyhq.com/Foundational%20Industries/"
POSTING_ID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")


def email_link(cfg, url):
    if url.startswith(FOUNDATIONAL_BOARD):
        job_id = url[len(FOUNDATIONAL_BOARD):].rstrip("/").removesuffix("/application")
        if POSTING_ID.fullmatch(job_id):
            return f"{cfg['funnel_base_url']}{cfg['funnel_path']}/apply/{job_id}"
    return url


# Only a standalone first-person registration statement from a direct employer
# counts. "No ITAR requirement for this job" gives no information about the shop.
NON_REGISTRATION = re.compile(
    r"^(?:we are|our company is) not (?:ITAR[- ]registered|registered (?:under|with) ITAR)\.?$",
    re.I | re.M,
)
FOUNDATIONAL_ROLES = ("Material Handler", "Operator")
# Portals that force account creation before submitting an application.
LOGIN_WALL_URL_RE = re.compile(
    r"(?:myworkdayjobs\.com|careers\.mizuhosi\.com|successfactors\.|sapsf\.com|"
    r"taleo\.net|icims\.com|ultipro\.com|ukg\.net|paycomonline\.net|"
    r"(?:workforcenow|recruiting|myjobs)\.adp\.com|brassring\.com|dayforcehcm\.com)",
    re.I,
)
LOGIN_WALL_HTML_RE = re.compile(
    r"(?:myworkdayjobs\.com|sapsf\.com|successfactors|j2w\.|taleo\.net|icims\.com|"
    r"ultipro\.com|paycomonline\.net|dayforcehcm\.com)",
    re.I,
)

# Employer-level evidence applies even to a neutral job ad.
# https://machinalabs.ai/quality and https://www.xometry.com/capabilities/data-protection/
# https://www.adprecision.com/ advertises ITAR registration and defense work.
BLOCKED_EMPLOYERS = {"machina labs", "xometry", "a&d precision", "a&d precision inc."}
DEFENSE_MARKETING = re.compile(
    r"\b(?:ITAR[- ](?:registered|certified|compliant)|registered (?:under|with) ITAR|"
    r"defen[cs]e (?:contractor|customers|clients|industry|sector|market|solutions|manufacturing)|"
    r"(?:serving|serve|supporting|support|supply) (?:the )?(?:U\.S\. )?(?:military|warfighters?|department of defense)|"
    r"aerospace (?:&|and) defen[cs]e|military (?:customers|contracts|applications))\b", re.I,
)
# Only read employer-controlled pages, never arbitrary links in a vacancy.
EMPLOYER_PAGES = {
    "Foundational Industries": "https://foundational.industries/mission",
    "South Bay Solutions": "https://southbaysolutions.com/",
    "Rigetti": "https://www.rigetti.com/",
    "Formlabs": "https://formlabs.com/",
    "Fictiv": "https://www.fictiv.com/",
    "Flex": "https://flex.com/",
    "Hyve Solutions": "https://hyvesolutions.com/",
    "Bloom Energy": "https://www.bloomenergy.com/",
    "Bedrock Robotics": "https://bedrockrobotics.com/",
    "Lucid Motors": "https://lucidmotors.com/",
    "Zoox": "https://zoox.com/",
    "Zipline": "https://www.flyzipline.com/",
    "Pivot Bio": "https://www.pivotbio.com/",
    "Zenni Optical": "https://www.zennioptical.com/",
    "Twist Bioscience": "https://www.twistbioscience.com/",
    "Natera": "https://www.natera.com/",
    "Veracyte": "https://www.veracyte.com/",
    "Freenome": "https://www.freenome.com/",
    "Outset Medical": "https://www.outsetmedical.com/",
    "Neuralink": "https://neuralink.com/",
    "Butterfly Network": "https://www.butterflynetwork.com/",
    "Oldcastle BuildingEnvelope": "https://www.obe.com/",
    "Sila Nanotechnologies": "https://www.silanano.com/",
    "SPAN": "https://www.span.io/",
    "1X": "https://www.1x.tech/",
    "Peet's Coffee": "https://www.peets.com/",
}


def advertises_defense(employer):
    page = EMPLOYER_PAGES.get(employer)
    if not page:
        return False
    try:
        markup = _http_text(page, timeout=6)
    except (OSError, ValueError):
        return False  # Missing information is not a positive signal.
    visible = posting_html_to_text(re.sub(r"<(script|style)\b.*?</\1>", "", markup, flags=re.I | re.S))
    return bool(DEFENSE_MARKETING.search(NON_REGISTRATION.sub("", visible)))


def is_foundational(item):
    return (item.get("url", "").startswith(FOUNDATIONAL_BOARD)
            or item.get("employer") == "Foundational Industries"
            or item.get("company", "").startswith("Foundational Industries"))


def permitted(item, now):
    """Shared by selection, mail, checklist and historical application links."""
    if not COLD_OUTREACH and (item.get("kind") in ("call", "cold", "walkin", "fallback")
                              or item.get("id", "").startswith("reminder-walkins")):
        return False
    if is_weekend(now) and (item.get("phone") or item.get("weekday_only") or item.get("kind") == "warm"):
        return False
    if item.get("kind") == "online":
        if not SYSTEMS_ROLES and item.get("resume") == "Systems":
            return False
        if item.get("source") == "workday" or LOGIN_WALL_URL_RE.search(item.get("url", "")):
            return False
        location = item.get("location") or item.get("company", "").rsplit("(", 1)[-1].rstrip(")")
        allow_remote = item.get("resume") == "Systems" and remote_us_location(location)
        if not (local_job_location(location) or allow_remote) or (not allow_remote and SOUTH_RE.search(item.get("title", ""))):
            return False
    if item.get("id") == "warm-express" or item.get("source") == "express":
        return False
    if item.get("id") == "setup-express-onboard":
        return now.weekday() == 0 and now.date() >= dt.date(2026, 12, 14)
    if item.get("kind") in ("setup", "warm", "reminder"):
        return True
    if is_foundational(item) and item.get("title") not in FOUNDATIONAL_ROLES:
        return False
    employer = item.get("employer") or item.get("company", "").split(" (")[0].split(" —")[0]
    return (employer.casefold() not in BLOCKED_EMPLOYERS
            and not item.get("defense_marketing")
            and not DEFENSE_RE.search(f"{item.get('company', '')} {item.get('title', '')}"))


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


def posting_language(text: str) -> str:
    try:
        likely = detect_langs(text)[0]
    except LangDetectException:
        return ""
    return likely.lang if likely.prob >= 0.85 else ""


def is_spanish_only(body: str) -> bool:
    if posting_language(body) != "es":
        return False
    # A bilingual posting can have a Spanish majority and still give usable English details.
    for section in re.split(r"\n+|(?<=[.!?])\s+", body):
        if len(section.split()) >= 6 and posting_language(section) == "en":
            return False
    return True


def _clock_minutes(value: str, period: str | None) -> int | None:
    hour, _, minute = value.partition(":")
    hours = int(hour)
    if period:
        if not 1 <= hours <= 12:
            return None
        hours = hours % 12 + (12 if period.lower().startswith("p") else 0)
    if hours > 23:
        return None
    return hours * 60 + int(minute or "0")


def day_schedule(title: str, body: str) -> tuple[str, int | None] | None:
    """Return a usable shift and end time, or None when the known hours conflict."""
    text = f"{title}\n{body}"
    if ROTATING_SHIFT_RE.search(text):
        return None
    conflict = any(pattern.search(text) for pattern in (BAD_SHIFT_RE, LATE_END_RE, IMPLICIT_LATE_END_RE))
    day_advertised = bool(DAY_SHIFT_RE.search(text))
    choices = []
    day_choices = []
    previous_heading = ""
    for section in re.split(r"[;|\n]+|\s+\bor\b\s+", text, flags=re.I):
        if not section.strip():
            continue
        heading = previous_heading
        previous_heading = section.strip() if section.rstrip().endswith(":") else ""
        named_day = bool(DAY_SHIFT_RE.search(f"{heading} {section}"))
        if BAD_SHIFT_RE.search(f"{heading} {section}") and not named_day:
            continue
        if not (named_day or SHIFT_CONTEXT_RE.search(f"{heading} {section}") or DAY_SHIFT_RE.search(title)):
            continue
        for clock in CLOCK_RANGE_RE.finditer(section):
            start, end = clock["start"], clock["end"]
            start_period, end_period = clock["start_period"], clock["end_period"]
            if not (start_period or end_period or (":" in start and ":" in end)):
                continue
            start_minutes = _clock_minutes(start, start_period)
            end_minutes = _clock_minutes(end, end_period)
            if start_minutes is None or end_minutes is None:
                continue
            if not end_period and end_minutes <= start_minutes:
                end_minutes += 12 * 60
            if start_minutes >= 12 * 60 or end_minutes >= 17 * 60 + 30:
                conflict = True
                continue
            if end_minutes <= start_minutes:
                continue
            # A time window for contacting a recruiter is not evidence of a full work shift.
            if end_minutes - start_minutes < 6 * 60:
                continue
            choice = (clock.group().strip(), end_minutes)
            choices.append(choice)
            if named_day:
                day_choices.append(choice)
    if conflict:
        return min(day_choices, key=lambda choice: choice[1]) if day_choices else None
    if choices:
        return min(choices, key=lambda choice: choice[1])
    return ("Day shift, hours unlisted" if day_advertised else "", None)


def duty_text(body: str) -> str:
    duties = []
    in_requirements = False
    for line in body.splitlines():
        if DUTY_HEADING_RE.match(line):
            in_requirements = False
        elif DUTY_SECTION_RE.match(line):
            in_requirements = True
        if not in_requirements and not REQUIREMENT_LINE_RE.search(line):
            duties.append(line)
    return "\n".join(duties)


def learning_duties(body: str) -> tuple[int, list[str]]:
    action_text = duty_text(body)
    signals = [
        (FORKLIFT_DUTY_RE, 23, "Operate a forklift or powered lift"),
        (SHOP_DUTY_RE, 22, "Run shop equipment or work directly on parts"),
        (STAGING_DUTY_RE, 20, "Stage, kit, or organize materials"),
        (STOCK_DUTY_RE, 10, "Receive, check, or move material by hand"),
        (MEASUREMENT_DUTY_RE, 8, "Read prints or measure parts"),
        (TRAINING_DUTY_RE, 12, "Learn setup, tooling, or machining on the job"),
    ]
    score = 0
    labels = []
    for pattern, points, label in signals:
        if pattern.search(action_text):
            score += points
            labels.append(label)
    if FORKLIFT_DUTY_RE.search(action_text) and (STAGING_DUTY_RE.search(action_text) or STOCK_DUTY_RE.search(action_text)):
        score += 16
    if labels and NONUNIFORM_DUTY_RE.search(action_text):
        score += 9
        labels.append("Handle stock, fixtures, or non-uniform parts")
    return score, labels


def potential_role(title: str) -> bool:
    return any(pattern.search(title) for pattern in (
        SYSTEMS_AUTO_ROLE_RE, MFG_HANDLING_ROLE_RE, MACHINING_ROLE_RE, PRODUCTION_SUPPORT_ROLE_RE, SHOP_SUPPORT_ROLE_RE,
    ))


def remote_us_location(location: str) -> bool:
    if not isinstance(location, str):
        return False
    return bool(REMOTE_US_RE.search(location)) and not bool(NON_US_REMOTE_RE.search(location))


def classify_job(title: str, location: str, company: str, body: str = ""):
    """Return dict(score, resume, category) if job passes all filters, else None."""
    blob = f"{title} {company} {location} {body}"
    if DEFENSE_RE.search(f"{title} {company} {location} {NON_REGISTRATION.sub('', body)}"):
        return None
    if re.search(r"\b(?:cnc|machine) (?:machine )?maintenance\b", title, re.I):
        return None
    if EXCLUDED_NICHE_RE.search(title) or EXCLUDED_NICHE_RE.search(company):
        return None
    if REACH_TRUCK_RE.search(title) or (REACH_TRUCK_RE.search(body) and not COUNTERBALANCE_RE.search(f"{title} {body}")):
        return None
    schedule = day_schedule(title, body)
    if schedule is None:
        return None

    is_systems_auto = bool(SYSTEMS_AUTO_ROLE_RE.search(title))
    in_core = bool(CORE_CITIES_RE.search(location))
    is_remote_us = remote_us_location(location)
    is_local = local_job_location(location)
    if is_systems_auto:
        if not (is_local or is_remote_us):
            return None
        if not is_remote_us and SOUTH_RE.search(title):
            return None
        if not SYSTEMS_MFG_CONTEXT_RE.search(blob):
            return None
        if SENIOR_SYS_EXP_RE.search(f"{title} {body}"):
            return None
    else:
        if (not is_local or SOUTH_RE.search(title)
                or any(SOUTH_RE.search(line) for line in body.splitlines()
                       if re.match(r"^\s*(?:job location|work location|location|worksite|based in|site)\s*[:–-]", line, re.I))):
            return None

    is_mfg_handling = bool(MFG_HANDLING_ROLE_RE.search(title))
    is_machining = bool(MACHINING_ROLE_RE.search(title))
    duty_score, duties = learning_duties(body)
    shop_evidence = SHOP_DUTY_RE.search(body)
    if duty_score and (PRODUCTION_SITE_RE.search(blob) or shop_evidence):
        is_mfg_handling = is_mfg_handling or bool(PRODUCTION_SUPPORT_ROLE_RE.search(title))
        shop_support = SHOP_SUPPORT_ROLE_RE.search(title)
        if shop_support and (title.lower() != "operator" or shop_evidence):
            is_machining = True
    if not (is_systems_auto or is_mfg_handling or is_machining):
        return None
    if body and is_spanish_only(body):
        return None

    # Pure CNC Operator postings must show setup/apprentice/prototype/tooling/CAM signals.
    if is_machining and not is_systems_auto and not is_mfg_handling:
        if CNC_OPERATOR_ONLY_RE.search(title) or title.lower() == "operator":
            if not (SETUP_ADJACENT_RE.search(f"{title} {body}") or TRAINING_DUTY_RE.search(body)):
                return None

    # Drop veteran-only machining/laser postings (3+ yrs required)
    if is_machining and not is_mfg_handling and not is_systems_auto and HIGH_EXP_RE.search(f"{title} {body}"):
        return None
    if re.search(r"\bcnc programmer\b", title, re.I) and not re.search(r"\b(?:trainee|apprentice)\b", title, re.I):
        return None

    # When manufacturing/shop context is absent, require forklift/lift operation
    # (keeps raw forklift & 3PL lift work while excluding pure on-foot pick/pack).
    has_mfg_ctx = False
    if is_mfg_handling and not is_machining and not is_systems_auto:
        actions_only = duty_text(body)
        context = f"{title} {company} {actions_only}"
        has_mfg_ctx = bool(
            MFG_CONTEXT_RE.search(context)
            or PRODUCTION_SITE_RE.search(context)
            or SHOP_DUTY_RE.search(actions_only)
        )
        has_forklift = bool(LIFT_TITLE_RE.search(title) or FORKLIFT_DUTY_RE.search(actions_only))
        if not has_mfg_ctx and not has_forklift:
            return None

    score = duty_score + (12 if (in_core or is_remote_us) else 6)
    if is_machining and METAL_SERVICE_RE.search(blob):
        score += 6
    if is_machining and SETUP_ADJACENT_RE.search(f"{title} {body}"):
        score += 8
    if CALM_METHODICAL_RE.search(blob):
        score += 4
    if CHAOS_TEMPO_RE.search(blob):
        score -= 6
    if CALM_REPUTATION_EMPLOYERS_RE.search(company):
        score += 4
    if CHAOS_REPUTATION_EMPLOYERS_RE.search(company):
        score -= 6

    # Loading outbound freight is not production staging. Prefer learning to
    # run shop equipment over shipping-only roles even if both use a lift.
    actions = duty_text(body)
    if (re.search(r"\b(?:shipping|receiving)\b", title, re.I)
            and not SHOP_DUTY_RE.search(actions)
            and not re.search(r"\b(?:stage|deliver|supply|feed|kit)\w*.{0,65}\b(?:production|machines?|machinists?|assembly line)\b", actions, re.I)):
        score -= 24

    schedule_text, end_minutes = schedule
    if end_minutes is not None:
        desired_end = 16 * 60 + (30 if re.search(r"\b(?:oakland|alameda|emeryville)\b", location, re.I) else 0)
        score += max(-10, 12 - abs(end_minutes - desired_end) // 8)
    elif schedule_text:
        score += 4

    # Priority:
    # Pri A = Systems / Automation / Robotics / Mfg-Tech Implementation FIRST;
    # Pri B = Setup-adjacent Machining / Prototype / Fab / Mold SECOND;
    # Pri C = Hybrid mfg forklift / material handling (survival safety net / overflow).
    if is_systems_auto and (is_machining or (is_local and bool(shop_evidence))):
        score += 18
        resume = "Machining"
        category = "machining/systems-hybrid"
        tier = "A"
    elif is_systems_auto:
        score += 18
        resume = "Systems"
        category = "systems/automation"
        tier = "A"
    elif is_machining:
        score += 12
        resume = "Machining"
        category = "machining/setup-adjacent" if SETUP_ADJACENT_RE.search(f"{title} {body}") else "machining/fab/mold"
        tier = "B"
    else:
        score += 8
        tier1_shop = bool(
            re.search(
                r"\b(?:metal\s*service|steel\s*(?:supply|service|distributor)|aluminum\s*(?:supply|service|distributor)|"
                r"bar\s*stock|machine\s*shop|metal\s*fab\w*|sheet\s*metal|precision\s*machin\w*)\b",
                f"{company} {title} {body}",
                re.I,
            )
            or MEDTECH_RE.search(f"{company} {title}")
            or SHOP_DUTY_RE.search(actions)
        )
        is_3pl = bool(THIRD_PARTY_LOGISTICS_RE.search(blob)) and not has_mfg_ctx
        is_calm_direct = bool(CALM_DIRECT_RE.search(f"{company} {title}")) and not is_3pl
        is_high_tempo = bool(HIGH_TEMPO_DIST_RE.search(blob))
        if tier1_shop:
            score += 6
            category = "mfg-handling/tier1-shop"
        elif is_3pl:
            score -= 14
            category = "forklift/tier4-3pl"
        elif is_calm_direct or (has_mfg_ctx and not is_high_tempo):
            score += 3
            category = "forklift/tier2-calm"
        else:
            category = "forklift/tier3-tempo" if is_high_tempo else "forklift/direct"
        resume = "Manufacturing"
        tier = "C"

    return {
        "score": score, "resume": resume, "category": category, "tier": tier,
        "duties": duties, "duty_score": duty_score, "schedule": schedule_text,
    }


def _http_json(url: str, timeout: int = 8, query: dict | None = None):
    headers = {"User-Agent": "astra-job-scout/2.0", "Accept": "application/json"}
    payload = None
    if query is not None:
        headers["Content-Type"] = "application/json"
        payload = json.dumps(query).encode()
    req = urllib.request.Request(url, headers=headers, data=payload)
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


def posting_html_to_text(markup: str) -> str:
    """Keep line breaks between blocks so descriptions can be screened by section."""
    markup = html.unescape(markup)
    markup = re.sub(r"<(?:br\b[^>]*|/(?:p|div|li|h[1-6]|tr))>", "\n", markup, flags=re.I)
    markup = html.unescape(re.sub(r"<[^>]+>", " ", markup))
    return "\n".join(" ".join(line.split()) for line in markup.splitlines()).strip()


def extract_craigslist_body(post_html: str) -> str:
    """Extract plain text from Craigslist <section id='postingbody'>."""
    m = re.search(r'<section\s+id="postingbody"[^>]*>(.*?)</section>', post_html, re.S | re.I)
    if not m:
        return ""
    txt = posting_html_to_text(m.group(1))
    txt = re.sub(r"QR Code Link to This Post", "", txt, flags=re.I)
    return txt.strip()


def recent_posting(value, now: dt.datetime, max_days: int | None = None) -> bool:
    """Validate provider publication date; enforce max_days only when requested (e.g. Craigslist)."""
    try:
        if isinstance(value, (int, float)):
            posted = dt.datetime.fromtimestamp(value / 1000, PT).date()
        elif len(value or "") == 10:
            posted = dt.date.fromisoformat(value)
        else:
            published = dt.datetime.fromisoformat((value or "").replace("Z", "+00:00"))
            posted = published.astimezone(PT).date() if published.tzinfo else published.date()
    except (TypeError, ValueError, OverflowError, OSError):
        return False
    age = (now.astimezone(PT).date() - posted).days
    if age < 0:
        return False
    return True if max_days is None else age <= max_days


def online_job(source: str, prefix: str, title: str, loc: str, company: str, url: str, fit: dict) -> dict:
    schedule = fit.get("schedule") or "Confirm weekday first-shift hours"
    return {
        "id": prefix + hashlib.sha1(url.encode()).hexdigest()[:12],
        "kind": "online",
        "source": source,
        "employer": company if source not in ("craigslist", "express") else "",
        "title": title,
        "company": f"{company} ({loc})",
        "location": loc,
        "action": f"Apply with {fit['resume']} resume. Confirm the shift gets you to Laney by 6 PM.",
        "resume": fit["resume"],
        "est_min": 6,
        "url": url,
        "tier": fit["tier"],
        "category": fit["category"],
        "score": fit["score"],
        "duties": fit["duties"],
        "duty_score": fit["duty_score"],
        "schedule": schedule,
    }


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
        slug = urllib.parse.unquote(urllib.parse.urlsplit(url).path).replace("-", " ")
        if SOUTH_RE.search(slug) or SOUTH_RE.search(loc):
            continue
        match = CORE_CITIES_RE.search(slug) or NEARBY_EB_RE.search(slug)
        slug_loc = loc or (match[0] if match else "")

        if not potential_role(title) or not (CORE_CITIES_RE.search(slug_loc) or NEARBY_EB_RE.search(slug_loc)):
            continue
        post_body = ""
        if fetch_body is not None:
            try:
                post_body = (fetch_body(url) or "").strip()
            except Exception:
                continue
            if not post_body or re.search(r"\b(?:in|based in|location:|located in)\s+(?:" + SOUTH_RE.pattern + ")", post_body, re.I):
                continue
        res = classify_job(title, slug_loc, source_label, body=post_body)
        if res:
            results.append(online_job("craigslist", "cl-", title, slug_loc, source_label, url, res))
    return results


SOUTH_RE = re.compile(
    r"\b(?:milpitas|santa[ -]clara|san[ -]jos[eé]|sunnyvale|cupertino|mountain view|"
    r"palo alto|campbell|los gatos|south bay|morgan hill|gilroy|saratoga)\b", re.I)
OTHER_STATE = re.compile(
    r"\b(?:AL|AK|AZ|AR|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|"
    r"MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC)\b", re.I)


def local_job_location(location: str) -> bool:
    if not isinstance(location, str) or SOUTH_RE.search(location):
        return False
    loc = re.sub(r"\s+", " ", location).strip()
    city = CORE_CITIES_RE.search(loc) or NEARBY_EB_RE.search(loc)
    if not city or OTHER_STATE.search(loc) or re.search(r"\b(?:San Francisco|Livermore|Pleasanton|Dublin|San Mateo|Foster City|Redwood City|Concord|Walnut Creek|Mountain View)\b", loc, re.I):
        return False
    # Reject city names embedded in an unrelated county or outside California.
    tail = loc[city.end():].strip(" ,–-")
    if tail and not re.match(
        r"^(?:CA\b|California\b|USA?\b|\d{5}\b|[/|(]|[-–]|"
        r"(?:north|south|east|west|central|downtown|uptown|hills|lake\s+merritt|temescal|piedmont|rockridge|point|annex)\b)",
        tail,
        re.I,
    ):
        return False
    return not re.search(r"\b(?:county|delaware|new jersey|virginia|ohio|nebraska|new york)\b", loc, re.I)


def resolve_posting_location(location: str, body: str) -> str:
    """Some employer boards give a region while the posting header gives the actual site."""
    if SOUTH_RE.search(location) or local_job_location(location) or "bay area" not in location.lower():
        return location
    for line in [line.strip() for line in body.splitlines() if line.strip()][:3]:
        for city in (CORE_CITIES_RE, NEARBY_EB_RE):
            match = city.search(line)
            if match and re.match(r",\s*(?:CA|California)\b", line[match.end():], re.I):
                return f"{match.group()}, CA"
    return location


def live_detail(fetch, url: str):
    """Skip a requisition that closed between the index and detail requests."""
    try:
        return fetch(url)
    except urllib.error.HTTPError as error:
        if error.code in (404, 410):
            return None
        raise


def fetch_bamboohr_records(slug: str, now: dt.datetime):
    root = f"https://{slug}.bamboohr.com/careers"
    for opening in _http_json(f"{root}/list").get("result", []):
        title = opening.get("jobOpeningName") or ""
        location = opening.get("location") or {}
        loc = ", ".join(filter(None, (location.get("city"), location.get("state"))))
        if not potential_role(title) or not local_job_location(loc):
            continue
        job_id = opening["id"]
        result = live_detail(_http_json, f"{root}/{job_id}/detail")
        if result is None:
            continue
        detail = result["result"]["jobOpening"]
        if detail.get("jobOpeningStatus") != "Open" or not recent_posting(detail.get("datePosted"), now):
            continue
        yield (
            title.strip(), loc, detail.get("jobOpeningShareUrl") or f"{root}/{job_id}",
            posting_html_to_text(detail.get("description") or ""),
        )


def fetch_workday_records(root: str, now: dt.datetime):
    seen = set()
    for search in ("material handler", "shipping receiving", "warehouse", "machine operator"):
        query = {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": search}
        total = None
        while True:
            page = _http_json(f"{root}/jobs", query=query)
            if total is None:
                total = page.get("total")
            postings = page.get("jobPostings") or []
            if not postings:
                break
            for posting in postings:
                title = posting.get("title") or ""
                loc = posting.get("locationsText") or ""
                path = posting.get("externalPath") or ""
                if not path.startswith("/job/") or path in seen or not potential_role(title):
                    continue
                if not (local_job_location(loc) or re.fullmatch(r"\d+ locations?", loc, re.I)):
                    continue
                seen.add(path)
                relative = posting.get("postedOn") or ""
                age = re.search(r"\b(\d+)\+?\s+days?\b", relative, re.I)
                if age and int(age[1]) > STALE_DAYS:
                    continue
                result = live_detail(_http_json, root + path)
                if result is None:
                    continue
                detail = result.get("jobPostingInfo") or {}
                posted = detail.get("startDate")
                if posted and not recent_posting(posted, now):
                    continue
                if not posted and not (age or re.search(r"today|yesterday", relative, re.I)):
                    continue
                end_date = detail.get("endDate")
                if end_date and dt.date.fromisoformat(end_date[:10]) < now.astimezone(PT).date():
                    continue
                locations = [detail.get("location") or loc, *(detail.get("additionalLocations") or [])]
                loc = next((place for place in locations if local_job_location(place)), "")
                if loc:
                    yield title, loc, detail.get("externalUrl"), posting_html_to_text(detail.get("jobDescription") or "")
            query["offset"] += len(postings)
            if len(postings) < query["limit"] or query["offset"] >= min(total or 80, 80):
                break


def fetch_express_records(office: str, now: dt.datetime):
    index = _http_text(f"https://www.expresspros.com/{office}/search-jobs", timeout=8)
    links = re.findall(r'<a\s+href="[^"]*job-detail\?jobId=(\d+)"[^>]*>([^<]+)</a>', index, re.I)
    requisitions = {}
    for job_id, title in dict.fromkeys(links):
        title = html.unescape(title).strip()
        if not potential_role(title):
            continue
        url = f"https://jobs.expresspros.com/job/{job_id}"
        page = live_detail(_http_text, url)
        if page is None:
            continue
        for markup in re.findall(r'<script\b[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', page, re.S | re.I):
            try:
                posting = json.loads(markup)
                if posting.get("@type") != "JobPosting":
                    continue
                posted = dt.datetime.strptime(posting.get("datePosted", ""), "%m/%d/%Y").date()
            except (AttributeError, ValueError):
                continue
            if not recent_posting(posted.isoformat(), now):
                continue
            address = (posting.get("jobLocation") or {}).get("address") or {}
            loc = ", ".join(filter(None, (address.get("addressLocality"), address.get("addressRegion"))))
            if local_job_location(loc):
                body = posting_html_to_text(posting.get("description") or "")
                salary = (posting.get("baseSalary") or {}).get("value") or {}
                pay_range = tuple(float(value) for value in re.findall(r"\d+(?:\.\d+)?", str(salary.get("value", ""))))
                # Recruiters can publish a revised requisition for the same placement.
                specialty = re.search(r"\b(?:chemicals?|semiconductor|cold storage|food production|sheet metal)\b", body, re.I)
                key = url
                if pay_range and specialty:
                    key = (title.casefold(), " ".join(loc.lower().split()), pay_range, specialty[0].lower().rstrip("s"))
                previous = requisitions.get(key)
                if previous is None or posted > previous[0]:
                    requisitions[key] = (posted, (title, loc, url, body))
    for _, record in requisitions.values():
        yield record


def fetch_paylocity_records(board_url: str, now: dt.datetime):
    page = _http_text(board_url, timeout=10)
    match = re.search(r"window\.pageData\s*=\s*(\{.*?\});\s*</script>", page, re.S)
    if not match:
        return
    data = json.loads(match.group(1))
    for job in data.get("Jobs") or []:
        title = (job.get("JobTitle") or "").strip()
        jid = job.get("JobId")
        if not title or not jid or not potential_role(title):
            continue
        if not recent_posting(job.get("PublishedDate"), now):
            continue
        loc_info = job.get("JobLocation") or {}
        loc = ", ".join(filter(None, (loc_info.get("City"), loc_info.get("State")))) or (job.get("LocationName") or "")
        if not local_job_location(loc):
            continue
        detail_url = f"https://recruiting.paylocity.com/Recruiting/Jobs/Details/{jid}"
        body = ""
        try:
            detail_html = _http_text(detail_url, timeout=8)
            for raw in re.findall(r'<script\b[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', detail_html, re.S | re.I):
                try:
                    ld = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(ld, dict) and ld.get("@type") == "JobPosting" and ld.get("description"):
                    body = posting_html_to_text(ld["description"])
                    break
        except (OSError, ValueError):
            pass
        if not body and job.get("Description"):
            body = posting_html_to_text(job["Description"])
        if body:
            yield title, loc, detail_url, body


def fetch_added_board(source: str, prefix: str, board: str, company: str, now: dt.datetime):
    reader = {
        "workday": fetch_workday_records,
        "bamboohr": fetch_bamboohr_records,
        "paylocity": fetch_paylocity_records,
        "express": fetch_express_records,
    }[source]
    records = []
    error = None
    try:
        records.extend(reader(board, now))
    except Exception as exc:
        error = f"HTTP {exc.code}" if isinstance(exc, urllib.error.HTTPError) else type(exc).__name__
    return source, prefix, company, records, error


def fetch_online_jobs(now_dt: dt.datetime, source_stats: dict | None = None, extra_boards=None):
    """Fetch active public employer-board listings and East Bay Craigslist posts."""
    found = []
    seen_urls = set()

    def boards(source, defaults):
        return {**(extra_boards or {}).get(source, {}), **dict(defaults)}.items()

    stats = source_stats if source_stats is not None else {}
    for key in ("greenhouse", "lever", "ashby", "craigslist", "workday", "bamboohr", "paylocity", "express"):
        stats[key] = {"ok": 0, "err": 0, "hits": 0}

    def _add(item: dict, src: str):
        u = item.get("url") or ""
        if not u or u in seen_urls:
            return
        seen_urls.add(u)
        found.append(item)
        stats[src]["hits"] += 1

    for slug, company in boards("greenhouse", GREENHOUSE_BOARDS):
        try:
            data = _http_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true")
            for j in data.get("jobs", []):
                title = str(j.get("title") or "").strip()
                loc = str((j.get("location") or {}).get("name") or "").strip()
                url = str(j.get("absolute_url") or "").strip()
                if not recent_posting(j.get("first_published") or j.get("updated_at"), now_dt):
                    continue
                body = posting_html_to_text(j.get("content") or "")
                res = classify_job(title, loc, company, body) if body else None
                if res and url:
                    _add(online_job("greenhouse", "gh-", title, loc, company, url, res), "greenhouse")
        except Exception as exc:
            stats["greenhouse"]["err"] += 1
            detail = f"HTTP {exc.code}" if isinstance(exc, urllib.error.HTTPError) else type(exc).__name__
            print(f"job-scout: Greenhouse board {slug} failed ({detail})", file=sys.stderr)
        else:
            stats["greenhouse"]["ok"] += 1

    for slug, company in boards("lever", LEVER_BOARDS):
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
                if not recent_posting(j.get("createdAt"), now_dt):
                    continue
                sections = [j.get("descriptionPlain") or ""]
                for section in j.get("lists") or []:
                    sections.append(section.get("text") or "")
                    sections.append(posting_html_to_text(section.get("content") or ""))
                sections.append(j.get("additionalPlain") or "")
                body = "\n".join(sections).strip()
                res = classify_job(title, loc, company, body) if body else None
                if res and url:
                    _add(online_job("lever", "lv-", title, loc, company, url, res), "lever")
        except Exception:
            stats["lever"]["err"] += 1
            continue

    for slug, company in boards("ashby", ASHBY_BOARDS):
        try:
            data = _http_json(f"https://api.ashbyhq.com/posting-api/job-board/{urllib.parse.quote(slug, safe='')}")
            stats["ashby"]["ok"] += 1
            for j in data.get("jobs", []):
                title = str(j.get("title") or "").strip()
                loc = str(j.get("location") or "").strip()
                url = str(j.get("jobUrl") or j.get("applyUrl") or "").strip()
                if not recent_posting(j.get("publishedAt"), now_dt):
                    continue
                body = (j.get("descriptionPlain") or "").strip()
                loc = resolve_posting_location(loc, body)
                res = classify_job(title, loc, company, body) if body else None
                if res and url:
                    _add(online_job("ashby", "ab-", title, loc, company, url, res), "ashby")
        except Exception:
            stats["ashby"]["err"] += 1
            continue

    cl_dates = {}

    def _fetch_cl_body(post_url: str) -> str:
        page = _http_text(post_url, timeout=8)
        date = re.search(r'"datePosted"\s*:\s*"([^"]+)"', page)
        if not date:
            date = re.search(r'<time\b[^>]*\bdatetime="([^"]+)"', page)
        if not date or not recent_posting(date[1], now_dt, max_days=STALE_DAYS):
            return ""
        cl_dates[post_url] = dt.datetime.fromisoformat(date[1].replace("Z", "+00:00")).timestamp()
        return extract_craigslist_body(page)

    for board, label in CRAIGSLIST_BOARDS:
        try:
            body = _http_text(f"https://sfbay.craigslist.org/search/{board}")
            stats["craigslist"]["ok"] += 1
            for item in parse_craigslist_html(body, label, fetch_body=_fetch_cl_body):
                item["posted_timestamp"] = cl_dates.get(item["url"])
                _add(item, "craigslist")
        except Exception:
            stats["craigslist"]["err"] += 1
            continue

    added_boards = [
        ("bamboohr", "bh-", board, company, now_dt) for board, company in boards("bamboohr", BAMBOOHR_BOARDS)
    ] + [
        ("paylocity", "pl-", board, company, now_dt) for board, company in boards("paylocity", PAYLOCITY_BOARDS)
    ] + [
        ("express", "ex-", board, company, now_dt) for board, company in EXPRESS_BOARDS
    ]
    with ThreadPoolExecutor(max_workers=4) as pool:
        for source, prefix, company, records, error in pool.map(lambda args: fetch_added_board(*args), added_boards):
            stats[source]["err" if error else "ok"] += 1
            if error:
                print(f"job-scout: {source} board {company} failed ({error})", file=sys.stderr)
            for title, loc, url, body in records:
                fit = classify_job(title, loc, company, body) if url and body else None
                if fit:
                    _add(online_job(source, prefix, title, loc, company, url, fit), source)

    employers = sorted({j["employer"] for j in found if j.get("employer") in EMPLOYER_PAGES})
    with ThreadPoolExecutor(max_workers=4) as pool:
        flags = dict(zip(employers, pool.map(advertises_defense, employers)))
    for job in found:
        job["defense_marketing"] = flags.get(job.get("employer"), False)
    found.sort(key=lambda x: x["score"], reverse=True)
    return found


def _days_since(iso_ts: str | None, now_dt: dt.datetime):
    if not iso_ts:
        return 999
    try:
        ts = dt.datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=dt.timezone.utc)
        now_local = now_dt.astimezone(PT) if now_dt.tzinfo else now_dt.replace(tzinfo=PT)
        return (now_local.date() - ts.astimezone(PT).date()).days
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


def same_cl_post(a, b):
    """Two versions of the same local ad posted within three minutes."""
    if not (a.get("source") == b.get("source") == "craigslist"
            and a.get("posted_timestamp") and b.get("posted_timestamp")
            and abs(a["posted_timestamp"] - b["posted_timestamp"]) <= 180):
        return False
    slug = urllib.parse.urlsplit(a["url"]).path.rsplit("/", 1)[0]
    return "/view/d/" in slug and slug == urllib.parse.urlsplit(b["url"]).path.rsplit("/", 1)[0]


def _item_dedupe_key(item: dict) -> str:
    return item.get("dedupe_key") or item.get("id") or ""


def _item_tier(item: dict) -> str:
    t = item.get("tier")
    if t in ("A", "B", "C"):
        return t
    if item.get("resume") == "Systems":
        return "A"
    return "B" if item.get("resume") == "Machining" else "C"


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
    """Pick up to 7 distinct actionable items within <=60 min.

    - Weekdays: due reminders, warm contacts, openings and invited applications.
    - Weekends: online actions only. Cold outreach stays off until re-enabled.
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
        if not permitted(item, now_dt) or iid in seen_ids or dkey in seen_keys:
            return False
        return len(selected) < MAX_ITEMS and (minutes + int(item.get("est_min", 6))) <= MAX_MINUTES

    def add_item(item):
        nonlocal minutes
        copy_it = dict(item)
        prev = tracked.get(item["id"])
        if prev and prev.get("last_shown_at"):
            copy_it["last_shown_at"] = prev["last_shown_at"]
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
        if weekend and (task.get("weekday_only", False) or task.get("phone")):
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

    # 3. Lead with the strongest learning and schedule fit in the actual postings.
    eligible_online = []
    hidden_ads = [it for it in tracked.values() if it.get("source") == "craigslist" and
                  (it.get("status") in ("done", "skipped") or is_snoozed_and_waiting(it, now_dt))]
    for job in online_jobs:
        if any(same_cl_post(job, other) for other in hidden_ads):
            continue
        rec = tracked.get(job["id"])
        if rec and rec.get("status") in ("done", "skipped"):
            continue
        if is_snoozed_and_waiting(rec, now_dt):
            continue
        if (rec and rec.get("status") == "pending" and rec.get("last_shown_at")
                and _days_since(rec["last_shown_at"], now_dt) < 3):
            continue
        eligible_online.append(job)
    previous = state.get("reserve", {})
    eligible_online.sort(key=lambda job: (
        job["id"] in tracked and tracked[job["id"]].get("status") != "snoozed",
        bool(job.get("invited")),
        job.get("category") == "forklift/tier4-3pl",
        -job.get("score", 0),
        previous.get(job["id"], {}).get("first_seen", now_dt.date().isoformat())))
    featured_employers = set()
    for job in eligible_online:
        if len(selected) >= MAX_ITEMS:
            break
        employer = (job.get("employer") or "").casefold()
        if employer and employer in featured_employers and not is_foundational(job):
            continue
        if can_add(job) and not any(same_cl_post(job, other) for other in selected):
            add_item(job)
            if employer:
                featured_employers.add(employer)

    # 4. Weekdays only: fill remaining slots (up to 7 items / 60 min) with named local metal/shop calls (~60% A / ~40% B)
    if COLD_OUTREACH and not weekend and len(selected) < MAX_ITEMS:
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

    return sorted(selected, key=lambda i: (
        i.get("kind") != "online", i["id"] in tracked if i.get("kind") == "online" else False))


def render_email(items: list[dict], cfg: dict, now_dt: dt.datetime):
    """Render concise HTML + text email: idiot-proof action checklist ONLY (no status/progress report)."""
    if len(items) > MAX_ITEMS or sum(int(i.get("est_min", 6)) for i in items) > MAX_MINUTES:
        raise ValueError("Job Scout digest exceeds seven items or 60 minutes")
    if any(not permitted(item, now_dt) for item in items):
        raise ValueError("Job Scout refused an excluded employer or paused action")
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
        display_title = it["title"]
        if it.get("invited"):
            display_title = "Employer invitation · " + display_title
        elif it.get("kind") == "online" and it.get("last_shown_at"):
            display_title = "Previously sent · " + display_title
        title_e = html.escape(display_title)
        comp_e = html.escape(it["company"])
        act_e = html.escape(it["action"])
        res_e = html.escape(it.get("resume", "Manufacturing"))
        est = int(it.get("est_min", 6))
        url = email_link(cfg, it.get("url") or "")
        phone = it.get("phone") or ""
        call_win = it.get("call_window") or ""
        script = it.get("script") or ""
        notes = (it.get("notes") or "").strip()
        duties = "; ".join(it.get("duties", []))
        schedule = it.get("schedule") or ""
        notes_u = notes_url(cfg, it["id"]) if it.get("notes_form") else ""

        link_html = (
            f'<a href="{html.escape(url)}" style="font-weight:600;text-decoration:underline;">{title_e}</a>'
            if url
            else f"<strong>{title_e}</strong>"
        )
        phone_html = ""
        if phone:
            tel = _tel_digits(phone)
            win_txt = f" · {html.escape(call_win)}" if call_win else ""
            phone_html = (
                f'<div style="font-size:14px;margin:4px 0;">'
                f'Call: <a href="tel:{html.escape(tel)}" style="font-weight:600;">{html.escape(phone)}</a>'
                f'<span>{win_txt}</span></div>'
            )
        script_html = ""
        if script:
            script_html = (
                f'<div style="font-size:14px;border-left:3px solid #1a73e8;'
                f'padding:6px 10px;margin:6px 0 8px 0;">'
                f'<strong>Say:</strong> &ldquo;{html.escape(script)}&rdquo;</div>'
            )
        notes_html = ""
        if notes:
            notes_html = (
                f'<div style="font-size:14px;border-left:3px solid #f6c343;'
                f'padding:6px 10px;margin:6px 0 8px 0;">'
                f'<strong>Saved notes:</strong> {html.escape(notes)}</div>'
            )
        notes_btn_html = (
            f'<a href="{html.escape(notes_u)}" style="display:inline-block;padding:5px 12px;'
            f'text-decoration:underline;border:1px solid;border-radius:4px;font-size:14px;margin-right:8px;">Log answers</a>'
            if notes_u
            else ""
        )

        text_lines.append(f"{idx}. [ ] {display_title} — {it['company']} (~{est}m, Resume: {it.get('resume', 'Manufacturing')})")
        if phone:
            text_lines.append(f"   Phone: {phone}" + (f" ({call_win})" if call_win else ""))
        text_lines.append(f"   {it['action']}")
        if duties:
            text_lines.append(f"   Duties listed: {duties}")
        if schedule:
            text_lines.append(f"   Shift: {schedule}")
        if script:
            text_lines.append(f'   Say: "{script}"')
        if notes:
            text_lines.append(f"   Saved notes: {notes}")
        if url:
            label = "Apply" if it.get("kind") == "online" else "Open"
            text_lines.append(f"   {label}: {url}")
        if notes_u:
            text_lines.append(f"   Log answers: {notes_u}")
        text_lines.append(f"   Done: {done_u}")
        text_lines.append(f"   Snooze: {snooze_u}")
        text_lines.append(f"   Skip: {skip_u}")
        text_lines.append("")

        html_rows.append(
            f"""<li style="margin-bottom:16px;padding-bottom:14px;border-bottom:1px solid #eee;">
  <div>{link_html} <span>— {comp_e}</span></div>
  {phone_html}
  <div style="font-size:14px;margin:4px 0 6px 0;">{act_e} <em>(~{est}m · Resume: {res_e})</em></div>
  {f'<div style="font-size:14px;margin-bottom:4px;"><strong>Duties listed:</strong> {html.escape(duties)}</div>' if duties else ''}
  {f'<div style="font-size:14px;margin-bottom:4px;"><strong>Shift:</strong> {html.escape(schedule)}</div>' if schedule else ''}
  {script_html}
  {notes_html}
  <div>
    {notes_btn_html}
    <a href="{html.escape(done_u)}" style="display:inline-block;padding:5px 12px;text-decoration:underline;border:1px solid;border-radius:4px;font-size:14px;margin-right:8px;">Done</a>
    <a href="{html.escape(snooze_u)}" style="display:inline-block;padding:5px 12px;text-decoration:underline;border:1px solid;border-radius:4px;font-size:14px;margin-right:8px;">Snooze</a>
    <a href="{html.escape(skip_u)}" style="display:inline-block;padding:5px 12px;text-decoration:underline;border:1px solid;border-radius:4px;font-size:14px;">Skip</a>
  </div>
</li>"""
        )

    text_lines.append(f"Checklist page: {chk_url}")
    # Inherit the mail client’s foreground and background together, including inside Gmail.
    html_body = f"""<!doctype html>
<html><body>
<div style="max-width:640px;margin:0 auto;padding:16px;line-height:1.45;">
  <h3 style="margin:0 0 12px 0;">Today's job actions ({len(items)} items, ~{total_min}m)</h3>
  <ol style="padding-left:20px;margin:0;">
    {''.join(html_rows)}
  </ol>
  <p style="margin-top:16px;font-size:14px;"><a href="{html.escape(chk_url)}">Open clickable checklist</a></p>
</div></body></html>"""
    return subject, html_body, "\n".join(text_lines) + "\n"


def record_run_metrics(now_dt: dt.datetime, items: list[dict], source_stats: dict, sent: bool, new_online: int = 0):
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
        "new_online": new_online if sent else 0,
        "reserve": len(load_state().get("reserve", {})),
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


def send_resend_email(subject: str, html_body: str, text_body: str, delivery_key: str | None = None):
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
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": "astra-job-scout/2.0",
    }
    if delivery_key:
        headers["Idempotency-Key"] = delivery_key
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=payload,
        headers=headers,
        method="POST",
    )
    attempts = 3 if delivery_key else 1
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=20) as response:
                return response.status in (200, 201)
        except urllib.error.HTTPError as exc:
            if exc.code not in (429, 500, 502, 503, 504) or attempt == attempts - 1:
                print(f"job-scout: email rejected (HTTP {exc.code})", file=sys.stderr)
                return False
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt == attempts - 1:
                print(f"job-scout: email failed ({type(exc).__name__})", file=sys.stderr)
                return False
        time.sleep(2 ** (attempt + 1))
    return False


def candidate_pool(now_dt, source_stats, persist):
    """Use official links, refreshing directory leads and existing source boards together."""
    previous = load_state().get("reserve", {})
    try:
        catalog = json.loads((STATE_DIR / "employers.json").read_text())
        linked = discovery.linked_boards(catalog["employers"])
    except (OSError, KeyError, ValueError):
        linked = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        extra = pool.submit(discovery.discover, sys.modules[__name__], now_dt, source_stats,
                            len(previous) < RESERVE_TARGET, persist)
        jobs = fetch_online_jobs(now_dt, source_stats=source_stats, extra_boards=linked)
        try:
            jobs.extend(extra.result())
        except Exception as exc:
            print(f"Job Scout directory unavailable ({type(exc).__name__})", file=sys.stderr)
            source_stats["directory"] = {"ok":0, "err":1, "hits":0}
    # Unavailable/expired vacancies never get replayed simply because they were saved.
    live = {}
    canonical = set()
    for job in jobs:
        parts = urllib.parse.urlsplit(job.get("url", ""))
        query = [(k,v) for k,v in urllib.parse.parse_qsl(parts.query) if not k.startswith("utm_")]
        address = (parts.netloc, parts.path.rstrip("/"), tuple(sorted(query)))
        if address in canonical:
            continue
        if permitted(job, now_dt):
            live.setdefault(job["id"], job)
            canonical.add(address)
    return list(live.values())


def reserve_for(jobs, state, now_dt):
    """Keep only unseen, revalidated positions. Preserve discovery dates across refreshes."""
    previous = state.get("reserve", {})
    result = {}
    tracked = state["items"]
    for job in sorted(jobs, key=lambda j: -j.get("score", 0)):
        iid = job["id"]
        if iid in tracked or job.get("invited") or not permitted(job, now_dt):
            continue
        if any(same_cl_post(job, other) for other in [*tracked.values(), *result.values()]):
            continue
        result[iid] = {**job, "first_seen": previous.get(iid, {}).get("first_seen", now_dt.date().isoformat())}
    return result


def render_empty_or_error_email(now_dt: dt.datetime, source_stats: dict, error_msg: str | None = None):
    date_label = now_dt.strftime("%a %b %-d")
    errored = [
        f"{name} ({st.get('err', 0)} err, {st.get('ok', 0)} ok)"
        for name, st in source_stats.items()
        if isinstance(st, dict) and st.get("err")
    ]
    if error_msg:
        subject = f"Job Scout — {date_label} (error)"
        text_body = f"Job Scout hit an error on {date_label}:\n\n{error_msg}\n"
        html_body = (
            f"<p><strong>Job Scout hit an error on {html.escape(date_label)}:</strong></p>"
            f"<pre>{html.escape(error_msg)}</pre>"
        )
        return subject, html_body, text_body
    if errored:
        subject = f"Job Scout — {date_label} (0 items; source errors)"
        err_lines = "\n".join(f"- {e}" for e in errored)
        err_items = "".join(f"<li>{html.escape(e)}</li>" for e in errored)
        text_body = (
            "No eligible job actions came up in this scan.\n\n"
            f"Sources with errors:\n{err_lines}\n"
        )
        html_body = (
            "<p>No eligible job actions came up in this scan.</p>"
            f"<p><strong>Sources with errors:</strong></p><ul>{err_items}</ul>"
        )
        return subject, html_body, text_body
    subject = f"Job Scout — {date_label} (0 new items)"
    text_body = "No eligible job actions came up in this scan.\n"
    html_body = "<p>No eligible job actions came up in this scan.</p>"
    return subject, html_body, text_body


def run_daily(
    dry_run: bool = False,
    override_date: str | None = None,
    *,
    send_at: dt.datetime | None = None,
    delivery_key: str | None = None,
    send_empty: bool = True,
):
    now_dt = send_at or now_pt(override_date)
    cfg = load_or_init_config()
    source_stats: dict = {}
    try:
        online_jobs = candidate_pool(now_dt, source_stats, not dry_run)
    except Exception as exc:
        err_detail = f"{type(exc).__name__}: {exc}"
        print(f"job-scout: fatal error ({err_detail})", file=sys.stderr)
        if not dry_run:
            subject, html_body, text_body = render_empty_or_error_email(now_dt, source_stats, error_msg=err_detail)
            send_resend_email(subject, html_body, text_body, delivery_key=delivery_key)
        return 1

    if send_at and not dry_run:
        while (remaining := send_at.timestamp() - time.time()) > 0:
            time.sleep(min(remaining, 60))
    with state_lock():
        state = load_state()
        if delivery_key and delivery_key in state.get("deliveries", {}):
            print("job-scout: scheduled email was already sent")
            return 0
        items = select_daily_items(online_jobs, state, now_dt, cfg=cfg)
        state["reserve"] = reserve_for(online_jobs, state, now_dt)
        if not dry_run:
            save_state(state)
        if not items and not send_empty:
            if not dry_run:
                record_run_metrics(now_dt, [], source_stats, sent=False)
            print(f"job-scout: 0 eligible items on {now_dt.date().isoformat()}; skipping email.")
            return 0
        if items:
            subject, html_body, text_body = render_email(items, cfg, now_dt)
        else:
            subject, html_body, text_body = render_empty_or_error_email(now_dt, source_stats)
        if dry_run:
            print(f"SUBJECT: {subject}\n")
            print(f"SOURCE STATS: {json.dumps(source_stats)}\n")
            print(text_body)
            return 0
        measured_at = now_dt if override_date else now_pt()
        new_online = sum(it["kind"] == "online" and it["id"] not in state["items"] for it in items)
        ok = send_resend_email(subject, html_body, text_body, delivery_key=delivery_key)
        if ok:
            ts = measured_at.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            for it in items:
                state["reserve"].pop(it["id"], None)
                prev = state["items"].get(it["id"], {})
                state["items"][it["id"]] = {
                    **it,
                    "status": "pending",
                    "first_shown_at": prev.get("first_shown_at") or ts,
                    "last_shown_at": ts,
                    "acted_at": prev.get("acted_at"),
                    "notes": prev.get("notes") or it.get("notes"),
                }
            if items:
                state["last_sent_ids"] = [it["id"] for it in items]
                state["last_sent_date"] = now_dt.date().isoformat()
            if delivery_key:
                state.setdefault("deliveries", {})[delivery_key] = {"sent_at": ts, "count": len(items)}
            save_state(state)
            print(f"job-scout: sent {len(items)} items for {now_dt.date().isoformat()}")
        try:
            record_run_metrics(measured_at, items, source_stats, sent=ok, new_online=new_online)
        except OSError as exc:
            print(f"job-scout: could not record run metrics ({type(exc).__name__})", file=sys.stderr)
        return 0 if ok else 1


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
