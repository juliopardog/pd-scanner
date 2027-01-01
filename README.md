# Opportunity Scanner — Pardo Digital

Pulls every set-aside contract opportunity SAM.gov publishes, scores each one
against your business profile, sorts it into **interested / maybe / not_useful**
with a reason for every point, alerts you (email + webhook), and exposes it all
through a JSON API your bots can read, label, analyze and help tune.

## How SAM.gov publishes opportunities (and how we collect them)

| Source | What it is | Limits | Our use |
|---|---|---|---|
| **Daily bulk CSV** (`ContractOpportunitiesFullCSV.csv` on S3) | Every active notice, full description text, refreshed ~04:30 UTC daily (~200 MB, ~70k rows) | None, no key | **Primary.** Downloaded only when its ETag changes. |
| **Opportunities API v2** (`api.sam.gov/opportunities/v2/search`) | Search by date, set-aside, NAICS, state…; 1,000 rows/page, 1-year date window | API key required; daily request cap (low for personal keys, higher for keys with an entity role) | **Optional delta** for notices posted since the morning extract. One query per set-aside. |
| Description / attachments | API returns a *link* to the description; attachments are `resourceLinks` | Each fetch costs a request | Only for shortlisted notices (future). |

What the real data (16 Nov 2026) taught us, and what the scanner does about it:

- **54% of veteran set-asides leave place of performance blank.** Filtering on
  SAM's `state` field would drop half the market, so `geo.py` resolves location from
  the text (states, cities, bases such as Fort Moore or Robins AFB) and falls back
  to the contracting office as a weak signal.
- **One solicitation is often posted several times under different notice IDs**
  (an amendment gets a new id). Those are one opportunity: the new posting
  updates the record you already have, and history stays on the original id.
  A change to the due date, set-aside, award value, or other material fields
  alerts as `Amendment to <solicitation number>`. A description-only edit is
  saved and does not send another alert. On startup the scanner merges
  duplicates already in the database and does not re-send alerts that already
  went out.
- **After an award, `BaseType` still shows the original type** (for example
  "Presolicitation"), so the current type is checked to drop award notices.
- **The "Full" extract still contains notices whose deadlines have passed**
  (17k of 21k), so deadlines are enforced locally.
- **NAICS alone is noisy.** 811210 is mostly dental and lab equipment repair, so
  keywords, negative keywords and PSC codes carry real weight.

## Architecture

```
SAM.gov bulk CSV ─┐                                 ┌─> email (instant ≥55, daily digest)
SAM.gov API ──────┴─> ingest ─> opportunities ─> score (per profile) ─┼─> signed webhook ─> your bots
                     (hash/version)   table        rules from YAML     └─> JSON API <──────── your bots
                                                         ^                    │ feedback, analysis,
                                                         └── human edits YAML ┘ rule proposals
```

- **Profiles** (`config/profiles/*.yaml`): one per business or scouting target. Every
  profile is scored independently against the same data. Adding a second business
  line, a teaming partner or a client is a new YAML file, not new code.
- **Tracks** within a profile: business lines (`cloud_it`, `flooring`, `resell_supply`,
  `drone`) with their own NAICS, PSC, keywords and remote rules. A notice is scored
  against every track and the best one wins.
- **Lanes and capture leads** (`intake:` in the profile): each match is routed to a lane
  (A flooring, A*/A+ construction notices where flooring must dominate, B IT/software
  with remote OK, C supply/resell shipped anywhere, D drone/UAS on the East Coast) by a
  NAICS plan. Unrestricted (no set-aside) notices are kept for tracks with
  `no_set_aside: true`. Sources Sought / Presolicitation notices are `pursuit: capture`
  ("not a bid yet"), even under a set-aside you are not certified for (flag
  `CERTIFICATION`). Review flags (`NO_SET_ASIDE`, `LARGE_VEHICLE`,
  `INCUMBENT_FOLLOW_ON`, `SPECIAL_PROGRAM`, `SIZE`, `DEADLINE`, ...) and discovery
  flags (`VA_NCO7`, `HUBZONE_WATCH`, `LOW_PRIORITY_NAICS`, `OEM_AUTHORIZATION`; see
  Scoring) never reject.
- **Attachments:** about a third of notices have a one-line or empty description and
  put the real scope in attached files. Each cycle, after scoring, the scanner reads
  the attachments of up to 60 promising notices (current matches, plus "not relevant"
  rejects whose NAICS/PSC codes point at a track), extracts the text (PDF, Word, Excel,
  text), and re-scores them. It uses SAM.gov's public attachment endpoints, so it does
  **not** use the SAM API key's quota. A notice is re-read when it is amended. Text is
  kept until 30 days after the deadline. Run it by hand with
  `python -m scanner documents [--limit N] [--notice ID]`.
- **Jev second opinion (test mode):** with `JEV_API_KEY` in `.env`, each cycle sends
  every candidate whose attachments have been read to Jev (TypeSafe AI's decision
  model, ~0.3 s and a fraction of a cent each) with four questions: fit for Pardo
  (0–100), "is flooring the main work?", "remote-capable IT?", and which line it is.
  `jev.mode: shadow` (the default) shows the answers on each notice and on the Bots →
  Jev tab ("rules said no, Jev says yes" and the reverse) without changing scores or
  alerts. `GET /jev` returns the same comparison; `python -m scanner jev [--report]`.
- **Model bake-off (one-off test, needs `GEMINI_API_KEY`):** sends one bid package to
  Gemini 4 Neon and Gemini 4 Hydrogen with the same instructions ("list every requirement
  the offeror must meet") and writes each model's list, tokens, cost and time to
  `bakeoff-*.md` and `.json`. Give it a notice id or solicitation number already in the
  scanner (the files are downloaded again from SAM.gov so PDFs go as PDFs; the stored text
  is the fallback) or a folder of files. With `--key FILE` (one requirement per line, `#`
  lines ignored) it scores each model: found, missed, and made up, with a made-up
  requirement counting as much as a missed one. Matching is by wording, so read the lists
  before trusting the counts. It changes nothing in the database. Use a key from a billed
  Cloud project, so Google doesn't use what you send:
  `python -m scanner bakeoff --notice 1305M327Q0043 --key key.txt --out /bakeoff`.
  With `--summaries` it compares plain-English summaries instead: each notice goes to
  Gemini 4 Neon and to the scanner's own Claude summary call (same prompt, same notice
  text, same summary shape), and it writes a side-by-side page per notice plus totals of
  tokens, cost and time to `summaries-<time>/`. Pick notices with `--notice` (repeatable)
  or `--recent N` (the newest matches whose attachments were read). Needs both
  `ANTHROPIC_API_KEY` and `GEMINI_API_KEY`. The stored summaries are never touched:
  `python -m scanner bakeoff --summaries --recent 5 --out /bakeoff`.
- **Who won this before (USAspending.gov, free, no key):** after alerts go out, each
  cycle looks up past contract awards for up to 20 open matches (plus anything labeled
  Interested/Bid). For each notice it shows (1) what this buying office bought under the
  same NAICS in the last 5 years, from whom and for how much (contract numbers start
  with the office code that also starts the solicitation number); (2) the award that is
  **possibly the current contract**: one ending within ~6 months before / 18 months after
  today whose description shares words with the notice title, i.e. the likely
  incumbent; (3) the same NAICS in the same state (or at the same agency for remote
  work): number of contracts, typical price and middle half, how many went to SDVOSBs,
  and who wins most. About 5 requests per notice; refreshed when the notice is amended
  or after 7 days. `GET/POST /opportunities/{id}/awards`.
- **Award intelligence (same lookup, `scanner/award_intel.py`, profile block
  `award_intel`):** for federal notices only. GPR leads, and hand-entered or imported
  leads without a federal contract number (or with a county/city/state buyer), show
  **not applicable** and cost no request.
  - **Likely incumbent:** candidates come only from awards USAspending returned. Each
    one has a confidence and a reason. **HIGH** means the notice cites that contract
    number, or the award is listed under this solicitation number, or it has the same
    office code + NAICS, is still running, and shares 3 or more title keywords.
    **MEDIUM** means same agency + NAICS + PSC + 2 or more title keywords. **LOW** is a
    weaker tie. No match shows **"no incumbent found"**. For the top 3, the award page
    (`/api/v2/awards/<id>/`) adds recipient + UEI, obligated, base + all options,
    start / current end / potential end, extent competed, set-aside, number of offers,
    and the usaspending.gov link.
  - **Top recipients** for the notice's NAICS + agency over the last 3 fiscal years.
    SDVOSB / VOSB / small flags come only from USAspending's recipient-type filters
    for that scope. A flag the data can't settle shows *unknown*.
  - **Subcontracting / teaming:** subawards of the likely incumbents
    (`/api/v2/subawards/`), plus primes that subcontract under the same NAICS + agency
    and their subs (sub UEI where USAspending has it, else null). Subaward data is
    self-reported by primes (FSRS) and is often incomplete.
  - **Recompete watch:** awards under Pardo's NAICS whose *potential* end date is 6–18
    months out (`award_intel.recompete_watch`). Pardo's NAICS come from
    `intake.naics_lanes` unless `recompete_watch.naics` is set. Sources are the likely
    incumbents and a small per-NAICS sweep each cycle. An award with no potential end
    date is never flagged. `GET /recompete-watch[?naics=541512]`, the **Recompetes**
    page, and a badge on the notice's award card.
  - **Expiring-contract radar:** a separate list of federal contracts (types A–D)
    whose *current* end date falls inside the next 180 days (or a window you set),
    in Pardo's target NAICS, from $10,000 to $150,000. Place of performance is
    Georgia, plus VA VISN 7 (`36C247`) in Alabama and South Carolina. DLA Aviation,
    DLA Weapons Support, DLA Troop Support, and national DLA NSN/OEM parts orders
    are left out. Descriptions are matched to the TD SYNNEX line card (`direct` vs
    `shared`). `python -m scanner scan-recompetes`, `POST /api/recompetes/sync`,
    and the **Re-Competes** page. A USAspending outage is recorded and does not
    touch a lead. Rows already stored are never deleted.
  - Shown on the lead page ("Who won this before"), in `GET /opportunities/{id}/awards`
    (`intel`), on `GET /opportunities/{id}` (`award_intel`), and in the bot brief
    (`awards.intel`, plus plain-text lines).
  - **Caching and politeness:** everything is cached in the DB for `cache_days` (7).
    That covers the per-notice lookup, `award_details` (award pages + their subawards)
    and `usaspending_cache` (NAICS + agency answers, sweeps). Requests are spaced 0.5 s
    apart, capped at 400 per cycle (the rest waits for the next cycle and is marked
    *partial*), and retried at most 3 times on 429/5xx/network errors with backoff
    (2/4/8 s or Retry-After). Never the SAM.gov key or quota. Failures are stored per
    part and retried after 12 h. They never block scoring, alerts or the cycle, and no
    lead, label, status or score is ever changed.
- **Pricing comps on every notice card (same lookup, no extra request):** each row of
  the Opportunities list, the Brief's cards and the Pipeline cards show one muted line,
  e.g. "Comps PEACH FLOORS LLC $180K · Jan 2023 · SDVOSB +5 more" (hover for the rest
  and why each is a comp). The lead page's "Who won this before" card opens with a
  **Recent comps** table (winner, amount, date, set-aside, why it's a comp, USAspending
  link). Comps are real past awards from the stored lookup, deduplicated by contract
  number, most specific first: a contract the notice cites as current/previous, then the
  possibly-current contract, then the same buying office + NAICS, the same office +
  PSC, the same NAICS (state or agency), the same agency + PSC; newest first within
  each. The date is the date the award was signed ("Base Obligation Date"); lookups
  made before this field was stored show the start date until their next refresh. The
  set-aside comes only from an award detail page already cached (likely incumbents,
  recompete sweep); otherwise it shows "—" (unknown, never guessed). States: *Comps
  pending* (not looked up yet), *No comps found*, *Comps unavailable* (last lookup
  failed); state/local leads show no line. Never looked-up notices are looked up first
  each cycle (Bid, then Research, then Interested labels, then matches by score), within
  the same 20-notice / 400-request limits. API: `comps` on every `GET /opportunities`
  item (top 3, one batched read per page), on `GET /opportunities/{id}` and
  `GET/POST /opportunities/{id}/awards` (top 5), and `awards.comps` in the bot brief.
- **Versions:** an amended notice gets a new version and is re-scored. A material
  change (due date, set-aside, award value, location, …) re-alerts as
  `opportunity.updated` with `alert_label` set to `Amendment to <solicitation number>`.
  A description-only edit does not re-alert. Re-scoring a notice that already
  alerted (for example after Jev rates it again) does not send another "new"
  alert; an alert goes out when the score crosses the threshold for the first time.
- **Same code on SQLite (laptop) and Postgres (server).** Only `SCANNER_DATABASE_URL`
  changes.

## Quick start (this PC)

```powershell
cd "C:\Users\julio\Downloads\Pardo digital SDVOSB scan"
copy .env.example .env      # then fill in what you need
.\.venv\Scripts\python.exe -m scanner run            # ingest + score + notify
.\.venv\Scripts\python.exe -m scanner top --bucket maybe
.\.venv\Scripts\python.exe -m scanner explain <notice_id>
.\.venv\Scripts\python.exe -m scanner serve          # dashboard at http://localhost:8000/
.\.venv\Scripts\python.exe -m scanner serve --docs   # ...plus API docs at /docs
```

Fresh setup on another Windows machine: `py -3.12 -m venv .venv`, then
`.venv\Scripts\pip install -r requirements.txt`. **If Windows Smart App Control
blocks SQLAlchemy's DLL** ("An Application Control policy has blocked this file"),
reinstall it as pure Python:
`set DISABLE_SQLALCHEMY_CEXT=1` and then
`pip install --force-reinstall --no-binary sqlalchemy sqlalchemy`.

Commands: `init`, `ingest [--force] [--file PATH] [--api] [--retry-key]`, `score [--rescore]`, `watch [--notice ID] [--unknown]`,
`notify [--digest] [--dry-run]`, `run [--api] [--digest] [--retry-key]`, `top`, `explain`,
`value [--notice ID] [--force]`, `deadlines [--notice ID] [--dry-run]`, `serve [--docs]`, `dashboard-password [--write-env FILE]`, `check-profile [FILE ...]`.

**SAM amendment watcher.** Once a day (first scan after midnight ET) every tracked notice is
re-checked on SAM.gov's public, keyless detail / history / attachment endpoints. Tracked means
labelled Interested, Research or Bid, or unlabelled and scoring Interested, and no more than a day past
its deadline (`watch:` in the profile). Between the daily runs, every scan also re-checks the
notices labelled in `watch.sync_labels` (Interested, Research, Bid) that were not checked in the
last `sync_interval_hours` (2), so a cancellation shows within one scan. It looks for:
- new versions;
- deadline changes, compared as instants;
- set-aside, title or description changes;
- attachments added, resized or removed (keyed by resourceId);
- new links;
- cancellation (`cancelled: true`, a cancellation notice, or a cancelled status/type; archived
  alone is recorded but is not a cancellation).

A notice SAM.gov cancels is never deleted or hidden: it gets `sam_cancelled_at`, a
**Cancelled on SAM.gov** badge and banner in the dashboard, a `notice.cancelled` bot event, and
no more deadline or site-visit reminders. It stops being re-checked. Julio (or a bot) then sets
the status **Cancelled**, which is not a no-bid and is never held. When SAM posts an amendment,
bot fit notes written before it show as stale ("Fit note stale — amended") until a bot posts a
new one, and bots get a `notice.amended` event.

Changed attachments are read again. On notices you labelled Interested/Research/Bid it emails and
webhooks **RE-VALIDATION REQUIRED** (`opportunity.updated`, `alert_label: "Amendment to <sol#>"`,
plus the change list). Other changes are only logged. The amendment number comes from attachment
names or the title. If neither has one, SAM's `modify` versions are counted and marked *verify*.
Your own due date and amendment number (the notice page, "Your own values") are never overwritten.

If SAM's history or attachment list fails or 404s, the notice becomes **UNKNOWN** ("not 'no
change'"), keeps its last good snapshot, and is retried every scan. /system, the Brief and the
digest show the count. Run it now with `python -m scanner watch [--notice ID] [--unknown] [--sync]`, or press
**Check SAM.gov now** on a notice (`POST /opportunities/{id}/watch/check`, signed-in person only).

If SAM.gov answers "not found" (HTTP 404 or 410, not a timeout or a server error) on 3 checks in a
row (`watch.not_found_archive_after` in the profile, or `SCANNER_WATCH_NOT_FOUND_ARCHIVE_AFTER`;
0 = never), the notice is set **GONE**: the watcher stops checking it, it no longer counts as
UNKNOWN in /system, the Brief or the digest, and /system's watch summary lists it under `gone`.
The lead, the watch row and its last good snapshot are kept. Notices already stuck UNKNOWN with
that many failures, the last one a 404, are set GONE on the next watcher run without another SAM
call. **Check SAM.gov now** still checks a GONE notice; if SAM answers, it is back to normal.

**SAM API key and scan health.** The daily CSV is the backbone; the keyed search only adds
same-day postings. A personal key gets 10 calls a day, or 1,000 once its account has a role on
your SAM.gov entity (resets 00:00 UTC). Set `SAM_API_KEY_DAILY_CAP=1000` after adding the role and
leave `SAM_API_DAILY_CALLS` blank (delete an old `SAM_API_DAILY_CALLS=4` line copied from
`.env.example`, which would keep it at 4): the scanner then uses a fifth of the cap (200) and
searches every scan instead of twice a day. The scanner counts
every keyed call locally, makes at most `SAM_API_MAX_PER_RUN` (2) broad searches per scan
(`ptype=o,k,p,r`, posted today, no NAICS filter: filtering is local) and never more than
`SAM_API_DAILY_CALLS` (blank: 4 on a 10-call key, leaving the rest for the bots) or
`SAM_API_KEY_DAILY_CAP` (10). A 429
pauses keyed calls until SAM's Retry-After (else 00:00 UTC). A 401/403 means the key expired or
was revoked: keyed calls stop for the rest of the UTC day, a "SAM.gov API key rejected" health
problem opens, and `--retry-key` tries again after you update `SAM_API_KEY`. Whenever the
same-day search can't run, /system, the Brief and the digest say
"SCAN INCOMPLETE: same-day keyed search skipped — <reason>; postings arrive with next CSV".
The Brief's *Scan coverage* card also shows keyless SAM calls (attachments), the SAM file's
date/size/newest posting, notices with amendment status UNKNOWN, rows kept by lane and rows
screened out by reason.

**Contract value (never a made-up number).** Every scan fills `est_value_low/high/basis/confidence`
for open matches from the first rung that applies:
1. a magnitude stated in the notice or attachments (HIGH);
2. linked predecessor awards, either cited as the current/previous contract or flagged
   "possibly the current contract" (min..max, MEDIUM);
3. this office + PSC in the last 5 years, with 3 or more awards (middle half, MEDIUM at 8 or
   more, else LOW);
4. the same sub-agency + PSC, with 5 or more awards (LOW, labelled "agency-wide proxy, not this office");
5. otherwise **unknown**, with what is needed to price it.

When the awards span too widely (`value_ladder.max_spread_ratio`, e.g. $152 to $4.5M), they are
shown as "history, not an estimate" and the value stays unknown. Resells (lane C) only take a
stated magnitude and carry a cash-to-front note. Amounts are rounded:
- >= $1M to $100K;
- >= $100K to $10K;
- >= $10K to $1K;
- else to $100.

The estimate is on the notice page (Contract value), in webhooks (`value`) and at
`GET /opportunities/{id}/value`. Recompute it now with `python -m scanner value [--notice ID] [--force]`.

**Deadline ladder.** Each notice keeps its dated obligations, from these sources:
- `DUE`: SAM's response deadline, with a wrong year corrected (below). The amendment watcher's value wins when it is newer, and your own due date wins over both.
- `QUESTIONS` and `SITE_VISIT`: from the document gate.
- `ORAL` and `AMENDMENT_ACK`: from dates next to the `deadlines.extract` phrases. Once the watcher has seen an amendment, `AMENDMENT_ACK` is also "acknowledge amendment N with the offer".
- `OTHER`: entered by hand on the notice page (`POST /opportunities/{id}/deadlines`).

**Wrong year on SAM.gov.** Around New Year, contracting officers type the old year (posted
2026-12-28, due 2026-01-08). When the deadline is before the posting date, and the same date one
year later is after the posting date by 120 days or less, the scanner uses the later date
everywhere (scoring, open lists, alerts, Readiness, work record). SAM's own value stays stored and
is returned as `raw_response_deadline`, with `deadline_year_corrected: true`; the dashboard says
"year corrected from SAM". Your hand-entered date still wins. The rule is in
`scanner/effective_deadline.py`.

A changed date supersedes the old one and keeps it as history. Your hand-entered dates are never overwritten: a different SAM value is logged as "reported". For notices labelled **Bid**, email + webhook alerts (`event: opportunity.deadline`) go out at 7 days, 72 h, 24 h and 4 h before each deadline:
- each milestone (notice + kind + deadline time + threshold) is emailed **at most once**, and only the tightest threshold crossed is sent. The deadline row being re-created with the same time (a re-sync, a supersede) does not count as new;
- a changed date, a new tighter threshold or a newly Bid-labelled notice alerts again;
- the worker checks every 15 minutes between scans;
- **email routing (default `split`)**: the long-range reminders (7 d, 72 h: anything with more than
  `SCANNER_DEADLINE_EMAIL_INSTANT_WITHIN` / `notify.email.deadline_instant_within` left, default
  `24h`) are **not** emailed one by one. They are held and listed once in the next daily digest,
  grouped by notice. The 24 h and 4 h ones are emailed at once, several in the same tick share one
  email. The webhook (`opportunity.deadline`) still fires at once for every milestone.
  Why: SAM deadlines sit on different clock hours, so with every crossing emailed at once the
  7 d / 72 h reminders trickled in as one email per hour.
- a held reminder is never lost and never stale: if the 24 h email goes out first, it carries the
  news and the reminder is dropped from the digest (`covered`). If the profile has no threshold inside
  the window, a held reminder that reaches the window before a digest is emailed at once. A reminder
  whose deadline passed (`expired`) or whose date changed is never emailed; the new date alerts on its own.
  `SCANNER_ALERT_EMAILS=deadline:instant` brings back the old one-email-per-crossing behaviour;
  `deadline:digest` and `deadline:off` also work.

**Alert emails: once, per channel, and optionally digest-only.** Deadline, site-visit
and RE-VALIDATION alerts track email and webhook separately (stored in the database,
so restarts don't re-send). A failed webhook is retried alone (the email that already
went out is not sent again) and a failed email is retried alone. A failed channel is
tried at most `SCANNER_ALERT_MAX_ATTEMPTS` times (default 5); deadline alerts wait
`SCANNER_ALERT_RETRY_MINUTES` (default 15), then 2x, 4x, ... between tries. A channel that
gives up stays `failed` on the notice page / dashboard. Each alert email kind can be
`instant` (default; deadlines default to `split`, above), `digest` (held and listed once in the next daily digest) or `off`,
set per kind in the profile (`notify.email.alerts: {match, deadline, site_visit,
revalidation}`) or for all of them at once in `.env`, which wins:
`SCANNER_ALERT_EMAILS=digest` or `SCANNER_ALERT_EMAILS=deadline:digest,site_visit:off`.
Webhooks to the bots keep firing in every mode. With `digest` on any kind, the daily
digest goes out even when `daily_digest` is false, so nothing held is dropped. Note: a
4-hour deadline alert held for a 7 AM digest can arrive after the deadline; `digest`
suits the 7-day / 72-hour reminders best.

A document date without a time is read as 9:00 AM ET (early, to be safe) and marked LOW. Run it now with `python -m scanner deadlines [--notice ID] [--dry-run]`.

Run the tests with `.\.venv\Scripts\python.exe -m pytest tests`. After editing a profile,
run `python -m scanner check-profile`: it catches typos (`treshold:`), words where numbers go,
`maybe` above `interested`, and settings so strict a textbook notice can't match.

**CI.** Every pull request runs `.github/workflows/ci.yml`: the tests on SQLite *and* on
Postgres 16 (production's database), the profile check, shellcheck plus the AWS template
linter for `ops/`, and a build of both Docker images. Turn on *Settings → Branches → Require
status checks* on GitHub so a red build can't be merged.

## Scoring (what "useful" means)

Hard filters reject first, and the rule name is recorded in `rejected_by`:
`set_aside`, `notice_type`, `overseas`, `deadline_passed`, `deadline_too_close`,
`not_relevant` (track relevance below `min_relevance`), `not_flooring` (lanes A*/A+),
`geography`, `out_of_capability` (title patterns, bids only), `duplicate`. Lanes marked
`never_no_bid` (B, C) only reject on certification, expired deadline, overseas,
clearance (or geography / relevance); a short deadline or a Jev doubt becomes a flag.

Score = **relevance** (NAICS + PSC + keywords, title counts 2×, minus negatives) +
**context** (set-aside bonus + notice type + state bonus − tight deadline), clamped
to 0–100. Notices scoring 50 or more are `interested`, 35 or more are `maybe`, and an
instant alert (email + bot webhook) goes out at 55 or more. All of this is in the YAML.

**Discovery re-aim** (`discovery:` in the YAML, Dec 12 audit; defaults in
`scanner/scoring.py` `DISCOVERY_DEFAULTS`). Ranking only: these rules add or subtract
points and add flags, and never reject, hide, delete or label a notice. A down-rank
never pushes a notice that would be shown (`maybe`+) to `not_useful`.

| Rule (sub-block) | Effect (default points) | Flag |
| --- | --- | --- |
| `vet_set_aside` | +5 on top of the set-aside bonus for SDVOSBC, SDVOSBS, VOSB, VSA, VSS (Pardo: VetCert SDVOSB + VOSB). `VOSB` is also a targeted set-aside (+15) | (reason only) |
| `va_nco7` | +8 for VA Network Contract Office 7 (solicitation `36C247…` or office naming NCO 7) on the `cloud_it` track or NAICS 238330 | `VA_NCO7` |
| `hubzone_watch` | +4 for IT/cloud work under HZC/HZS or citing the HUBZone price preference (52.219-4). **Watch only:** HUBZone certification is pending; HZC/HZS stay uncertified (bids rejected, capture leads capped at maybe), and these points never change the bucket or cross the alert line | `HUBZONE_WATCH` "HUBZone watch (certification pending, not bid-ready)" |
| `low_priority_naics` | −10 for NAICS 236220, except an SDVOSB/VOSB set-aside where flooring is the main work (scored as normal flooring). 238330 is untouched | `LOW_PRIORITY_NAICS` |
| `oem_resale` | −15 for brand-name resale needing OEM/manufacturer authorization ("authorized reseller/distributor", "letter of authorization", "brand name only") unless SDVOSB/VOSB, or a brand in `partners_on_file` (empty until an authorization/distributor agreement is actually on file) | `OEM_AUTHORIZATION` |

**Attachment text** (`documents:` in the YAML) counts more cautiously than the
description, because contract boilerplate mentions "website", "network" or "floor"
everywhere: a keyword must appear at least 3 times in the files, earns half its points,
and all document points together max out at 15. Negative keywords found only in the
files are shown as a flag (`⚑ 'top secret' mentioned in documents (29x)`) and subtract
nothing; set `negative_weight` above 0 to change that.

## Georgia Procurement Registry (GPR)

A second source: state, Team Georgia (GA@Works), city, county and school-district
bids from the public [GPR](https://ssl.doas.state.ga.us/gpr/) (no login, no key).
The worker checks it weekdays at 7:40 AM ET (`gpr.schedule` in the YAML; `gpr.enabled:
false` turns it off). `python -m scanner gpr` runs it now (`--dry-run` sends nothing,
`--prebids` lists the conferences in the window).

Each check reads every open event (~520), reads the event page of new and changed
events, of events you were already shown, and of events with an upcoming conference,
saves the raw pages under `data/gpr/html/<date>/` for audit, and keeps one row per
event (`gpr_events`: first/last seen, dropped, shown). Fit = category + NIGP codes +
keywords minus an exclusion list (`gpr.fit`), plus an optional Jev opinion. When GPR
hosts the ITB/RFP file, its close time is compared with GPR's and a difference is
flagged. Packages on Bonfire/BidNet/GA@Works are linked, never logged into.

**Mandatory pre-bid alert:** every open event (except the exclusion list) whose
mandatory conference is today or within the next 3 business days is flagged each
day while it is in the window, with venue, the buyer's comments verbatim, due date and
link. Business days skip weekends and the GA state + federal holidays in
`config/holidays.yaml` (add next year's dates each December). Optional conferences
are listed at a lower tier but never send an email on their own. Nothing new and no
mandatory pre-bid in the window = no email. Alerts go out as one email, one webhook per
item (`gpr.prebid`, `gpr.match`, `gpr.updated`, `gpr.closed`, `notice_id: gpr:<id>`),
and a line in the morning digest. API: `GET /gpr/events`, `/gpr/events/{id}`,
`/gpr/prebids`, `/gpr/status`; `/system` includes the last GPR check.

## Dashboard (Opportunity Command)

A web app served by the same API at **`/app/`** (`/` redirects there). Live:
https://pardo-cloud-lab.taildae460.ts.net:8443/. It installs like an app: on iPhone,
Safari → Share → *Add to Home Screen*; on Android, Chrome menu → *Install app*.
Plain HTML/CSS/JS modules in `scanner/static/` — no build step, no Node.

| Screen | What it answers |
|---|---|
| **Brief** | Is the system healthy, what's new since your last visit, top picks, what's due, what the bots said |
| **Opportunities** | Filter/sort every match; "include not useful" shows why each was rejected |
| **Detail** | Score breakdown, amendment history with field diffs, score history, bot notes, alerts sent, your decision |
| **Pipeline** | Kanban by your latest label (Interested → Bid → Won/Lost, No-bid) |
| **Activity** | Every scan (with errors), alert (sent/failed), decision and bot action, by date range |
| **Bots** | Per-bot activity, notes, rule proposals to accept/reject, tuning (missed / false alarms) |
| **Settings** | Read-only view of the profile and system setup, and where to change each thing |

**Login.** One password for the human user (bots keep their bearer tokens). It's
stored only as a PBKDF2-SHA256 hash (600k iterations) in `SCANNER_DASHBOARD_PASSWORD_HASH`;
the session is an HttpOnly, Secure, SameSite=Strict cookie signed with
`SCANNER_SESSION_SECRET`, valid 30 days. Five wrong passwords in 15 minutes locks
login for that address. Changing the password signs every session out.
If the password hash is missing from `.env`, the API refuses every request (except
`/health`) instead of opening up. A dev copy on the laptop can run open on purpose
with `SCANNER_DEV_OPEN=1`; never set that on the live server.

Set or change the password on the laptop (it asks twice, prints nothing secret):

```bash
cd ~/sam-scanner
python3 -m scanner.auth --write-env .env          # writes/replaces the hash line in .env
docker compose -p sam-scanner up -d --force-recreate api
```

(Or `docker compose -p sam-scanner run --rm api python -m scanner dashboard-password`
prints the line to paste into `.env` yourself. Keep its single quotes.)

**Offline.** The app shell is cached by a service worker; data always comes from the
network. Offline, each screen shows the last data it loaded with an "Offline — showing
data from …" banner.

**Proposals.** Accepting a bot proposal records your decision and shows the exact YAML
edit; it does **not** edit the profile. Apply it by hand in `config/profiles/*.yaml`.

**Readiness auto-close.** Each scan archives from the Readiness queue any bid whose status is
still Bid, Research or Interested (or an alias such as Preparing or Review), whose due date
(yours if you typed one, else SAM's) passed more than 24 hours ago, and that is not marked
submitted. That is the same archive as the button on the Readiness page: the status does not
change, the lead stays in Opportunities, and **Restore** brings it back. Each one is recorded
in the Readiness history as `scanner:auto-close`, with the deadline and status in the reason.
Won, closed and no-deadline bids are never touched. If you restore a bid after its deadline,
it is left alone. If an amendment moves the deadline into the future, a bid that auto-close
archived comes back by itself; one you archived does not. Preview it with
`python -m scanner close-expired --dry-run`; change the 24 hours with `--grace-hours N` or
`SCANNER_AUTO_CLOSE_GRACE_HOURS`; `SCANNER_AUTO_CLOSE=0` turns the per-scan run off.

### Deadlines on your calendar

The scanner can publish every deadline on the notices you marked **Bid** or **Interested**
(offer due, questions cutoff, site visit, orals, amendment acknowledgement, your own dates)
as a calendar feed. On the laptop run `python -m scanner calendar-token`, put the line in
`.env`, restart the api, then copy the address from **Settings → Deadlines calendar** into
Google Calendar (*Other calendars → + → From URL*). The token in the address is the key, so
keep it private; a new token turns the old address off. A moved date moves the event.
Google refreshes subscribed calendars every few hours, so the scanner's own 7-day / 72 h /
24 h / 4 h alerts stay the fast warning.

## For the bots

**Shared bid record:** bots read a one-page brief per bid, add short facts, set
statuses (bots whose lane needs it can move a bid; it counts as Julio's answer) or propose them and subscribe to the changes they care about. See
[docs/bots.md](docs/bots.md).

**Outreach & Quotes.** Each lead page has an *Outreach & Quotes* section: one row per
company or person contacted about the bid (who and role `Installer` / `Supplier` /
`Teaming` / `Buyer`, the ask, a status badge `Sent` / `Waiting` / `Replied` / `Quoted` /
`Blocked` / `No-bid` / `Selected`, quote and terms with flags such as *Competitor risk*
or *Not onboarded*, who has the ball and the follow-up date, overdue in red), a
one-click email trail under each row (time, ↗ outbound / ↙ inbound, one sentence,
Outlook thread id), and one *Waiting on / kill gate* line at the top, e.g. `0/3
supplier quotes in · Blocked: Dell Federal (Not onboarded) · Waiting on Scott's formal
quote · kill gate Tue Dec 15 3:00 PM`. That line, the quotes count, who is blocked
and the next deadline also go into the bid brief (text and JSON), so every bot reads
it. Bots log contacts and emails through the API (docs/bots.md section 5) and changes
send the `outreach.updated` event. A contact's status is not the bid's status: none
of this changes a lead, and there is no delete. Three new tables
(`outreach_contacts`, `outreach_messages`, `outreach_gates`) are created on start;
existing tables are not altered.

**Approvals (Waiting on Julio).** Work a bot has ready that needs Julio's yes (supplier
RFQs, buyer questions, RFI answers, OEM outreach, a bid package, a W-9 reply) is staged
with `POST /actions` and shows on the dashboard's **Approvals** tab, soonest deadline
first, with a count in the menu, a *Staged actions* section on the lead page and a
"waiting on you" badge on the lead's card. Bots create and update items; only Julio
approves, holds or skips (dashboard or owner token). Approving sends nothing: the bot
that owns the item does the send and marks it `completed` with a note. A change to an
approved item, or a SAM amendment after approval, sends it back to Julio. Every change
is an `action_events` row (who, when, status before and after, fields changed) besides
the audit log, and DELETE archives instead of erasing. Bots' file paths show as file
names only: the bots' bid folders are not mounted on the scanner. Two new tables
(`action_items`, `action_events`) are created on start; existing tables are not altered.
API and curl examples: [docs/bots.md section 5d](docs/bots.md#5d-waiting-on-julio-stage-work-that-needs-his-ok).

```bash
# Julio, from a terminal with the owner token: approve item 42
curl -s -X PATCH "$SCANNER_URL/actions/42" -H "Authorization: Bearer $OWNER_TOKEN" \
  -H "Content-Type: application/json" -d '{"status": "approved", "note": "Go ahead"}'
```

**Leads tracked by hand stay visible.** `POST /opportunities/manual` stores a Sources
Sought / RFI, an email or SLED bid, or a vendor-portal posting if it is new (matched by
notice id or solicitation number, like `/opportunities/ingest`), then pins it with a
status (`bid` or `research`) and a note. Pins live in statuses and notes, which scans
never write. The dashboard's Opportunities list and the Brief's research tabs keep any
lead whose status is `bid` or `research`, even when the scorer rates it not useful or
SAM's date has passed (`keep_pinned=true` on `GET /opportunities`). Curl example:
[docs/bots.md](docs/bots.md#pin-a-lead-you-track-by-hand). No database change.

**The four bots.** Each is a `role: bot` account with its own token, kept in its own
variable on the bot box:

| Bot | Token env var on the bot box | Lane |
|---|---|---|
| `bidsculper` | `SCANNER_API_TOKEN` | Scoping/triage: rates and comments on leads, judges fit and bid / no-bid (can set the status) |
| `bid-writer` | `SCANNER_API_TOKEN_BID_WRITER` | Live bids: prepares and tracks bids/proposals for leads Julio approved |
| `board-keeper` | `SCANNER_API_TOKEN_BOARD_KEEPER` | Status logging: logs status and milestones, keeps team tracking in sync |
| `partner-finder` | `SCANNER_API_TOKEN_TEAM` | Capture & relationships: prior awards, incumbents, teaming partners |

Make each account on the scanner box (the token is printed once, stored only as a hash):

```bash
docker compose -p sam-scanner exec api python -m scanner credentials create bidsculper
docker compose -p sam-scanner exec api python -m scanner credentials create bid-writer
docker compose -p sam-scanner exec api python -m scanner credentials create board-keeper
docker compose -p sam-scanner exec api python -m scanner credentials create partner-finder
```

`credentials list`, `credentials create NAME --rotate` (lost token) and
`credentials revoke NAME` manage them. Duties per bot: [docs/BOT_INSTRUCTIONS.md](docs/BOT_INSTRUCTIONS.md#the-four-bots).

**Julio's bots are treated like staff, and everything is logged.** All four can mark a bid
submitted and read submitted bids back, price included (`SCANNER_BOT_SUBMIT_MARKERS`); marking
it sets the status to `bid`, even for a bot outside `SCANNER_BOT_STATUS_SETTERS`. The
dashboard calls them by Julio's names: BidSculper (`bidsculper`), Penny (`board-keeper`),
Geoffrey (`partner-finder`) and Bid Writer (`bid-writer`) (`SCANNER_BOT_DISPLAY_NAMES`).
Every change request, by a bot or by Julio, allowed or refused, gets an `audit_log` row like
AWS CloudTrail (who, what, when, from where, what was sent and returned, and the record before
where the route knows it). Activity, Audit log shows it; `GET /audit-log` is owner only and
nothing in the app edits or deletes it.

**Bots move bids, within their lane.** A bot listed in `SCANNER_BOT_STATUS_SETTERS`
(default `bidsculper,grok-analyst,board-keeper`) can set a lead's status with
`POST /opportunities/{id}/feedback {"label": "bid", "note": "why"}`. It is stored under
the bot's name with `on_behalf_of = julio`, counts as Julio's answer and moves the card
in the Brief. No code, approval or award-history check is required (PR #25 retired the
one-time approval codes; the `status_approvals` table stays as history).
**A bot's rejection waits a day.** A bot's `no_bid`, `not_interested`, `lost` or `not_useful`
is held for `SCANNER_BOT_HOLD_HOURS` (default 24) in the Brief's **Bot decided** tab before
it counts as Julio's answer; until then the notice stays in New. The Brief's **Bots changed**
card lists every status a bot set in the last day with a one-tap **Undo** (`GET /bot-moves`,
`POST /bot-moves/{id}/undo`, Julio only). An undone row stays as history but never counts
again (`feedback.undone_at`/`undone_by`, added on start). Two nullable
`bot_subscriptions` columns, `signing_secret` and `send_bearer`, are created on start.
Any other bot (`bid-writer`, `partner-finder`, an unknown name) gets `403` and proposes
with `status-proposals` instead, so Julio decides.
**Geoffrey can answer Needs the team questions for Julio.** Only a bot in
`SCANNER_BOT_ANSWERERS` (default `geoffrey`, its own credential: `credentials create geoffrey`,
not `partner-finder`) can call `POST /facts/{id}/answer`, after Julio reads the question and
says what to send. The answer is stored with `resolved_by = geoffrey` and
`resolved_on_behalf_of = julio` (a nullable `bid_facts` column added on start), and the audit
log shows "Answered by Geoffrey for Julio". Every other bot gets `403`; Geoffrey still can't
decide proposals, set statuses or edit deadlines.
**Research library.** `GET /research` lists what any bot already found for a notice and for the
same company, office, agency, contract or NAICS on other notices, so bots don't repeat work.
Facts carry the notice version, an optional `subject` and an optional fenced `agency_excerpt`.
Notice facts go stale when the notice is amended; award and partner facts go stale after
`SCANNER_RESEARCH_MAX_AGE_DAYS` (default 30). Three nullable `bid_facts` columns are added on start.

Auth is `Authorization: Bearer <token>`, one token per bot: the per-bot credentials
above (preferred), or `name:token` pairs in `.env` under `SCANNER_API_TOKENS`. The
token name is recorded as the author of everything the bot writes. Every endpoint also accepts the dashboard's session cookie. The full schema is
at `/docs` when started with `serve --docs` (or `SCANNER_PUBLIC_DOCS=1`); it is off on
the public URL.

| Endpoint | Purpose |
|---|---|
| `GET /opportunities?bucket=interested&bucket=maybe&updated_since=…&include_description=true` | What to look at (paginated, newest score first) |
| `POST /opportunities/ingest` | Bot push of a SAM notice id / solicitation number, or a FedConnect, Georgia GPR, or DIBBS lead. Bearer token. Scored with the normal rules and tagged when the text names a TD SYNNEX line-card brand. `201` when new; `200` with `duplicate: true` and the canonical `notice_id` when the notice id or solicitation number (dashes and case ignored) is already stored. The existing lead, its score, and any bid / no-bid are left as they are. `lookup: false` skips SAM.gov. See docs/bots.md |
| `POST /opportunities/erate-470` `{numbers}` | Adds USAC E-Rate Form 470s by number (up to 50), scored with the normal rules. Bots, Julio and admin profiles. A lead already stored is returned unchanged. See docs/bots.md |
| `GET /opportunities/{id}` | Full notice, score reasons, all feedback and annotations, plus `documents` (attachment list: name, type, status, `url`) and `document_check` (null = not read yet) |
| `GET /jev` | Jev test results: notices the rules rejected but Jev rates 60+ (`rescues`), matches Jev rates under 40 (`doubts`), fit vs your labels, cost |
| `GET /opportunities/{id}/documents?max_chars=100000` | The attachments' extracted text (statement of work etc.), newest files first |
| `POST /opportunities/{id}/annotations` `{kind, fit_score, body, data}` | Bot analysis: summary, fit assessment, risks, action items |
| `POST /opportunities/{id}/feedback` `{label, note}` (bots too; optional `julio_said`) | `interested`, `not_interested`, `bid`, `no_bid`, `won`, `lost`. `interested` and `bid` keep a notice on the list: relevance, flooring, geography, capability, short-deadline and Jev filters only flag it (facts such as a passed deadline or an ineligible set-aside still reject) |
| `GET /tuning/{profile}` | Where the labels disagree with the rules: missed good notices and false positives |
| `POST /profiles/{profile}/proposals` `{summary, change, evidence}` | Propose a rule change, e.g. `{"tracks.cloud_it.negative_keywords.training device": 20}` |
| `GET /stats`, `GET /profiles` | Monitoring |
| `GET /health` (public) | Just `{ok, status, last_cycle_at}` — status is `ok`, `degraded` or `down` |
| `GET /system` | Full health: last scans, SAM.gov file/API use, next scan and digest, alerts sent/failed in 24 h, problems in plain English |
| `GET /activity?since=ISO` | Everything since then (default: your last visit, else 24 h): scans, new / amended / dropped matches, alerts, feedback, notes, proposals |
| `GET /runs?job=cycle&status=&since=&until=` | Scan log. Each worker cycle is one `cycle` row with the stats it printed (and the error on failure) |
| `GET /notifications?since=&notice_id=&channel=&status=sent\|failed` | Alerts sent, and failed attempts (still retried next scan) |
| `GET /opportunities?...&set_aside=SDVOSBC&due_within_days=7&sort=deadline&labels=bid` | Extra filters; each item now also carries `label`, `annotation_count` and the latest `fit_score` |
| `GET /proposals?status=pending` / `PATCH /proposals/{id}` `{status, note}` | List proposals with the YAML edit; accept/reject is **human only** (bots get 403) |
| `GET /bots`, `GET /settings` | Per-author activity; read-only setup (no secrets) |
| `GET /opportunities/{id}/awards` | Award history + award intel (USAspending): `intel.incumbent` (candidates with `confidence` HIGH/MEDIUM/LOW + `reason`, or "no incumbent found"), `intel.top_recipients` (SDVOSB/VOSB/small true/false/null), `intel.subcontracting` (incumbents' subs, primes that subcontract + their subs), `intel.recompete_watch`, and `comps` (pricing comps, see below). `status: "not applicable"` for state/local leads. `POST` refreshes now |
| `GET /recompete-watch[?naics=541512]` | Cached federal awards under Pardo's NAICS whose potential end date is 6–18 months out, soonest first, with the notices whose likely incumbent they are. Read-only, no USAspending request |
| `GET /api/recompetes` | Expiring-contract radar (current end date, Georgia + VISN 7). Filters: `office`, `window` (30/60/90/180), `dollar_band`, `min_amount`, `max_amount`, `incumbent`, `td_synnex_direct`, `lane`, `set_aside`, `q`. Summary counts included. Agency text is listed in `untrusted_fields` |
| `GET /api/recompetes/status` | Latest USAspending sync run and how many contracts are stored |
| `POST /api/recompetes/sync` | Pull USAspending now. Optional `days`, `start_date`, `end_date`, `min_amount`, `max_amount`, `dry_run`. **502** with the run record when USAspending cannot be reached. Does not change a lead |
| `GET /api/recompetes/{award_id}` | One stored contract by PIID or USAspending generated id |
| `GET /command-center?needs_limit=25&bids_limit=25&research_limit=10` | One read-only call for a command-center page: Needs the team (pending proposals, open questions), open bids he marked bid (soonest deadline first), newest award/competitor/partner facts and award lookups. Limits capped at 100/100/50. Writes nothing, not even the token's last-used time |
| `GET`/`POST /opportunities/{id}/outreach` | Outreach & Quotes: list contacts (each with its email trail, oldest first), the kill gate and the summary / add a contact `{company, role, status, contact_name?, email?, ask?, quote_price?, net_terms?, flags?, waiting_on?, next_step?, follow_up?}` |
| `GET`/`PATCH /opportunities/{id}/outreach/{contact_id}` | One contact / change any of its fields (send only what changes; `null` clears) |
| `GET`/`POST /opportunities/{id}/outreach/{contact_id}/messages` | Its email trail / log an email `{direction: outbound\|inbound, summary, outlook_thread_id?, sent_at?}` |
| `PUT /opportunities/{id}/outreach/gate` `{kill_gate_at, note}` | Set (null clears) the bid's explicit kill gate |
| `GET /opportunities/{id}/outreach/summary` | The "Waiting on / kill gate" summary: `line`, quotes in / asked, blocked, who has the ball, next deadline (overdue flagged) |
| `POST /subscriptions` `{url, events, kinds, secret?, send_bearer?}` | Targeted webhooks for a bot (docs/bots.md). Signed with `X-Scanner-Signature: t=<unix>,v1=<hex HMAC-SHA256(secret, "<t>." + body)>` (Stripe style) and `X-Hub-Signature-256: sha256=<hex HMAC-SHA256(secret, body)>` (GitHub style; the old `sha256=` value of `X-Scanner-Signature` moved here). Verification: docs/bots.md. `secret` = the endpoint's own (else one is generated and shown once; never listed). `send_bearer` (default off) also sends `Authorization: Bearer <secret>` |

History is kept from now on: `opportunity_versions` stores a notice's content before
each amendment, and `score_history` records every score/bucket change. Older amendments
show as "amended before history was kept".

**Bots never change the rules directly.** They propose; you review and edit the YAML.
This keeps a bad bot from silently hiding opportunities.

**Webhook:** each new or updated `interested`/`maybe` match is POSTed as JSON
(`event`, `score`, `reasons`, `sam_link`, `api_link`, …). To verify it came from the
scanner (this main webhook keeps the plain `sha256=<hex>` format; bot subscriptions
use `t=…,v1=…`, see docs/bots.md):

```python
expected = "sha256=" + hmac.new(SECRET, raw_body, hashlib.sha256).hexdigest()
assert hmac.compare_digest(expected, request.headers["X-Scanner-Signature"])
```

A suggested loop for the bots: on each webhook, read `/opportunities/{id}`, post a
`fit_assessment` annotation, and once a week read `/tuning` and post proposals.

**`newtab.backlog`.** After each SAM scan and each successful GPR check, the scanner looks
at open leads that still have no `fit_assessment` from the analyst bot
(`SCANNER_ANALYST_BOTS`, default `bidsculper,grok-analyst`: notes under the old
name still count). A lead is
open when it is active, its deadline has not passed, and Julio has not rejected
it (`not_interested`, `no_bid`, `lost`, `not_useful`) or marked it won. That
includes `interested` / `maybe` matches and anything he labeled `interested` or
`bid`, SAM and Georgia and hand-entered leads alike. Quiet first-wave E-Rate leads are left
out until someone labels them (`scanner/erate/README.md`). The event is sent when
more than three of those are waiting, or any one of them is due within 10 days:

```json
{"event": "newtab.backlog", "profile_id": "pardo-digital", "unscoped_count": 4,
 "soonest_due": "2026-12-18T17:00:00+00:00", "notice_ids": ["…"]}
```

It uses the same URL, token, and `X-Scanner-Signature` as `opportunity.match`.
While the condition stays true it is sent at most once every two hours. The
last successful send is stored in `webhook_cursors` and cleared when the
backlog drops back under the line. A failed send does not start that wait, and
it does not change any lead. The event only reads opportunities, scores,
feedback, and annotations.

## Monitoring & backups

Three layers, all optional and all shown in the app under **Settings → Monitoring & backups**.

**1. Outside watchdog (the laptop is off / the worker is dead).** The laptop can't email you
that the laptop is off, so after every scan the worker pings `SCANNER_HEARTBEAT_URL`, and an
outside service emails you when the pings stop. A failed scan pings `<url>/fail` with the
error, so you hear about it right away.

1. Make a free account at [healthchecks.io](https://healthchecks.io) and add a check named
   *scanner scans*: period **3 hours** (= `SCANNER_INTERVAL_HOURS`), grace **2 hours**.
2. Add a second check, *scanner backups*: period **1 day**, grace **6 hours**.
3. On the laptop: `./set-secret.sh SCANNER_HEARTBEAT_URL` (paste the first check's ping URL) and
   `./set-secret.sh SCANNER_BACKUP_HEARTBEAT_URL` (the second), then
   `docker compose -p sam-scanner up -d`.

Only the error message is sent, never notice text or secrets. Any service that works by
"ping this URL" (Better Stack, Cronitor, Uptime Kuma) works the same way.

**2. Health checks (running but sick).** After every scan the worker checks for quieter
problems and emails the alert recipients (`notify.email.to`) **once when a problem starts and
once when it's fixed**. It also shows them in the app's status banner and on the first line of the
daily digest:

| Check | Fires when |
|---|---|
| Scans are failing | the last 3 scans failed |
| Alerts are failing to send | 3+ failures on one channel in 24 hours |
| SAM.gov file is stale | no new daily file for 36 hours (usually SAM's side) |
| Attachments / Jev / summaries / SAM API keeps failing | the same step errored 3 scans in a row |
| No new notices | nothing new stored for 3 days (likely a SAM format change) |
| Disk almost full | data disk 85%+ |
| Backups are not running | no good backup for 36 hours (once backups have run) |
| Backups are not reaching S3 | the latest backup is only on the laptop |
| Backup restore test failed | the monthly test restore failed |

**3. Backups.** The `backup` service in `docker-compose.yml` dumps the database every night at
`BACKUP_HOUR` (default 3 AM Eastern, or as soon as the laptop wakes). It checks the dump is
readable, keeps **7 daily, 4 weekly and 6 monthly** copies in `~/sam-scanner/backups/`, copies
each one to S3, and on the 1st of every month restores it into a scratch database and compares
row counts with the live one. Labels, notes, Jev answers, summaries, amendment history and the
alert log can't be re-downloaded from SAM.gov. Back them up.

One-time S3 setup (about 10 minutes, well under $1/month):

1. AWS console → **CloudFormation → Create stack → Upload a template file** →
   `ops/backup-bucket.yaml` → name it `pd-scanner-backups` → create. It makes a private,
   encrypted, versioned bucket where each backup is locked for 30 days, moves to cheaper
   storage after 30 days and is deleted after 400 days. It also makes an IAM user that can
   **only add** backups: it can't list, read or delete them, so a stolen laptop or a bad
   script can't wipe your history.
2. **IAM → Users →** `pd-scanner-backup-uploader-…` **→ Security credentials → Create access
   key** ("Application running outside AWS").
3. On the laptop:
   ```bash
   cd ~/sam-scanner
   ./set-secret.sh BACKUP_S3_BUCKET              # the stack's BucketName output
   ./set-secret.sh BACKUP_AWS_ACCESS_KEY_ID
   ./set-secret.sh BACKUP_AWS_SECRET_ACCESS_KEY
   docker compose -p sam-scanner up -d --build backup
   docker compose -p sam-scanner exec backup backup.sh     # first backup now
   ```
   Settings should show *Last backup: just now · copied to S3*.

Keep a copy of `.env` in your password manager. It is deliberately **not** in the backups:
secrets shouldn't sit next to data.

### Disaster recovery

```bash
cd ~/sam-scanner
ops/restore.sh backups/daily/scanner-YYYYmmdd-HHMM.dump
```

It asks you to type `RESTORE`, stops the app and worker, saves the current database to
`backups/pre-restore-*.dump` (so a wrong pick can be undone), restores, restarts and prints row
counts. From S3 (with your own AWS login, since the laptop's key can't read):
`aws s3 ls s3://<bucket>/scanner/daily/`, then `aws s3 cp s3://<bucket>/scanner/daily/<file> backups/`.

On a **new machine**: clone the repo, restore `.env` from your password manager,
`docker compose -p sam-scanner up -d db`, then run `ops/restore.sh` with the latest dump.

## Deploy and scale path

**Deploying an update to the laptop:** see [AGENTS.md](AGENTS.md#deploy-only-when-julio-asks).
Run `ops/stamp-build.sh` in your git clone first, so **Settings → Running commit** shows
exactly which commit is live.


1. **Now: one small server.** On Lightsail or EC2 (t4g.small, roughly $10–15/mo), run
   `docker compose up -d`. That gives you Postgres, the API and a worker that cycles
   every 3 hours with a 7am digest. Put HTTPS in front before giving the URL to the
   bots.
2. **Growing: AWS serverless.** EventBridge Scheduler runs `python -m scanner run` as
   an ECS Fargate task, with RDS Postgres, SES for email, and the API on App Runner or
   ECS behind an ALB. The code doesn't change, only where it runs. This also makes a
   good piece of AWS past performance for your capability statement.
3. **Later features, in order of value:**
   - an LLM pass over `maybe`/`interested` notices that reads the attachments
     (`resourceLinks`) and extracts scope, bonding, site visits and past-performance
     requirements;
   - award history from USAspending/FPDS (who won similar work, at what price, when
     it recompetes);
   - forecasts and "Sources Sought" tracking to get in early;
   - more profiles for teaming partners.
