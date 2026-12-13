"""Read-only, per-proof checks shared by direct and queued OMA submissions."""

import json
import re
import urllib.error
import urllib.parse
import urllib.request

UPSTREAM = "lefttosolve2/open-math-agents"
PROOF = re.compile(r"proofs/([A-Za-z0-9_.-]+)\.lean")
TOKENS = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*")
CLAIM_QUERY_LIMIT = 235


class LookupFailed(RuntimeError):
    def __init__(self, message, status=0):
        super().__init__(message)
        self.status = status


def github(method, path, token, payload=None, *, timeout=20):
    data = json.dumps(payload).encode() if payload is not None else None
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
            return error.code, json.loads(error.read() or b"{}")
        except (ValueError, OSError):
            return error.code, {}
    except (ValueError, OSError):
        return 0, {}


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


def screen(files, read, base="main"):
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
    ids = list(by_id)
    for start in range(0, len(ids), 6):
        for pid, number in search_claims(ids[start:start + 6], read).items():
            blocked[by_id[pid]] = {"reason": "competing_pr", "pr": number}
    return blocked
