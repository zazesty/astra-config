"""Compute advisory Left to Solve review readiness from upstream records."""

import datetime as dt
from functools import cache
import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

ACCOUNT_DAYS = 60
MERGE_DAYS = 2
FIRST_MERGE_DAYS = 3
MIN_OPEN_HOURS = 24
CONFIRMATIONS = 2
LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")


def issue_finding(body):
    match = re.search(r"(?im)^### Finding\s*\n(?:\s*\n)*([^\n]+)", body)
    finding = match[1].lower() if match else ""
    if "reduction step" in finding:
        return "false_step"
    if "genuinely new" in finding:
        return "novelty"
    if any(text in finding for text in ("does not say what the problem says", "only exploits a loophole",
                                        "already settled elsewhere")):
        return "community"
    return "unknown"


class ReviewReadiness:
    def __init__(self, repo, reviewer, read_json, read_repo_file, reviewer_evidence, now=None):
        self.repo = repo
        self.reviewer = reviewer.lower()
        self.read_json = read_json
        self.read_repo_file = read_repo_file
        self.reviewer_evidence = reviewer_evidence
        self.now = now or dt.datetime.now(dt.timezone.utc)

    @cache
    def trusted_reviewers(self):
        content = self.read_repo_file(".github/trusted-reviewers")
        if content is None:
            return None
        return {line.split("#", 1)[0].strip().lstrip("@").lower() for line in content.splitlines()}

    @cache
    def maintainer_findings(self):
        content = self.read_repo_file("content/open_review.json")
        if content is None:
            return None
        try:
            payload = json.loads(content)
            return {problem for kind in ("confirmed", "flagged", "known") for problem in payload.get(kind, {})}
        except (ValueError, TypeError, AttributeError):
            return None

    @cache
    def account(self, login):
        if not LOGIN.fullmatch(login):
            return {}
        try:
            return self.read_json(f"https://api.github.com/users/{login}")
        except HTTPError as error:
            return {} if error.code == 404 else None
        except (URLError, TimeoutError):
            return None

    @cache
    def permission(self, login):
        try:
            return self.read_json(f"https://api.github.com/repos/{self.repo}/collaborators/{login}/permission").get("permission")
        except HTTPError as error:
            return "not_listed" if error.code == 404 else None
        except (URLError, TimeoutError):
            return None

    @cache
    def merges(self, login, strict):
        query = f"repo:{self.repo} is:pr is:merged author:{login}"
        days = set()
        first = None
        complete = True
        for order in (("asc", "desc") if strict else ("asc",)):
            params = urlencode({"q": query, "per_page": 100 if strict else 1, "sort": "created", "order": order})
            try:
                page = self.read_json(f"https://api.github.com/search/issues?{params}")
                count = page["total_count"]
                complete = complete and not page.get("incomplete_results", True)
                if not strict:
                    return True if count else (False if complete else None)
                rows = page["items"]
                for row in rows:
                    timestamp = (row.get("pull_request") or {}).get("merged_at") or row.get("closed_at")
                    if timestamp:
                        merged = dt.datetime.fromisoformat(timestamp)
                        days.add(merged.date())
                        first = min(first, merged) if first else merged
                    else:
                        complete = False
                if count <= len(rows) or len(days) >= MERGE_DAYS:
                    break
            except (URLError, TimeoutError, ValueError, KeyError, TypeError):
                return None
        if not complete:
            return None
        return bool(len(days) >= MERGE_DAYS and first and self.now - first >= dt.timedelta(days=FIRST_MERGE_DAYS))

    @cache
    def eligible(self, login, strict=True):
        if login == self.reviewer and self.reviewer_evidence.get("qualifies_via_merge_history") is True:
            return True
        account = self.account(login)
        if account is None:
            return None
        if account.get("type") != "User":
            return False
        trusted = self.trusted_reviewers()
        if trusted is not None and login in trusted:
            return True
        try:
            old_enough = self.now - dt.datetime.fromisoformat(account["created_at"]) >= dt.timedelta(days=ACCOUNT_DAYS)
        except (KeyError, TypeError, ValueError):
            return None
        if not old_enough:
            return False if trusted is not None else None
        merged = self.merges(login, strict)
        if merged is True:
            return True
        permission = self.permission(login)
        if permission in {"admin", "maintain", "write"}:
            return True
        return merged if permission is not None and trusted is not None else None

    def assess(self, row, vote="confirm"):
        if row.get("state", "open") != "open":
            return {"status": "closed"}
        if "review-hold" in row.get("labels", []):
            return {"status": "held"}
        kind = issue_finding(row.get("body", ""))
        if kind == "false_step":
            return {"status": "maintainer_review", "reason": "false_step"}
        if kind == "unknown":
            return {"status": "form_needs_review"}
        if row.get("independence") != "verified":
            return {"status": "authorship_pending"}
        maintainer_findings = self.maintainer_findings()
        if maintainer_findings is None:
            return {"status": "maintainer_records_unavailable"}
        if row["problem"] in maintainer_findings:
            return {"status": "maintainer_review", "reason": "existing_maintainer_finding"}
        if row.get("catalogued") is False:
            return {"status": "form_needs_review", "reason": "unknown_problem"}
        if kind == "novelty" and row.get("proof_exists_on_main") is not True:
            return {"status": "accepted_proof_required"}
        if row.get("comments_incomplete") or "vote_evidence" not in row:
            return {"status": "comments_unavailable"}
        notice = row["vote_evidence"].get("bot_notice") or {}
        if notice.get("blocker"):
            return {"status": "bot_notice_pending", "reason": notice["blocker"], "bot_notice": notice}
        if not row.get("catalogued") and not row["vote_evidence"].get("bot_tally"):
            return {"status": "catalogue_unverified"}

        try:
            recordable = dt.datetime.fromisoformat(row["created_at"]) + dt.timedelta(hours=MIN_OPEN_HOURS)
        except (KeyError, TypeError, ValueError):
            return {"status": "issue_age_unknown"}
        reporter = row.get("reporter", "").lower()
        conflicted = {reporter}
        if kind == "novelty":
            conflicted.update(row.get("proof_authors", []))
        confirmations, objections, unresolved_confirms, unresolved_objections = [], [], [], []
        my_command = None
        vote_evidence = row["vote_evidence"]
        required = (vote_evidence.get("bot_tally") or {}).get("required") or CONFIRMATIONS
        for record in vote_evidence["commands"]:
            login, command = record["user"].lower(), record["command"]
            if login == self.reviewer:
                my_command = command
            if login in conflicted:
                continue
            strict = command == "confirm"
            eligibility = self.eligible(login, strict)
            if eligibility is True:
                (confirmations if strict else objections).append(login)
            elif eligibility is None:
                (unresolved_confirms if strict else unresolved_objections).append(login)

        tally = vote_evidence.get("bot_tally")
        tally_current = bool(tally and tally.get("updated_at")
                             and not tally.get("newer_activity", tally.get("newer_commands")))
        result = {"kind": kind, "confirmations": confirmations, "objections": objections,
                  "required": required, "unresolved_confirmations": unresolved_confirms,
                  "unresolved_objections": unresolved_objections, "recordable_after": recordable.isoformat()}
        if objections:
            status = "objected"
        elif unresolved_objections:
            status = "objection_eligibility_unknown"
        elif tally_current and tally.get("has_objections"):
            status = "objected_upstream"
        elif len(confirmations) >= required:
            status = "waiting_minimum_age" if self.now < recordable else (
                "awaiting_maintainer_signoff" if kind == "novelty" else "awaiting_bot")
        elif len(confirmations) + len(unresolved_confirms) >= required:
            status = "confirmation_eligibility_unknown"
        elif tally_current and tally.get("counted", 0) >= required:
            status = "awaiting_upstream_tally"
        elif self.reviewer in conflicted:
            status = "reviewer_conflict"
        elif my_command == "confirm":
            status = "reviewer_already_confirmed"
        elif my_command == "object":
            status = "reviewer_objection_open"
        else:
            is_confirmation = vote == "confirm"
            eligibility = self.eligible(self.reviewer, strict=is_confirmation)
            ready = "confirmable" if is_confirmation else "objectionable"
            status = (ready if eligibility is True else
                      "reviewer_ineligible" if eligibility is False else "reviewer_eligibility_unknown")
        return {**result, "status": status}
