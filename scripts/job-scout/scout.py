#!/usr/bin/env python3
"""Daily East Bay job scout (30-min / 5-item cap, one-click Done/Skip links).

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
ENV_FILE = Path(os.environ.get("NOTIFY_ENV", "/etc/grok-mcp.env"))

MAX_ITEMS = 5
MIN_ITEMS = 2
MAX_MINUTES = 30
STALE_DAYS = 14
WARM_COOLDOWN_DAYS = 7
FALLBACK_COOLDOWN_DAYS = 3

# Public unauthenticated ATS JSON boards (East Bay medtech, precision mfg, hardware)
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

# Seed warm staffing leads (weekday only, max 1/day, never both same day)
DEFAULT_WARM_LEADS = [
    {
        "id": "warm-aerotek",
        "kind": "warm",
        "title": "Follow up with Aerotek recruiter (1st-shift M-F mfg/machining/forklift)",
        "company": "Aerotek (East Bay)",
        "action": "Call or text your Aerotek contact — already onboarded; ask for 1st-shift M-F CNC helper, tool/die, sheet metal, or mfg forklift roles (reach Laney by 5:30 PM, no defense).",
        "resume": "Manufacturing",
        "est_min": 10,
        "url": "",
    },
    {
        "id": "warm-peopleready",
        "kind": "warm",
        "title": "Follow up with PeopleReady contact (biz card)",
        "company": "PeopleReady (East Bay)",
        "action": "Call/email your PeopleReady contact from the business card — ask for steady 1st-shift M-F manufacturing forklift, material handling, or shop-helper placements (no pure 3PL, no defense).",
        "resume": "Manufacturing",
        "est_min": 10,
        "url": "",
    },
]

# Curated East Bay walk-in / phone-call shop targets (M-F only, no cold email)
DEFAULT_SHOP_TARGETS = [
    {
        "id": "shop-penumbra-alameda",
        "kind": "call",
        "title": "Check Penumbra Alameda manufacturing/material handling openings",
        "company": "Penumbra (Alameda — Medtech)",
        "action": "Check Penumbra careers (Alameda, ISO 13485 medtech) for 1st-shift manufacturing / material handling / machining support roles.",
        "resume": "Manufacturing",
        "est_min": 8,
        "url": "https://www.penumbrainc.com/careers/",
    },
    {
        "id": "shop-abbott-alameda",
        "kind": "call",
        "title": "Check Abbott Alameda medtech manufacturing/material handling",
        "company": "Abbott (Alameda — Medtech)",
        "action": "Check Abbott Alameda careers for 1st-shift production support, material handler, or mold/tool maintenance roles.",
        "resume": "Manufacturing",
        "est_min": 8,
        "url": "https://www.jobs.abbott/us/en/search-results?keywords=Alameda",
    },
    {
        "id": "shop-eastbay-tool-die-call",
        "kind": "call",
        "title": "Call 1 Hayward/San Leandro tool & die or IMM shop for entry setup/helper",
        "company": "East Bay Tool & Die / Injection Molding",
        "action": "Morning call (7:30-10:30 AM) to 1 Hayward/San Leandro mold or tool-and-die shop: Laney Machine Tech student + forklift cert, seeking 1st-shift M-F entry helper/mold setup.",
        "resume": "Machining",
        "est_min": 12,
        "url": "",
    },
    {
        "id": "shop-eastbay-sheetmetal-call",
        "kind": "call",
        "title": "Call 1 Oakland/San Leandro/Hayward sheet metal fab shop (press brake/laser)",
        "company": "East Bay Sheet Metal Fab",
        "action": "Morning call (7:30-10:30 AM) to 1 local sheet metal shop: Laney Machine Tech student + forklift cert, seeking 1st-shift M-F laser/waterjet/press-brake helper or material handler.",
        "resume": "Machining",
        "est_min": 12,
        "url": "",
    },
]

# Honest fallbacks when automated ATS boards have <2 matches (valid any day; no calls/warm leads)
DEFAULT_FALLBACK_ACTIONS = [
    {
        "id": "fallback-penumbra-portal",
        "kind": "fallback",
        "dedupe_key": "penumbra-alameda",
        "title": "No ATS matches today — check Penumbra Alameda careers directly",
        "company": "Penumbra (Alameda — Medtech)",
        "action": "Automated ATS boards had no new East Bay matches. Check Penumbra's direct career portal for 1st-shift manufacturing, material handling, or machining support roles.",
        "resume": "Manufacturing",
        "est_min": 8,
        "url": "https://www.penumbrainc.com/careers/",
    },
    {
        "id": "fallback-abbott-portal",
        "kind": "fallback",
        "dedupe_key": "abbott-alameda",
        "title": "No ATS matches today — check Abbott Alameda careers directly",
        "company": "Abbott (Alameda — Medtech)",
        "action": "Automated ATS boards had no new East Bay matches. Search Abbott Alameda for 1st-shift production support, material handler, or mold/tool maintenance openings.",
        "resume": "Manufacturing",
        "est_min": 8,
        "url": "https://www.jobs.abbott/us/en/search-results?keywords=Alameda",
    },
    {
        "id": "fallback-craigslist-eb",
        "kind": "fallback",
        "dedupe_key": "craigslist-eby",
        "title": "Scan Craigslist East Bay skilled trades / mfg (1st-shift filter)",
        "company": "East Bay Direct Job Shops",
        "action": "Automated ATS boards were quiet. Scan East Bay Craigslist (mfg/trades) for Oakland/San Leandro/Hayward 1st-shift CNC helper, sheet metal, or mfg forklift posts (skip 3PL/defense/2nd shift).",
        "resume": "Machining",
        "est_min": 10,
        "url": "https://sfbay.craigslist.org/search/eby/mnu",
    },
    {
        "id": "fallback-shortlist-prep",
        "kind": "fallback",
        "dedupe_key": "shortlist-prep",
        "title": "Queue 2 East Bay machine/mold shops for next weekday morning call",
        "company": "Hayward / San Leandro / Oakland Shops",
        "action": "Automated ATS boards had no new matches. Pick 2 local tool & die, injection molding, or sheet metal shops (7:30-10:30 AM call targets) and verify their phone/address for your next weekday call block.",
        "resume": "Machining",
        "est_min": 10,
        "url": "",
    },
]

CORE_CITIES_RE = re.compile(
    r"\b(oakland|hayward|emeryville|san leandro|alameda)\b", re.I
)
NEARBY_EB_RE = re.compile(
    r"\b(berkeley|san lorenzo|castro valley|union city|fremont|newark|richmond|albany|el cerrito)\b", re.I
)

# Role inclusion patterns (machining, mfg forklift/material handling, tool & die / IMM, sheet metal)
MACHINING_ROLE_RE = re.compile(
    r"\b("
    r"cnc|machinist|machine\s*shop|shop\s*helper|deburr|saw\s*op|mill\s*op|lathe\s*op|"
    r"tool\s*(?:and|&)\s*die|toolmaker|die\s*maker|mold\s*(?:maker|tech|technician|maintenance|setter|setup)|"
    r"injection\s*mold|imm\s*(?:tech|operator|setup)|"
    r"sheet\s*metal|press\s*brake|laser\s*(?:operator|cutter)|waterjet|water\s*jet|turret\s*punch|metal\s*fab(?:ricat\w*)"
    r")\b",
    re.I,
)
MFG_HANDLING_ROLE_RE = re.compile(
    r"\b("
    r"forklift|material\s*handl\w*|shipping\s*(?:and|&|/)\s*receiving|production\s*support|"
    r"manufacturing\s*(?:associate|operator|technician|tech|support)|warehouse\s*(?:associate|operator)"
    r")\b",
    re.I,
)

# Hard exclusions
DEFENSE_RE = re.compile(
    r"\b("
    r"defense|dod|department\s+of\s+defense|secret\s+clearance|top\s+secret|ts/sci|"
    r"lockheed|northrop|raytheon|rtx|bae\s+systems|anduril|general\s+dynamics|l3harris|"
    r"munitions|missile|weapons\s+system"
    r")\b",
    re.I,
)
EXCLUDED_NICHE_RE = re.compile(
    r"\b("
    r"cmm\b|metrology|quality\s*control|qc\s*inspector|qa\s*inspector|quality\s*assurance|"
    r"electro[\s-]*mechanical|3pl\b|third[\s-]*party\s*logistics|metal\s*service\s*center|"
    r"senior\s*engineer|staff\s*engineer|principal\s*engineer|director|manager|vp\b|"
    r"software\s*engineer|accountant|recruiter|sales\s*rep"
    r")\b",
    re.I,
)
BAD_SHIFT_RE = re.compile(
    r"\b(2nd\s*shift|second\s*shift|3rd\s*shift|third\s*shift|night\s*shift|graveyard|swing\s*shift|weekend\s*shift|part[\s-]*time)\b",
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


def is_wednesday(d_pt):
    return d_pt.weekday() == 2  # 2=Wed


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

    in_core = bool(CORE_CITIES_RE.search(location))
    in_nearby = bool(NEARBY_EB_RE.search(location))
    if not (in_core or in_nearby):
        return None

    is_machining = bool(MACHINING_ROLE_RE.search(title))
    is_mfg_handling = bool(MFG_HANDLING_ROLE_RE.search(title))
    if not (is_machining or is_mfg_handling):
        return None

    score = 0
    if in_core:
        score += 30
    else:
        score += 10
    if MEDTECH_RE.search(blob):
        score += 25
    if is_machining:
        score += 20
        resume = "Machining"
        category = "machining/fab/mold"
    else:
        score += 10
        resume = "Manufacturing"
        category = "mfg-handling"
    return {"score": score, "resume": resume, "category": category}


def _http_json(url: str, timeout: int = 8):
    req = urllib.request.Request(url, headers={"User-Agent": "astra-job-scout/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def fetch_online_jobs(now_dt: dt.datetime):
    """Fetch live postings from Greenhouse, Lever, and Ashby."""
    cutoff = now_dt - dt.timedelta(days=STALE_DAYS)
    found = []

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
                    found.append({
                        "id": jid,
                        "kind": "online",
                        "title": title,
                        "company": f"{company} ({loc})",
                        "action": f"Apply online with {res['resume']} resume (no cover letter).",
                        "resume": res["resume"],
                        "est_min": 5,
                        "url": url,
                        "score": res["score"],
                    })
        except Exception:
            continue

    for slug, company in LEVER_BOARDS:
        try:
            jobs = _http_json(f"https://api.lever.co/v0/postings/{slug}?mode=json")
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
                    found.append({
                        "id": jid,
                        "kind": "online",
                        "title": title,
                        "company": f"{company} ({loc})",
                        "action": f"Apply online with {res['resume']} resume (no cover letter).",
                        "resume": res["resume"],
                        "est_min": 5,
                        "url": url,
                        "score": res["score"],
                    })
        except Exception:
            continue

    for slug, company in ASHBY_BOARDS:
        try:
            data = _http_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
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
                    found.append({
                        "id": jid,
                        "kind": "online",
                        "title": title,
                        "company": f"{company} ({loc})",
                        "action": f"Apply online with {res['resume']} resume (no cover letter).",
                        "resume": res["resume"],
                        "est_min": 5,
                        "url": url,
                        "score": res["score"],
                    })
        except Exception:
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


def _item_dedupe_key(item: dict) -> str:
    if item.get("dedupe_key"):
        return item["dedupe_key"]
    iid = item.get("id") or ""
    if iid == "shop-penumbra-alameda":
        return "penumbra-alameda"
    if iid == "shop-abbott-alameda":
        return "abbott-alameda"
    return iid


def select_daily_items(
    online_jobs: list[dict],
    state: dict,
    now_dt: dt.datetime,
    warm_leads=None,
    shop_targets=None,
    fallback_actions=None,
):
    """Pick 2..5 distinct items within <=30 min. No sends on Wed. No calls/warm leads on Sat/Sun. Never both Aerotek & PeopleReady same day."""
    if is_wednesday(now_dt):
        return []
    warm_leads = DEFAULT_WARM_LEADS if warm_leads is None else warm_leads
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
        return len(selected) < MAX_ITEMS and (minutes + int(item.get("est_min", 5))) <= MAX_MINUTES

    def add_item(item):
        nonlocal minutes
        selected.append(dict(item))
        seen_ids.add(item["id"])
        seen_keys.add(_item_dedupe_key(item))
        minutes += int(item.get("est_min", 5))

    # 1. Weekdays only: pick AT MOST ONE warm lead OR shop call/walk-in (never both Aerotek & PeopleReady same day)
    if not weekend:
        picked_contact = None
        # Check warm leads due (never touched, snooze elapsed, or >= WARM_COOLDOWN_DAYS since done/shown, not skipped)
        warm_candidates = []
        for w in warm_leads:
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
                warm_candidates.append((days, w))
        warm_candidates.sort(key=lambda pair: pair[0], reverse=True)
        if warm_candidates:
            picked_contact = dict(warm_candidates[0][1])

        if picked_contact is None:
            # Otherwise pick at most 1 shop call/check target not done/skipped/snoozed
            for s in shop_targets:
                rec = tracked.get(s["id"])
                if rec and rec.get("status") in ("done", "skipped"):
                    continue
                if is_snoozed_and_waiting(rec, now_dt):
                    continue
                last_shown = (rec or {}).get("last_shown_at")
                if rec and rec.get("status") != "snoozed" and _days_since(last_shown, now_dt) < 3:
                    continue
                picked_contact = dict(s)
                break

        if picked_contact and can_add(picked_contact):
            add_item(picked_contact)

    # 2. Fill remaining slots (up to 5 items / 30 min) with fresh online postings
    for job in online_jobs:
        if len(selected) >= MAX_ITEMS:
            break
        rec = tracked.get(job["id"])
        if rec and rec.get("status") in ("done", "skipped"):
            continue
        if is_snoozed_and_waiting(rec, now_dt):
            continue
        if can_add(job):
            add_item(job)

    # 3. Guarantee at least MIN_ITEMS (2) distinct concrete actions with honest fallbacks when ATS matches are scarce
    if len(selected) < MIN_ITEMS and fallback_actions:
        fb_ranked = []
        for idx, fb in enumerate(fallback_actions):
            rec = tracked.get(fb["id"])
            last_touch = (rec or {}).get("acted_at") or (rec or {}).get("last_shown_at")
            days = _days_since(last_touch, now_dt)
            fb_ranked.append((days, -idx, fb, rec))
        fb_ranked.sort(key=lambda t: (t[0], t[1]), reverse=True)

        # Pass 1: respect skipped, snoozed, and cooldown
        for days, _, fb, rec in fb_ranked:
            if len(selected) >= MIN_ITEMS:
                break
            if rec and rec.get("status") == "skipped":
                continue
            if is_snoozed_and_waiting(rec, now_dt):
                continue
            if rec and rec.get("status") != "snoozed" and days < FALLBACK_COOLDOWN_DAYS:
                continue
            if can_add(fb):
                add_item(fb)

        # Pass 2: if still < MIN_ITEMS, relax cooldown/skipped (still respect snooze_until first)
        if len(selected) < MIN_ITEMS:
            for _, _, fb, rec in fb_ranked:
                if len(selected) >= MIN_ITEMS:
                    break
                if is_snoozed_and_waiting(rec, now_dt):
                    continue
                if can_add(fb):
                    add_item(fb)

        # Pass 3: absolute floor if all fallbacks were snoozed
        if len(selected) < MIN_ITEMS:
            for _, _, fb, _ in fb_ranked:
                if len(selected) >= MIN_ITEMS:
                    break
                if can_add(fb):
                    add_item(fb)

    return selected


def render_email(items: list[dict], cfg: dict, now_dt: dt.datetime):
    """Render concise HTML + text email: action checklist ONLY (no status/progress report)."""
    day_label = now_dt.strftime("%a %b %-d")
    total_min = sum(int(i.get("est_min", 5)) for i in items)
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
        est = int(it.get("est_min", 5))
        url = it.get("url") or ""

        link_html = f'<a href="{html.escape(url)}" style="color:#0b57d0;font-weight:600;text-decoration:none;">{title_e}</a>' if url else f"<strong>{title_e}</strong>"
        text_lines.append(f"{idx}. [ ] {it['title']} — {it['company']} (~{est}m, Resume: {it.get('resume', 'Manufacturing')})")
        text_lines.append(f"   {it['action']}")
        if url:
            text_lines.append(f"   Apply: {url}")
        text_lines.append(f"   Done: {done_u}")
        text_lines.append(f"   Snooze: {snooze_u}")
        text_lines.append(f"   Skip: {skip_u}")
        text_lines.append("")

        html_rows.append(
            f"""<li style="margin-bottom:14px;padding-bottom:12px;border-bottom:1px solid #eee;">
  <div>{link_html} <span style="color:#555;">— {comp_e}</span></div>
  <div style="font-size:13px;color:#333;margin:4px 0 8px 0;">{act_e} <em>(~{est}m · Resume: {res_e})</em></div>
  <div>
    <a href="{html.escape(done_u)}" style="display:inline-block;padding:5px 12px;background:#188038;color:#fff;text-decoration:none;border-radius:4px;font-size:13px;margin-right:8px;">Done</a>
    <a href="{html.escape(snooze_u)}" style="display:inline-block;padding:5px 12px;background:#fef7e0;color:#b06000;border:1px solid #f6c343;text-decoration:none;border-radius:4px;font-size:13px;margin-right:8px;">Snooze</a>
    <a href="{html.escape(skip_u)}" style="display:inline-block;padding:5px 12px;background:#e8eaed;color:#333;text-decoration:none;border-radius:4px;font-size:13px;">Skip</a>
  </div>
</li>"""
        )

    text_lines.append(f"Checklist page: {chk_url}")
    html_body = f"""<!doctype html>
<html><body style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;max-width:600px;margin:0 auto;padding:16px;color:#202124;">
  <h3 style="margin:0 0 12px 0;">Today's job actions ({len(items)} items, ~{total_min}m)</h3>
  <ol style="padding-left:20px;margin:0;">
    {''.join(html_rows)}
  </ol>
  <p style="margin-top:16px;font-size:13px;"><a href="{html.escape(chk_url)}" style="color:#0b57d0;">Open clickable checklist</a></p>
</body></html>"""
    return subject, html_body, "\n".join(text_lines) + "\n"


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
            "User-Agent": "astra-job-scout/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.status in (200, 201)


def run_daily(dry_run: bool = False, override_date: str | None = None):
    now_dt = now_pt(override_date)
    if is_wednesday(now_dt):
        print(f"job-scout: Wednesday no-send day ({now_dt.date().isoformat()}); skipping.")
        return 0
    cfg = load_or_init_config()
    online_jobs = fetch_online_jobs(now_dt)

    with state_lock():
        state = load_state()
        items = select_daily_items(online_jobs, state, now_dt)
        if not items:
            print(f"job-scout: 0 eligible items on {now_dt.date().isoformat()}; skipping email.")
            return 0
        subject, html_body, text_body = render_email(items, cfg, now_dt)
        if dry_run:
            print(f"SUBJECT: {subject}\n")
            print(text_body)
            return 0
        ok = send_resend_email(subject, html_body, text_body)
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
