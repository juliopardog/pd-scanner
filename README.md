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
- **Tracks** within a profile: business lines (`cloud_it`, `flooring`) with their
  own NAICS, PSC, keywords and remote rules. A notice is scored against every track
  and the best one wins.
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

Commands: `init`, `ingest [--force] [--file PATH] [--api]`, `score [--rescore]`,
`notify [--digest] [--dry-run]`, `run [--api] [--digest]`, `top`, `explain`,
`serve [--docs]`, `dashboard-password [--write-env FILE]`.
Run the tests with `.\.venv\Scripts\python.exe -m pytest tests`.

## Scoring (what "useful" means)

Hard filters reject first, and the rule name is recorded in `rejected_by`:
`set_aside`, `notice_type`, `deadline_passed`, `deadline_too_close`,
`not_relevant` (track relevance below `min_relevance`), `geography`, `duplicate`.

Score = **relevance** (NAICS + PSC + keywords, title counts 2×, minus negatives) +
**context** (set-aside bonus + notice type + state bonus − tight deadline), clamped
to 0–100. Notices scoring 50 or more are `interested`, 35 or more are `maybe`, and an
instant alert (email + bot webhook) goes out at 55 or more. All of this is in the YAML.

**Attachment text** (`documents:` in the YAML) counts more cautiously than the
description, because contract boilerplate mentions "website", "network" or "floor"
everywhere: a keyword must appear at least 3 times in the files, earns half its points,
and all document points together max out at 15. Negative keywords found only in the
files are shown as a flag (`⚑ 'top secret' mentioned in documents (29x)`) and subtract
nothing; set `negative_weight` above 0 to change that.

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

## For the bots

Auth is `Authorization: Bearer <token>`, with one token per bot set in `.env` under
`SCANNER_API_TOKENS`. The token name is recorded as the author of everything the bot
writes. Every endpoint also accepts the dashboard's session cookie. The full schema is
at `/docs` when started with `serve --docs` (or `SCANNER_PUBLIC_DOCS=1`); it is off on
the public URL.

| Endpoint | Purpose |
|---|---|
| `GET /opportunities?bucket=interested&bucket=maybe&updated_since=…&include_description=true` | What to look at (paginated, newest score first) |
| `GET /opportunities/{id}` | Full notice, score reasons, all feedback and annotations, plus `documents` (attachment list: name, type, status, `url`) and `document_check` (null = not read yet) |
| `GET /jev` | Jev test results: notices the rules rejected but Jev rates 60+ (`rescues`), matches Jev rates under 40 (`doubts`), fit vs your labels, cost |
| `GET /opportunities/{id}/documents?max_chars=100000` | The attachments' extracted text (statement of work etc.), newest files first |
| `POST /opportunities/{id}/annotations` `{kind, fit_score, body, data}` | Bot analysis: summary, fit assessment, risks, action items |
| `POST /opportunities/{id}/feedback` `{label, note}` | `interested`, `not_interested`, `bid`, `no_bid`, `won`, `lost` |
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

History is kept from now on: `opportunity_versions` stores a notice's content before
each amendment, and `score_history` records every score/bucket change. Older amendments
show as "amended before history was kept".

**Bots never change the rules directly.** They propose; you review and edit the YAML.
This keeps a bad bot from silently hiding opportunities.

**Webhook:** each new or updated `interested`/`maybe` match is POSTed as JSON
(`event`, `score`, `reasons`, `sam_link`, `api_link`, …). To verify it came from the
scanner:

```python
expected = "sha256=" + hmac.new(SECRET, raw_body, hashlib.sha256).hexdigest()
assert hmac.compare_digest(expected, request.headers["X-Scanner-Signature"])
```

A suggested loop for the bots: on each webhook, read `/opportunities/{id}`, post a
`fit_assessment` annotation, and once a week read `/tuning` and post proposals.

## Deploy and scale path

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
