# Job Scout

The daily timer runs at 7:30 AM Pacific plus up to two minutes of jitter. Run
`python3 test_scout.py` for offline tests. A local `python3 scout.py run --dry-run`
does real public searches and prints signed links. Keep this output private.

## Selection

Keep the seven-item and 60-minute hard limits. One-off lower limits apply only
to the requested delivery. Use the East Bay city filters, with Fremont and
Newark as the southern edge. A regional search URL or employer headquarters
cannot establish a position's worksite. Check title, location and the full
posting. Reject affirmative defense and ITAR signals. Leave Express sourcing off.

Cold outreach and walk-ins remain disabled until the operator reopens them.
Warm recruiter follow-ups are weekday actions. Explicit zero-login application
forms and employer invitations can be used on weekends (no login-wall portals
such as Workday, SuccessFactors, Taleo, or iCIMS). Never submit on the user's
behalf. Undated invitations rank after advertised vacancies (ATS/employer boards have
no age cap; Craigslist keeps a 29-day window) and are uncapped within the
seven-item digest limit.
Unfinished online leads wait three days and rank below new leads. Done,
Skipped and active snoozes stay out.

## Supply

The local employer directory lives alongside the existing state file. Discovery
refreshes the directory weekly from public city manufacturing listings, rotates
through 36 employer sites daily and increases to 60 when fewer than 20 unshown
vacancies remain. Active sources get rechecked. Three consecutive read failures
retire an employer from the next weekly batch. Aggregator employer names can
prioritize official site checks. A search result alone cannot enter the digest.
Supported employer-linked recruiting boards join subsequent daily scans.

The reserve in state.json contains revalidated, unseen vacancies only. Expired,
disappeared or unconfirmed links drop out. Only successful delivery marks a job
shown. The reserve target is a refill trigger, never a reason to weaken filters.
See metrics.jsonl for source failures and inventory. Aggregator hits are employer
names, not confirmed openings. Company application forms in discovery.py require
explicit evidence of an invitation. Recheck JavaScript-only forms before renewing
a time-limited manual review.
