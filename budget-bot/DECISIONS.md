# Budget Bot — pinned decisions

> **Product name: Budget Bot.** Package is `budget_bot`; `/root/hermes-finance` and `python3 -m hermes_finance` are compatibility aliases.

## Locked (do not re-litigate without user)

| Decision | Value | When |
|----------|--------|------|
| Hardcap | **$1,100 / calendar month** (`hardcap_cents: 110000`) | 2026-10-25 (commute fuel; non-fuel ceiling vetoed. Was $1,050 from 2026-08-29; $1,000 from 2026-07-26; $1,111 seed 2026-07-21) |
| Rolling 30d hardcap | **Pinned later** (candidate: 15d past + 15d future) | 2026-07-26 |
| Pace vs bills | **v2 shipped 2026-08-07:** pace uses **committed** = spend + remaining unposted bill reserves (pre-charged); hardcap **breach** uses spend after **annual 1/12 amortization** (known yearly bills only); bills still clear safe-to-spend when posted | 2026-09-05 (amortize) |
| Pace v2.1 lead window | **Superseded 2026-08-18.** Calendar STS/reserves = **rest of current month** (no 7-day lead; no next-month leak). Rolling 30d still uses the 15d-ahead window. Past-due unpaid always reserve; arrears stack 6 months. | 2026-08-18 |
| Import↔Plaid dedupe | **Only on PDF/XLSX import** (not every Plaid upsert). Prefer Plaid when date+amount match import insts | 2026-08-07 |


| Remaining bills | **Reserve until matching post** in period; `day_of_month` = due/overdue coaching only (does not drop unpaid past-due) | 2026-08-03 |
| Recurring auto-detect | Must appear in **current + previous calendar month** or drop (cancel → immediate drop). **Shipped** `budget_bot recurring` → `recurring.json` | 2026-07-26/27 |
| Push notify | Firm pace + hardcap breach + rare anomalies **plus** one EOM leftover congrats (pri 0). Soft near-pace **culled**. Not mail; not ntfy; new-recurring = on-box only | 2026-08-24 |
| EOM leftover | Calendar STS of **prior** month **minus pending spend**; Pushover `Budget Bot: you saved $X` / `{Month} leftover is $X saved, well done!`; 1st 09:00 PT; skip if leftover ≤ 0; no auto-transfer | 2026-08-24 |
| Daily digests | **OFF** | 2026-08-02 |
| Live notify | **ON** (`notify_enabled: true`) — PayPal coverage until NorCal | 2026-08-02 |
| Anomaly coaching | **ON** rare ($40+ / 3× / once per merchant·month) | 2026-08-02 |
| Pace-hot / soft near-pace | **Culled 2026-08-24.** Firm pace only. | 2026-08-24 |
| Interrupt sleep | Firm over-budget pri 1; **all hardcap breaches pri 2** (incl. further txns while over); else pri 0 | 2026-08-24 |
| Transfers | PayPal↔CU + internal CU savings/MM/checking **excluded** from hardcap | 2026-08-02 |
| Bills | **Annual cadence:** NSSI personal property **$102** (Feb 12, `renews: false` — ends 12 months after the last in-band post, 2026-02-12 → 2027-02-12; 1/12 through Jan 2027, no Feb 2027 pull), CSAA Renters **$115.73** (Feb 12 endorsement), US Mobile device insurance **$75** (Aug 13). Cash-vs-bills sums the annual lump with monthly dues in the same 3d window. Leftover 1/12 every month; cash-vs-bills uses the cash pull in the 3d window; charge month spend counts 1/12. **Monthly:** CSAA auto **$70.09** (followed the Sept 8 2026 post; was $68.92), Spotify, SuperGrok $30, US Mobile $27, T-Mobile, Apple $0.99, EFF **$25.75 debit card EOM** (`active_from` 2026-08-01), Hetzner ~$15 on the **7th** (usage; pinned to invoice post). **Grok + US Mobile `auto_annual`:** a ~10× monthly post (8.5–11.5×; $280/$300) flips the row to annual the same evaluate — named always, opaque MasterMoney in the due window. Spotify/Apple untagged. | 2026-10-01 |
| Cash vs upcoming bills | Canned + Push: material dues, start **3d** before due, **stay until named post clears** (40d grace cap), cash < **2×**. Narrower, more cautious window than 5d 100%. Floor ≈ $17.50 → CSAA / Grok / US Mobile; hide Apple/T-Mobile/Spotify/Hetzner. | 2026-09-20 |
| Rolling window | Tapered: today + 14 days back @ 100%, 14 further days @ 50%, 7 days ahead (effective elapsed = 22 days, effective period = 29 days). On-pace line is effective elapsed × the calendar daily allotment. Photon and Pushover show headline + reserve-smoothed `Discretionary:` line. Loud push (pri 2) reserved for `Discretionary >= 5d`; firm (pri 1) when headline ≥1d and discretionary <5d. Savings-drain pri 1 once/month when net savings withdrawals > monthly budget. 10am PT Photon recovery buzz (6 rotating formats + one-shot "Back on pace" win) while `Discretionary > 0d`. | 2026-12-13 |
| Product goal | **Coaching book** for pace and Pushover. **Tax book** is separate: sticky character overlay, year tie-out, quarterly review email. No asset register. | 2026-10-23 |
| Runtime model | Cron + rules (no always-on Hermes Agent process) | 2026-07-26 |
| Grok charges | **SuperGrok $30** = monthly bill; $5/$15 usage = discretionary when charged | 2026-08-18 |
| SaaS tax match | `saas: true` bills allow **~10% over** the pre-tax reserve (plus the usual ±$1) so CA tax-inclusive charges still clear. **Grok / Apple / Spotify** tagged. Not a global ±10% on opaque rows (EFF $25.75 vs US Mobile $27). When an in-band post lands (webhook/poll/evaluate), **`amount_cents` follows the posted amount** so next month reserves $33 not $30. $5/$15 usage is out of band and does not rewrite. | 2026-09-05 |
| Subscription price follow | A **named** post in the due window, within the larger of **$10** or **10%**, rewrites `amount_cents` (or `annual_cents` for renewing `cadence: annual` bills, shipped 2026-12-09). Past that band on the way up does not rewrite; one ask on budget-status, no Pushover. Split catch-ups, sibling bills, and small same-merchant charges (<50% of annual) are ignored. Opaque 10% stays SaaS-only. | 2026-12-09 |
| Reserve auto-ask | Same band as bills: drift ≤$1 no-op; drift within **max($10, 10%)** silently updates `monthly_cents`; larger drift sends inline Photon `y`/`n` ask (90d snooze on `n`). Default **`dampened_ttm`**: 30% blend toward TTM, capped ±25% per step (`car-maintenance`, `glasses`, future lumpy reserves; opt out via `auto_ask: "manual"`). **`schedule_or_ttm`**: `max(scheduled cash_only bills, TTM)` (`iHerb`). **`tax_year`**: Photon `y`/`n` asks `tax_year` on IRS/FTB post, then latest tax year ÷ 12 (`taxes`). | 2026-12-09 |
| N-month bills | `interval_months` **1–6** (iHerb delivery periods, including every 2 months). **2–6** reserve the **full** `amount_cents` on that cadence (`anchor` YYYY-MM): cash-vs-bills, arrears, clear, amount-follow. Not a 1/N sinking fund. Detector queues a confirm when the same merchant posts the same amount (±$1) on a constant 1–6 month gap, one delivery a month. Varying baskets and rows that already match `bills[]` are skipped. **No auto-enroll.** | 2026-10-03 |
| Alert channel v0 | Email via `notify-email.sh` (Resend) | 2026-07-21 |
| Alert channel v1 | **Pushover** for firm pace + hardcap breach (`notify-pushover.sh`); Twilio deferred. Soft near-pace culled 2026-08-24. | 2026-08-24 |
| Near-instant review | **Plaid webhooks** primary + **15m poll backup**; sync → auto-review → budget interrupts (no digest) | 2026-08-02 |
| Same-sync dump | **One Pushover** if Plaid lands several new charges in one sync; still one-per-txn when they arrive live | 2026-08-16 |
| Sync-break detection | **ITEM ERROR / LOGIN_REQUIRED = break** — **Pushover immediately** with **24h Funnel re-login URL**; **no email**. Confirm webhook with `/item/get`. **6h suppress** after update-mode Link. **No `/transactions/sync` immediately after update-mode** (NorCal flakes). Poll `/item/get` — stale if last success **>72h**. No scheduled `/transactions/refresh`. | 2026-08-24 |
| NorCal Plaid | Linked 2026-08-03; **quarantined** — balances 100× high; txns not ready; CU still import until promote | 2026-08-03 |
| Cadence | Daily digest (morning PT) + interrupts (hardcap/pace/anomaly) | 2026-07-21 |
| Merchants in coaching | **Yes** — shoulder-taps name merchants | 2026-07-21 |
| Institution order | **PayPal v1** → **1st Nor Cal v1.5/2.0** (on Plaid; deferred by choice) | 2026-07-21 |
| Runtime | No Hermes SaaS sub; box jobs + Grok Build as co-admin builder | 2026-07-21 |
| Package home | `/root/budget-bot` (Python CLI `budget_bot`) + astra-config agent-job | 2026-09-20 (was `/root/hermes-finance`) |
| Amount sign | **Positive cents = spend/outflow** toward hardcap. **Refunds net spend** (credit vouchers / merchant returns). True income (sales, payroll, checks) does not. A tax ruling's `counts_as_spend` overrides this. | 2026-10-23 |
| Tax overlay | Local `accounting/tax-classifications.json` (never git). One character per locked row. Auto-review does not retag it; Plaid upsert keeps the coach category. Characters: `return_of_capital`, `wages`, `other_taxable_income`, `refund`, `transfer`, `gift` (received), `deductible` (a gift he made, when it is one), `nondeductible_personal`. | 2026-10-23 |
| Tax category map | No row ruling: Charity → deductible; refund-shaped credits → refund; groceries, shopping, gas, dining, entertainment, utilities, software, insurance, postage, personal care, transportation, housing, fitness, misc → nondeductible personal. Medical, irregular, and income stay manual. A locked row wins. The map does not change hardcap spend. | 2026-11-02 |
| Tax review | **Email only.** 1st of Jan/Apr/Jul/Oct, 09:00 PT, first 7 days (same grace as leftover). Prior quarter. Not Pushover. | 2026-10-23 |
| Buy queue matching floor | **Enforce `not_before` floor (added-date inclusive matching: posted >= floor)** for every buy-list item (auto-clears + asks). Stamped from table (`Added YYYY-MM-DD` or `_today_pt()`). Legacy rows safely stamped. Older txns never match. | 2026-11-10 |
| Pending txns | **Excluded** from hardcap until posted | 2026-07-21 (pinned tonight) |
| Transfers | **Excluded** (`transfer: true`) | 2026-07-21 (pinned tonight) |
| Notify default | **Dry-run** until `notify_enabled: true` or `HERMES_LIVE=1` | 2026-07-21 (pinned tonight) |
| Mode default | `fixture` until Plaid live | 2026-07-21 (pinned tonight) |

## Deferred (need user or live data later)

| Item | Notes |
|------|--------|
| Firm-pace Push → Overall | **Skipped 2026-09-20.** Trigger stays calendar. Do not discuss or ship. |
| ~~Bill lead-time window (pace v2.1)~~ | **Moved to Locked 2026-08-12** — was listed deferred after the code already shipped. |
| Plaid Trial keys | User creates account; store in `/etc/budget-bot.env` |
| PayPal Link OAuth | User browser session; first live Item |
| 1st Nor Cal Link | After PayPal proven |
| Live email on | Flip `notify_enabled` when digests look right |
| Systemd timer | Wire 2–4×/day after dry-runs look good |
| Bills/goals list | Empty for now; safe-to-spend = hardcap − spend |
| Anomaly thresholds | merchant 3× / category 2.5× / min $15 — tune after real PayPal |
| Token encryption | chmod-only v1 on single-tenant VPS |
| Category mapping | Plaid categories → baseline labels |
| ask_panel weekly | Optional; templates first |
| Asset register | **Deferred.** Bankruptcy schedules are on OneDrive, not on this box. No sync until asked. A schedule value is filing-date value, not cost basis. |
| ntfy / Telegram | Post-email |
| hermes status MCP tool | Optional chat surface |
| Repo remote | Not pushed; local only for now (like early experiments) |

## Wanted v2 (do not drop)

| Item | Notes |
|------|--------|
| **Annual cadence + 1/12 amortize** | ✅ shipped 2026-09-05. `cadence: annual` + `annual_cents` + anniversary `month`/`day_of_month`: leftover always 1/12 (no 12-month arrears stack); cash-vs-bills uses cash pull; charge month hardcap spend = 1/12. Monthly `annual_cents` without cadence still just sizes a monthly due. Seeded NSSI $102 (`renews: false` as of 2026-09-21) + CSAA Renters $115.73 + US Mobile insurance $75. |

## Data safety (locked)

| Decision | Value |
|----------|--------|
| Bank/txn data → GitHub | **NEVER** (txns, xlsx, tokens, live digests, filled env) |
| Runtime home | `~/.local/state/budget-bot/` mode 700/600 only |
| Code publish | code + synthetic fixtures only |

## Not chosen (explicit non-decisions)

- No per-category hardcaps
- No MX
- No Cleo-style roast persona

### 2026-08-04 Plaid scale rework
- Cursor written after store upsert/remove (not before).
- Plaid `removed` applied via `remove_txns`.
- `plaid-sync --force` without `--item-id` no longer includes quarantined Items (`--include-quarantine` for intentional bulk).
- Unit tests: `tests/test_plaid_scale.py`.
