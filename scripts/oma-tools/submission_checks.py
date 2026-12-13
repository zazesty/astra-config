"""Read-only, per-proof checks shared by direct and queued OMA submissions."""

from datetime import datetime, timezone
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

UPSTREAM = "lefttosolve2/open-math-agents"
SITE = "https://lefttosolve.com"
DEFAULT_OWNER = "zazesty"
PROOF = re.compile(r"proofs/([A-Za-z0-9_.-]+)\.lean")
TOKENS = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*")
CLAIM_QUERY_LIMIT = 235
PENDING_MAX_PATHS = 200
PENDING_URL_LIMIT = 6000
PENDING_MAX_AGE = 1800


class LookupFailed(RuntimeError):
    def __init__(self, message, status=0):
        super().__init__(message)
        self.status = status


def _retry_delay(headers, attempt):
    raw = headers.get("Retry-After") if headers else None
    if raw is not None:
        try:
            return max(0.5, min(5.0, float(raw)))
        except ValueError:
            pass
    return min(5.0, 1.5 * (attempt + 1))


def github(method, path, token, payload=None, *, timeout=20, retries=2, sleep=time.sleep):
    data = json.dumps(payload).encode() if payload is not None else None
    max_attempts = 1 + (retries if method == "GET" else 0)
    last = (0, {})
    for attempt in range(max_attempts):
        req = urllib.request.Request(
            f"https://api.github.com{path}", data=data, method=method,
            headers={
                "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                "User-Agent": "astra-oma-submissions", "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as error:
            try:
                body = json.loads(error.read() or b"{}")
            except (ValueError, OSError):
                body = {}
            last = (error.code, body)
            if method == "GET" and error.code in (429, 500, 502, 503) and attempt + 1 < max_attempts:
                sleep(_retry_delay(error.headers, attempt))
                continue
            return last
        except (ValueError, OSError):
            return 0, {}
    return last


def claim_query(ids):
    terms = " OR ".join(f'"{pid}"' for pid in ids)
    return f"repo:{UPSTREAM} is:pr is:open ({terms}) in:title,body"


def claim_groups(ids):
    """Keep GitHub searches small, including when IDs are long reduction paths."""
    group = []
    for pid in ids:
        if group and (len(group) == 6 or len(claim_query([*group, pid])) > CLAIM_QUERY_LIMIT):
            yield group
            group = []
        group.append(pid)
    if group:
        yield group


def search_claims(ids, read):
    """Find exact title IDs and explicit proof paths in PR descriptions."""
    query = urllib.parse.urlencode({
        "q": claim_query(ids),
        "advanced_search": "true", "per_page": 100,
    })
    status, response = read(f"/search/issues?{query}")
    if status != 200 or not isinstance(response, dict) or not isinstance(response.get("items"), list):
        raise LookupFailed("open PR search unavailable", status)
    claims = {}
    candidates = {pid.lower(): pid for pid in ids}
    for item in response["items"]:
        if item.get("state") != "open":
            continue
        title = TOKENS.findall(item.get("title") or "")
        body = re.findall(r"proofs/([A-Za-z0-9_.-]+)\.lean\b", item.get("body") or "")
        for match in (*title, *body):
            pid = candidates.get(match.lower())
            if pid:
                claims.setdefault(pid, item["number"])
    pending = [pid for pid in ids if pid not in claims]
    total = response.get("total_count")
    if pending and (response.get("incomplete_results") is not False
                    or not isinstance(total, int) or total > len(response["items"])):
        if len(ids) == 1:
            raise LookupFailed(f"incomplete open PR search for {ids[0]}")
        middle = (len(pending) + 1) // 2
        claims.update(search_claims(pending[:middle], read))
        if middle < len(pending):
            claims.update(search_claims(pending[middle:], read))
    return claims


def site_get(path, *, timeout=10):
    req = urllib.request.Request(
        f"{SITE}{path}", method="GET",
        headers={"Accept": "application/json", "User-Agent": "astra-oma-submissions"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read() or b"{}")
        except (ValueError, OSError):
            return error.code, {}
    except (ValueError, OSError):
        return 0, {}


def pending_chunks(paths):
    """Chunk proof paths within Cloudflare's URL length and site's 200-path cap."""
    chunk, size = [], 0
    for path in dict.fromkeys(paths):
        encoded = urllib.parse.quote(path, safe="")
        if chunk and (len(chunk) >= PENDING_MAX_PATHS or size + len(encoded) + 1 > PENDING_URL_LIMIT):
            yield chunk
            chunk, size = [], 0
        chunk.append(path)
        size += len(encoded) + (1 if size else 0)
    if chunk:
        yield chunk


def pending_earliest(ids, read_site=site_get, *, owner=DEFAULT_OWNER, max_age=PENDING_MAX_AGE, now=None):
    """Advisory exact-path open-PR check via lefttosolve.com /api/pending?view=earliest.

    Fails open (returns partial/empty hits) on network errors, bad payloads, or stale asOf.
    """
    by_path = {}
    by_lower = {}
    for pid in dict.fromkeys(ids):
        path = f"proofs/{pid}.lean"
        if PROOF.fullmatch(path):
            by_path[path] = pid
            by_lower[pid.lower()] = pid
    if not by_path:
        return {}
    ts_now = time.time() if now is None else float(now)
    me = (owner or DEFAULT_OWNER).lower()
    hits = {}
    for chunk in pending_chunks(by_path):
        encoded = ",".join(urllib.parse.quote(p, safe="") for p in chunk)
        query = f"/api/pending?view=earliest&paths={encoded}&by={urllib.parse.quote(owner or DEFAULT_OWNER, safe='')}"
        try:
            status, payload = read_site(query)
        except Exception:
            continue
        if status != 200 or not isinstance(payload, dict):
            continue
        as_of_raw = payload.get("asOf")
        if not isinstance(as_of_raw, str):
            continue
        try:
            as_of = datetime.fromisoformat(as_of_raw.replace("Z", "+00:00")).timestamp()
        except ValueError:
            continue
        if max_age is not None and (ts_now - as_of > max_age or as_of - ts_now > 300):
            continue
        earliest = payload.get("earliest")
        if not isinstance(earliest, dict):
            continue
        for key, entry in earliest.items():
            if not isinstance(entry, dict):
                continue
            pr = entry.get("pr")
            author = entry.get("by")
            if not (isinstance(pr, int) and not isinstance(pr, bool) and pr > 0 and isinstance(author, str)):
                continue
            if author.lower() == me:
                continue
            pid = by_path.get(key) or by_lower.get(str(key).lower())
            if pid and pid not in hits:
                hits[pid] = {"pr": pr, "by": author, "since": entry.get("since")}
    return hits


def screen(files, read, base="main", *, check_pending=None):
    """Return blocked paths and reasons after checking the live upstream base."""
    blocked, by_id = {}, {}
    for path in files:
        match = PROOF.fullmatch(path)
        if not match:
            raise LookupFailed(f"invalid proof path: {path}")
        url = f"/repos/{UPSTREAM}/contents/{urllib.parse.quote(path)}"
        status, _ = read(f"{url}?{urllib.parse.urlencode({'ref': base})}")
        if status == 200:
            blocked[path] = {"reason": "already_on_main"}
        elif status == 404:
            by_id[match[1]] = path
        else:
            raise LookupFailed(f"upstream proof lookup failed for {path}", status)
    if check_pending and by_id:
        try:
            site_hits = check_pending(list(by_id)) or {}
        except Exception:
            site_hits = {}
        for pid, info in site_hits.items():
            if pid in by_id and isinstance(info, dict) and isinstance(info.get("pr"), int):
                blocked[by_id.pop(pid)] = {"reason": "competing_pr", "pr": info["pr"], "source": "site_pending"}
    ids = list(by_id)
    for start in range(0, len(ids), 6):
        for pid, number in search_claims(ids[start:start + 6], read).items():
            blocked[by_id[pid]] = {"reason": "competing_pr", "pr": number}
    return blocked
