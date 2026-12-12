"""Record GitHub submission, merge, and Left to Solve credit outcomes."""

import concurrent.futures
import datetime as dt
import json
import re
import statistics
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

from submission_checks import PROOF, UPSTREAM

PACIFIC = ZoneInfo("America/Los_Angeles")
GITHUB = "https://api.github.com"
SITE = "https://lefttosolve.com"
HANDLE = "zazesty"
BATCH = re.compile(r"^\[batch\] (\d+) files?:", re.I)
LOST_RACE = re.compile(r"already on main|already proved|superseded", re.I)


def read_json(url):
    request = urllib.request.Request(url, headers={"User-Agent": "astra-oma-outcomes"})
    with urllib.request.urlopen(request, timeout=12) as response:
        return json.load(response)


def as_datetime(value):
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def pacific_date(value):
    return as_datetime(value).astimezone(PACIFIC).date().isoformat()


def pull_files(number):
    paths = []
    for page in range(1, 5):
        data = read_json(f"{GITHUB}/repos/{UPSTREAM}/pulls/{number}/files?per_page=100&page={page}")
        paths.extend(row["filename"] for row in data if PROOF.fullmatch(row["filename"]))
        if len(data) < 100:
            return paths
    raise ValueError(f"PR #{number} exceeded file pagination")


def pull_requests(since):
    local = dt.datetime.combine(since, dt.time.min, PACIFIC).astimezone(dt.timezone.utc)
    query = urllib.parse.urlencode({
        "q": f"repo:{UPSTREAM} is:pr author:{HANDLE} created:>={local.isoformat()}",
        "per_page": 100, "sort": "created", "order": "asc",
    })
    pulls = {}
    for page in range(1, 11):
        data = read_json(f"{GITHUB}/search/issues?{query}&page={page}")
        if data.get("incomplete_results") or data["total_count"] > 1000:
            raise ValueError("incomplete GitHub submission search")
        pulls.update((pr["number"], pr) for pr in data["items"])
        if len(data["items"]) < 100 or page * 100 >= data["total_count"]:
            if len(pulls) != data["total_count"]:
                raise ValueError("GitHub submissions changed during pagination")
            return pulls


def credited_points(number, path):
    pid = PROOF.fullmatch(path)[1]
    problem = read_json(f"{SITE}/api/problems/{urllib.parse.quote(pid)}")
    result = problem.get("solution") or {}
    credited_pr = re.search(r"/pull/(\d+)(?:[/?#]|$)", result.get("pr_url") or "")
    if credited_pr and int(credited_pr[1]) == number and result.get("handle", "").lower() == HANDLE:
        return result.get("points")
    return None


def collect(date, rank, previous=None):
    """Keep the last two weeks of cohorts visible as their PRs settle."""
    cutoff = dt.date.fromisoformat(date) - dt.timedelta(days=13)
    snapshot = {"at": dt.datetime.now(dt.timezone.utc).isoformat(), "report_date": date, "cohorts": {}}
    errors = snapshot["errors"] = []
    match = re.search(r", (\d+) pts", rank)
    snapshot["leaderboard_points"] = int(match[1]) if match else None
    last_points = (previous or {}).get("leaderboard_points")
    snapshot["leaderboard_delta"] = (
        snapshot["leaderboard_points"] - last_points
        if snapshot["leaderboard_points"] is not None and last_points is not None else None
    )

    rejections = {}
    try:
        data = read_json(f"{SITE}/api/pending?handle={HANDLE}&view=open-rejections")
        rejections = {(row.get("pr"), row.get("id")): row.get("reason") or "" for row in data["submissions"]}
        snapshot["rejections_as_of"] = data.get("asOf")
        snapshot["open_rejections"] = data.get("total")
        snapshot["open_rejections_listed"] = len(rejections)
        snapshot["superseded_rejections_listed"] = sum(bool(LOST_RACE.search(reason)) for reason in rejections.values())
        if data.get("next"):
            errors.append("Left to Solve rejection list has another page")
    except (OSError, ValueError, KeyError) as error:
        errors.append(f"Left to Solve rejections: {error}")

    try:
        pulls = pull_requests(cutoff)
    except (OSError, ValueError, KeyError) as error:
        errors.append(f"GitHub submissions: {error}")
        return snapshot

    previous_files = (previous or {}).get("merged_files", {})
    recorded_files = snapshot["merged_files"] = {}
    previous_credits = (previous or {}).get("credited_files", {})
    credits = snapshot["credited_files"] = {}
    delays = {}
    to_credit = {}
    for number, pr in pulls.items():
        submitted = pacific_date(pr["created_at"])
        cohort = snapshot["cohorts"].setdefault(submitted, dict(
            prs=0, submitted_proofs=0, merged_prs=0, merged_proofs=0, open_proofs=0, closed_without_merge=0,
            confirmed_superseded=0, credited_proofs=0, credited_points=0,
        ))
        cohort["prs"] += 1
        batch = BATCH.match(pr["title"])
        count = int(batch[1]) if batch else 1
        cohort["submitted_proofs"] += count
        merged = pr["pull_request"].get("merged_at")
        if not merged:
            key = "open_proofs" if pr["state"] == "open" else "closed_without_merge"
            cohort[key] += count
            continue

        cohort["merged_prs"] += 1
        minutes = (as_datetime(merged) - as_datetime(pr["created_at"])).total_seconds() / 60
        delays.setdefault(submitted, []).append(minutes)
        try:
            if str(number) in previous_files:
                paths = previous_files[str(number)]
            else:
                paths = pull_files(number)
            recorded_files[str(number)] = paths
            cohort["merged_proofs"] += len(paths)
            for path in paths:
                to_credit[(number, path)] = cohort
        except (OSError, ValueError, KeyError) as error:
            errors.append(f"merged files for PR #{number}: {error}")

    prior_losses = (previous or {}).get("superseded_proofs", {})
    losses = snapshot["superseded_proofs"] = {
        key: row for key, row in prior_losses.items() if row["pr"] in pulls
    }
    for (number, pid), reason in rejections.items():
        if number in pulls and LOST_RACE.search(reason):
            losses[f"{number}:{pid}"] = {"pr": number, "id": pid, "reason": reason}
    for row in losses.values():
        submitted = pacific_date(pulls[row["pr"]]["created_at"])
        snapshot["cohorts"][submitted]["confirmed_superseded"] += 1

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        pending = {}
        for (number, path), cohort in to_credit.items():
            key = f"{number}:{path}"
            if key in previous_credits:
                credits[key] = previous_credits[key]
                cohort["credited_proofs"] += 1
                cohort["credited_points"] += credits[key]
            else:
                pending[executor.submit(credited_points, number, path)] = (key, cohort)
        for future in concurrent.futures.as_completed(pending):
            key, cohort = pending[future]
            try:
                points = future.result()
                if points is not None:
                    credits[key] = points
                    cohort["credited_proofs"] += 1
                    cohort["credited_points"] += points
            except (OSError, ValueError, KeyError) as error:
                errors.append(f"credit for {key}: {error}")

    for date, cohort in snapshot["cohorts"].items():
        cohort["merged_without_confirmed_credit"] = cohort["merged_proofs"] - cohort["credited_proofs"]
        cohort["median_merge_minutes"] = round(statistics.median(delays[date]), 1) if date in delays else None
    return snapshot


def log_outcomes(path, date, rank, dry_run=False):
    previous = None
    if path.is_file():
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    previous = json.loads(line)
                except ValueError:
                    continue
    snapshot = collect(date, rank, previous)
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(snapshot, sort_keys=True) + "\n")
    return snapshot
