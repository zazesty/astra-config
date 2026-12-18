"""Public employer directory and careers-page discovery for the East Bay."""
import datetime as dt
import hashlib
import html
import json
import re
import urllib.parse as url
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
import ipaddress
import socket

import requests

CITIES = ("Fremont", "Hayward", "San Leandro", "Newark", "Union City", "Oakland",
          "Berkeley", "Alameda", "Emeryville", "Richmond", "San Lorenzo", "Castro Valley")
TRADE = re.compile(r"machin|metal|steel|alumin|ironworks|tool[ &]|fabricat|precision|sheet.?metal|mfg|manufactur|"
                   r"laser|plastics?|mold|packaging|extrus|castings?|stamping|automation|robotics?|systems|"
                   r"bio(?:tech|science)|medical|surgical|devices|ceramic|industrial|optics|semiconductor|"
                   r"glass|instrument|electronics|assembly|engineer|components?|industries|equipment|"
                   r"technolog|pharma|laboratories|polymers|processing|foods?|printing|cable|circuits?", re.I)

# Curated East Bay metal service centers & raw-stock distributors kept in the directory pool.
METAL_SERVICE_CENTERS = [
    {"name": "Alco Iron & Metal", "city": "San Leandro", "site": "https://alcometals.com", "directory": "curated:metal-service"},
    {"name": "Naylor Steel", "city": "Hayward", "site": "https://naylorsteel.com", "directory": "curated:metal-service"},
    {"name": "Coast Aluminum", "city": "Hayward", "site": "https://coastaluminum.com", "directory": "curated:metal-service"},
    {"name": "Industrial Metal Service", "city": "Hayward", "site": "https://industrialmetalservice.com", "directory": "curated:metal-service"},
    {"name": "TCI Aluminum", "city": "Hayward", "site": "https://tcialuminum.com", "directory": "curated:metal-service"},
    {"name": "EMJ Metals", "city": "Hayward", "site": "https://emjmetals.com", "directory": "curated:metal-service"},
    {"name": "McNichols", "city": "Hayward", "site": "https://mcnichols.com", "directory": "curated:metal-service"},
    {"name": "PDM Steel Service Centers", "city": "Hayward", "site": "https://pdmsteel.com", "directory": "curated:metal-service"},
]
SKIP = re.compile(r"scrap|recycl|auto body|dent(al|ist)|liquor|jewelry|jeweler|roofing|windows & doors|"
                  r"plumbing|disposal|flooring|pawn|cabinet|restaurant|landscap|\brental|kitchen|dental|"
                  r"A (?:and|&) D Precision|aerospace|electrician|welding service|repair|HVAC|upholstery",re.I)


def directory_page(page, city, source):
    for article in re.findall(r'<article class="biz".*?</article>', page, re.S):
        name = re.search(r"<h3>([^<]+)</h3>", article)
        link = re.search(r'href="(https?://[^"]+)"[^>]*>Website</a>', article)
        if not name or not link or f", {city}, CA " not in article:
            continue
        name = html.unescape(name[1]).strip()
        host = url.urlsplit(link[1]).hostname or ""
        if not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", host) or SKIP.search(name):
            continue
        if re.search(r"(?:facebook|google|linkedin|instagram|yelp|mapquest|yellowpages)\.com$", host):
            continue
        yield {"name": name, "city": city, "site": "https://" + host, "directory": source}


def directory(fetch):
    entries = {}
    for center in METAL_SERVICE_CENTERS:
        entries.setdefault(center["site"].replace("://www.", "://"), dict(center))
    for city in CITIES:
        root = "https://usabusinesssearch.com/california/" + city.lower().replace(" ", "-") + "/manufacturing/"
        for n in range(1, 7):
            page_url = root if n == 1 else f"{root}page/{n}/"
            try:
                page = fetch(page_url, timeout=7)
            except (OSError, ValueError):
                break
            for rec in directory_page(page, city, page_url):
                entries.setdefault(rec["site"].replace("://www.","://"), rec)
            if f"/page/{n+1}/" not in page:
                break
    return sorted(entries.values(), key=lambda r: (not TRADE.search(r["name"]), r["name"]))



def public_page(address, timeout=6):
    """Read only public web pages, with bounded redirects, time and response size."""
    for _ in range(4):
        parts = url.urlsplit(address)
        if (parts.scheme not in ("http", "https") or not parts.hostname
                or parts.username or parts.port not in (None, 80, 443)):
            raise ValueError("invalid employer URL")
        if any(not ipaddress.ip_address(a[4][0]).is_global
               for a in socket.getaddrinfo(parts.hostname, parts.port or 443)):
            raise ValueError("nonpublic employer URL")
        with requests.get(address, stream=True, timeout=timeout, allow_redirects=False,
                          headers={"User-Agent": "JobScout/1.0 (public career listings)"}) as response:
            if response.is_redirect:
                address = url.urljoin(address, response.headers["Location"])
                continue
            response.raise_for_status()
            if "html" not in response.headers.get("Content-Type", ""):
                raise ValueError("expected HTML")
            buf = bytearray()
            for chunk in response.iter_content(65536):
                buf.extend(chunk)
                if len(buf) > 3500000:
                    raise ValueError("page too large")
            return address, buf.decode("utf-8", "replace")
    raise ValueError("too many redirects")


class Links(HTMLParser):
    def __init__(self, base, markup):
        super().__init__()
        self.links = {}
        self.base = base
        self.active = None
        self.feed(markup)

    def handle_starttag(self, tag, attrs):
        if tag not in ("a", "iframe", "script"):
            return
        attrs = dict(attrs)
        dest = attrs.get("href" if tag == "a" else "src")
        if not dest:
            return
        absolute = url.urljoin(self.base, dest).split("#")[0]
        if absolute.startswith("https://"):
            self.links.setdefault(absolute, "")
            if tag == "a":
                self.active = absolute

    def handle_data(self, data):
        if self.active:
            self.links[self.active] += data.strip() + " "

    def handle_endtag(self, tag):
        if tag == "a":
            self.active = None


CAREER = re.compile(r"\b(?:careers?|jobs?|employment|opportunities|open positions|join (?:our team|us)|work (?:with|for) us|hiring|apply now)\b", re.I)
ATS = re.compile(r"^https://(?:(?:job-)?boards\.greenhouse\.io|jobs\.lever\.co|jobs\.ashbyhq\.com|[\w-]+\.bamboohr\.com|recruiting\.paylocity\.com/recruiting/jobs/All)/", re.I)
HR_MAILTO = re.compile(r"mailto:((?:hr|jobs|careers?|employment|recruiting|apply|talent)@[a-z0-9.-]+\.[a-z]{2,})", re.I)
HIRING_TEXT = re.compile(r"\b(?:resume|résumé|apply|openings?|positions?|hiring|opportunities)\b", re.I)
FORM_LOGIN_RE = re.compile(
    r"\b(?:sign\s*in|log\s*in|create\s+(?:an?\s+)?account|register\s+account|forgot\s+password|member\s+login)\b",
    re.I,
)
FORM_APPLY_RE = re.compile(
    r"\b(?:resume|résumé|cv|apply|application|position|job\s*title|cover\s*letter|work\s*experience|employment|desired\s*role)\b",
    re.I,
)


def careers(home, markup):
    links = Links(home, markup).links
    for link, label in links.items():
        if ATS.match(link):
            return link
        if CAREER.search(label + " " + url.urlsplit(link).path) and len(label) < 100:
            return link
    return ""

MIZUHO = "https://careers.mizuhosi.com/go/Operations-Careers/8951500/"
MOSS = "https://mossprecision.com/careers"
QUARTZ = "https://www.haywardquartz.com/company/employment.php"
EFCO = "https://www.equipmentfabricating.com/job-openings"


def visible(scout, markup):
    return scout.posting_html_to_text(re.sub(r"<(script|style)\b.*?</\1>", "", markup, flags=re.I | re.S))


def intake(scout, page, markup, now):
    # Explicit employer invitations only, never a generic contact or an inferred opening.
    text = " ".join(visible(scout, markup).split())
    if scout.DEFENSE_MARKETING.search(text):
        return
    if page == EFCO and all(s in text for s in ("will train", "metal fabrication", "fill out", "Oakland, CA")):
        name, city, title = "Equipment Fabricating Corp.", "Oakland", "Metal fabrication training interest form"
        action = ("The shop invites beginners to use its careers form. Describe your Laney machining work "
                  "and interest in first-shift fabrication or materials support. No specific vacancy advertised.")
    elif page == QUARTZ and all(s in text for s in ("CNC Saw Operator", "Fremont, CA", "hr@haywardquartz.com", "currently looking")):
        name, city, title = "Hayward Quartz Technology", "Fremont", "CNC Saw Operator"
        action = ("The employer lists CNC saw setup and cutting to work instructions. Use its posted résumé "
                  "and cover letter instructions. The listing is undated. Confirm first shift and current availability.")
    elif page == MOSS and ("Applications will be accepted" in text or
                           ("<app-root" in markup and "MOSS" in markup.upper()
                            and dt.date(2026, 12, 12) <= now.date() <= dt.date(2026, 12, 19))):
        # Rendered form checked 2026-12-12. Do not trust an empty JS shell indefinitely.
        name, city, title = "Moss Precision", "Hayward", "Machine shop operator application"
        action = ("The shop accepts applications for operators and deburring. Use its online form for first shift. "
                  "No dated vacancy advertised. The form asks for a résumé link.")
    else:
        return
    yield {"kind": "online", "source": "intake", "invited": True,
           "id": "intake-" + hashlib.sha1(page.encode()).hexdigest()[:12], "title": title,
           "location": city + ", CA", "company": f"{name} ({city}, CA)", "employer": name,
           "url": page, "action": action, "est_min": 12, "resume": "Machining",
           "score": 35 if page == QUARTZ else 30}


def structured(markup):
    for raw in re.findall(r'<script\b[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', markup, re.S | re.I):
        try:
            value = json.loads(raw)
        except ValueError:
            continue
        pending = value if isinstance(value, list) else [value]
        for item in pending:
            if isinstance(item, dict):
                if isinstance(item.get("@graph"), list):
                    pending.extend(item["@graph"])
                if item.get("@type") == "JobPosting":
                    yield item


def microdata(markup):
    def meta(prop):
        m = re.search(r'itemprop="' + prop + r'" content="([^"]+)"', markup)
        return m[1] if m else ""
    def date(prop):
        return dt.datetime.strptime(meta(prop), "%a %b %d %H:%M:%S UTC %Y").date().isoformat()
    title = re.search(r'itemprop="title"[^>]*>([^<]+)', markup)
    desc = re.search(r'itemprop="description"[^>]*>(.*?)</span>\s*</div>', markup, re.S)
    if title and meta("datePosted") and 'itemprop="description"' in markup:
        body = desc[1] if desc else markup.split('itemprop="description"',1)[-1].split("Apply now")[0]
        yield {"title":title[1], "datePosted": date("datePosted"),
               "validThrough": date("validThrough") if meta("validThrough") else "",
               "description":body, "jobLocation":{"address":{p:meta(p) for p in ("addressLocality","addressRegion")}}}


def postings(scout, name, address, markup, now):
    if scout.LOGIN_WALL_URL_RE.search(address) or scout.LOGIN_WALL_HTML_RE.search(markup):
        return
    for item in list(structured(markup)) or list(microdata(markup)):
        title = item.get("title", "").strip()
        if not scout.potential_role(title) or not scout.recent_posting(item.get("datePosted"), now):
            continue
        expires = item.get("validThrough")
        if expires and str(expires)[:10] < now.date().isoformat():
            continue
        sites = item.get("jobLocation") or []
        for site in sites if isinstance(sites, list) else [sites]:
            addr = site.get("address") or {}
            if not isinstance(addr, dict) or addr.get("addressRegion") not in ("CA", "California"):
                continue
            loc = str(addr.get("addressLocality", "")) + ", CA"
            body = scout.posting_html_to_text(item.get("description") or "")
            if not body or scout.DEFENSE_MARKETING.search(body):
                continue
            fit = scout.classify_job(title, loc, name, body)
            dest = url.urljoin(address, item.get("url") or address)
            if not fit or url.urlsplit(dest).hostname != url.urlsplit(address).hostname:
                continue
            job = scout.online_job("employer", "direct-", title, loc, name, dest, fit)
            if name == "Mizuho OSI" and "Material Handler" in title and "kitting parts" in body.lower():
                job["action"] = ("Kit parts for medical-device assembly and handle incoming materials. "
                                 "Use your manufacturing résumé. Confirm first-shift hours and how much lift work is involved.")
                job["duties"] = [v for v in job["duties"] if "forklift" not in v.lower()]
                if "$22-25" in body:
                    job["action"] = "$22–25/hr. " + job["action"]
            yield job
            break


def key(name):
    return re.sub(r"\b(inc|llc|corp|company|corporation|co|ltd)\b|[^a-z0-9]", "", name.lower())


def aggregator_names(scout, markup):
    # Aggregator leads only reprioritize official sources. Never email a search result.
    for card in re.findall(r"<li\b[^>]*>(.*?)</li>", markup, re.S):
        employer = re.search(r'<h4[^>]*class="base-search-card__subtitle[^"]*"[^>]*>(.*?)</h4>', card, re.S)
        place = re.search(r'class="job-search-card__location[^"]*"[^>]*>(.*?)</span>', card, re.S)
        if employer and place and scout.local_job_location(visible(scout, place[1]).strip()):
            yield key(visible(scout, employer[1]))
    for match in re.findall(r'<(?:span|div)[^>]+data-testid="company-name"[^>]*>([^<]+)', markup):
        yield key(html.unescape(match))
    for data in structured(markup):
        org = data.get("hiringOrganization") or {}
        if isinstance(org, dict) and org.get("name"):
            yield key(org["name"])


def email_intake(scout, name, city, address, markup):
    """Turn a zero-login East Bay shop careers page with an explicit HR email into an invited action."""
    if scout.LOGIN_WALL_URL_RE.search(address) or scout.LOGIN_WALL_HTML_RE.search(markup):
        return []
    text = " ".join(visible(scout, markup).split())
    if scout.DEFENSE_MARKETING.search(text) or not HIRING_TEXT.search(text):
        return []
    m = HR_MAILTO.search(markup)
    if not m:
        return []
    email = m.group(1)
    if not scout.local_job_location(f"{city}, CA"):
        return []
    if address in (MOSS, EFCO, QUARTZ):
        return []
    action = (f"Zero-login direct email ({email}). Send your manufacturing/machining résumé "
              f"and ask about 1st-shift production, material handling, or shop openings.")
    return [{
        "kind": "online", "source": "intake", "invited": True,
        "id": "intake-" + hashlib.sha1(address.encode()).hexdigest()[:12],
        "title": "Direct HR email application",
        "location": f"{city}, CA",
        "company": f"{name} ({city}, CA)",
        "employer": name,
        "url": address,
        "action": action,
        "est_min": 6,
        "resume": "Manufacturing",
        "score": 28,
    }]


def web_form_intake(scout, name, city, address, markup):
    """Turn a zero-login East Bay shop careers page with a simple application form into an invited action."""
    if scout.LOGIN_WALL_URL_RE.search(address) or scout.LOGIN_WALL_HTML_RE.search(markup):
        return []
    text = " ".join(visible(scout, markup).split())
    if scout.DEFENSE_MARKETING.search(text) or not HIRING_TEXT.search(text):
        return []
    if not scout.local_job_location(f"{city}, CA") or address in (MOSS, EFCO, QUARTZ):
        return []
    for form in re.findall(r"<form\b[^>]*>.*?</form>", markup, re.I | re.S):
        if re.search(r"""<input\b[^>]*type=["']?password\b""", form, re.I) or FORM_LOGIN_RE.search(form):
            continue
        fields = re.findall(r"<(?:input|textarea|select)\b[^>]*>", form, re.I)
        visible_fields = []
        has_email = False
        has_file = False
        for f in fields:
            m = re.search(r"""type=["']?([a-z0-9_-]+)""", f, re.I)
            ftype = m.group(1).lower() if m else ("textarea" if f.lower().startswith("<textarea") else "text")
            if ftype in ("hidden", "submit", "button", "reset", "image"):
                continue
            visible_fields.append(ftype)
            if ftype == "email" or re.search(r"\bemail\b", f, re.I):
                has_email = True
            if ftype == "file":
                has_file = True
        if not (2 <= len(visible_fields) <= 25) or not has_email:
            continue
        if not (has_file or FORM_APPLY_RE.search(form)):
            continue
        action = (
            "Zero-login web application form. Submit your manufacturing/machining résumé "
            "and ask about 1st-shift production, material handling, or shop openings."
        )
        return [{
            "kind": "online", "source": "intake", "invited": True,
            "id": "intake-" + hashlib.sha1(address.encode()).hexdigest()[:12],
            "title": "Simple online application form",
            "location": f"{city}, CA",
            "company": f"{name} ({city}, CA)",
            "employer": name,
            "url": address,
            "action": action,
            "est_min": 8,
            "resume": "Manufacturing",
            "score": 26,
        }]
    return []


def employer_scan(scout, record, now, get):
    home, raw = get(record["site"])
    if scout.DEFENSE_MARKETING.search(visible(scout, raw)):
        return {"excluded": True}, []
    home_links = Links(home, raw).links
    link = careers(home, raw)
    if not link or url.urlsplit(link).hostname in ("www.linkedin.com", "www.indeed.com", "archive.org") or scout.LOGIN_WALL_URL_RE.search(link):
        boards = list(dict.fromkeys(k for k in home_links if ATS.match(k)))[:3]
        return ({"boards": boards} if boards else {}), []
    page, markup = get(link)
    if scout.DEFENSE_MARKETING.search(visible(scout, markup)):
        return {"excluded": True}, []
    jobs = list(postings(scout, record["name"], page, markup, now))
    links = Links(page, markup).links
    details = [k for k,v in links.items() if scout.potential_role(v.strip())
               and (url.urlsplit(k).hostname == url.urlsplit(page).hostname or ATS.match(k))
               and k != page]
    for dest in details[:5]:
        try:
            address, detail = get(dest)
            jobs.extend(postings(scout, record["name"], address, detail, now))
        except (OSError, ValueError, AttributeError, TypeError):
            continue
    boards = list(dict.fromkeys(k for k in [page, *links, *home_links] if ATS.match(k)))[:3]
    if not jobs and not boards:
        jobs.extend(
            email_intake(scout, record["name"], record.get("city", ""), page, markup)
            or web_form_intake(scout, record["name"], record.get("city", ""), page, markup)
        )
    return {"careers": page, "boards": boards}, jobs


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    tmp.chmod(0o600)
    tmp.replace(path)


def discover(scout, now, stats, low=True, persist=True, get=public_page):
    path = scout.STATE_DIR / "employers.json"
    db = json.loads(path.read_text()) if path.exists() else {}
    rows = db.get("employers", [])
    today = now.date().isoformat()
    if not rows or (now.date() - dt.date.fromisoformat(db["refreshed"])).days >= 7:
        known = {r["site"]: r for r in rows}
        fresh = directory(scout._http_text)
        for r in fresh:
            if TRADE.search(r["name"]) and not scout.SOUTH_RE.search(r["name"]):
                known.setdefault(r["site"], r)
        if fresh:
            db["refreshed"] = today
        rows = [r for r in known.values() if r.get("failures", 0) < 3 and not r.get("info", {}).get("excluded")]
        rows.sort(key=lambda r: (not r.get("active"), not r.get("info",{}).get("careers"), r.get("checked","")))
        rows = rows[:300]
    names = set()
    terms = ("material handler", "metal service center", "machine shop helper", "manufacturing forklift", "steel distributor", "CNC operator")
    term = terms[now.toordinal() % len(terms)]
    for source, base in [
            ("linkedin","https://www.linkedin.com/jobs/search/?" + url.urlencode({"keywords":term,"location":"Fremont, CA"}))]:
        try:
            _, body = get(base)
            hits = set(aggregator_names(scout, body))
            stats[source] = {"ok":int(bool(hits)), "err":int(not hits), "hits":len(hits)}
            names.update(hits)
        except (OSError, ValueError):
            stats[source] = {"ok":0, "err":1, "hits":0}
    # Reserve half of the daily batch for the least recently reviewed sites.
    focus = sorted(rows, key=lambda r: (r.get("checked",""),))
    limit = 60 if low else 36
    priority = [r for r in focus if key(r["name"]) in names][:limit//2]
    # Rotate employers even when none of the aggregators return data.
    batch = (priority + [r for r in focus if r not in priority])[:limit]
    batch += [r for r in rows if r.get("active") and r not in batch]
    jobs = []
    counts = stats["directory"] = {"ok":0, "err":0, "hits":0, "size":len(rows)}
    def scan(r):
        try:
            return employer_scan(scout, r, now, get)
        except Exception as exc:
            return {"error": type(exc).__name__}, []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for r,(meta,found) in zip(batch,pool.map(scan,batch)):
            counts["err" if "error" in meta else "ok"] += 1
            if "error" in meta:
                r["failures"] = r.get("failures", 0) + 1
                r["checked"] = today
                if r["failures"] >= 3:
                    r.update(active=False, info=meta)
            else:
                r.update(checked=today, active=bool(found), info=meta, failures=0)
            jobs.extend(found)
    counts["hits"] = len(jobs)
    counts["priority_sites"] = len(priority)
    # Break same-day ties in favor of unscanned sites on the next run.
    scanned = {r["site"] for r in batch}
    rows.sort(key=lambda r: r["site"] in scanned)
    if persist and rows:
        db["employers"] = rows
        save(path, db)
    for page in (MOSS, EFCO, QUARTZ):
        counter = stats.setdefault("local_careers", {"ok":0,"err":0,"hits":0})
        try:
            address, markup = get(page)
            if url.urlsplit(address).hostname != url.urlsplit(page).hostname:
                raise ValueError("changed destination")
            for job in intake(scout,page,markup,now):
                jobs.append(job)
                counter["hits"] += 1
            counter["ok"] += 1
        except (OSError, ValueError, AttributeError, TypeError, KeyError):
            counter["err"] += 1
    return jobs


def linked_boards(rows):
    """Take board identifiers only from zero-login employer-linked ATS domains we support."""
    result = {src: {} for src in ("greenhouse","ashby","lever","bamboohr","paylocity")}
    for row in rows:
        for link in row.get("info", {}).get("boards", []):
            parts = url.urlsplit(link)
            host = parts.hostname or ""
            path = parts.path.strip("/").split("/")
            slug = url.unquote(path[0])
            if host in ("job-boards.greenhouse.io","boards.greenhouse.io"):
                if slug == "embed":
                    qs = dict(url.parse_qsl(parts.query))
                    slug = qs.get("for", "")
                if not re.fullmatch(r"[A-Za-z0-9_ .-]{1,80}", slug):
                    continue
                src = "greenhouse"
            elif host == "jobs.ashbyhq.com":
                if not re.fullmatch(r"[A-Za-z0-9_ .-]{1,80}", slug):
                    continue
                src = "ashby"
            elif host == "jobs.lever.co":
                if not re.fullmatch(r"[A-Za-z0-9_ .-]{1,80}", slug):
                    continue
                src = "lever"
            elif re.fullmatch(r"[\w-]+\.bamboohr\.com",host):
                src, slug = "bamboohr", host.split(".")[0]
            elif host == "recruiting.paylocity.com" and parts.path.lower().startswith("/recruiting/jobs/all/"):
                src, slug = "paylocity", f"https://{host}{parts.path}"
            else:
                continue
            result[src].setdefault(slug, row["name"])
    return result
