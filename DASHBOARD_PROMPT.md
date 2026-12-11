# Build brief: "Pardo Digital — Opportunity Command" dashboard

You are building the human-facing dashboard for an existing, working system. Read this
whole brief before touching code. Everything here was verified against the live system on
2026-11-19. If something you find contradicts this brief, trust what you find, tell Julio,
and adjust — don't guess.

---

## 1. Who it's for and what it must answer

Julio runs **Pardo Digital LLC** (pardodigital.com), an Atlanta-based, SBA-certified
**SDVOSB** (service-disabled veteran-owned small business) with two business lines:
**Cloud & IT delivery** and **commercial flooring coordination**. The scanner finds federal
contract opportunities on SAM.gov that fit him and alerts him and his Grok bots.

Julio opens the dashboard **every morning, often on his phone**, and within 30 seconds he
must be able to answer, without clicking around:

1. **Is the system healthy?** Did every scheduled scan run? Anything fail? When is the next one?
2. **What's new since I last looked?** New matches, amended matches (deadline moved, etc.),
   matches that dropped out (expired / cancelled).
3. **What should I act on today?** Top picks ranked, with deadlines and why they scored.
4. **What got sent?** Which emails and bot webhooks went out, and did any fail?
5. **What did my bots do?** Notes, fit assessments, feedback labels, and proposed rule changes
   from the bots (`bidsculper`, `bid-writer`, `board-keeper`, `partner-finder`).
6. **What's due soon?** Everything I marked "bid" or "interested", sorted by deadline.

Then he can drill into any opportunity, record a decision (interested / not interested /
bid / no-bid / won / lost + note), and review bot proposals.

## 2. Decision: one web dashboard, installable like an app (PWA)

Build it as a **web dashboard served by the existing FastAPI app**, made an installable
**PWA** (Add to Home Screen on iPhone/Android, standalone window on desktop). One codebase
works on phone, laptop and desktop. No app stores, no separate server, no second login
system to keep in sync. It lives at the same public address the bots already use.

**Hard constraints — do not break these:**
- **No build step and no Node.** This Windows PC has no Node, and Windows Application Control
  blocks some compiled binaries. Write plain HTML + CSS + modern JavaScript (ES modules).
  If you truly need a small library, vendor a pinned copy into `scanner/static/vendor/`
  (no CDN at runtime except Google Fonts). Charts: hand-rolled inline SVG is preferred.
- **Python deps must be pure-Python** (no new compiled wheels). Use `hashlib`/`hmac`/`secrets`
  from the standard library for passwords and sessions.
- **Do not change:** the bot tokens in `.env`, the webhook payload format, the scoring rules
  or thresholds in `config/profiles/pardo-digital.yaml`, the scan schedule (Julio will change
  timing later), or anything on port 443 of the laptop (that's his separate `pardo-web` site).
- **Never put secrets in code, in git, in the dashboard bundle, or in chat.** Julio types his
  own password; you never type or see it.

## 3. How the system works today (connect these dots)

### Where things live
| Thing | Where |
|---|---|
| Source code (dev copy) | `C:\Users\julio\Downloads\Pardo digital SDVOSB scan` (this folder, not a git repo) |
| **Live instance** | Linux Mint laptop, Tailscale name **`pardo-cloud-lab`**, folder `~/sam-scanner`, Docker compose project **`sam-scanner`** (services `db` Postgres 16, `api`, `worker`; `restart: unless-stopped`) |
| Public URL | **`https://pardo-cloud-lab.taildae460.ts.net:8443`** → Tailscale Funnel → `127.0.0.1:8000` (the `api` container) |
| Local dev DB | `data/scanner.db` (SQLite, real data from 11/16–11/19) — run locally with `.venv\Scripts\python.exe -m scanner serve` |
| Windows scheduled tasks "SAM Scanner" / "SAM Scanner Digest" | **Disabled on purpose.** Leave them disabled (re-enabling = duplicate alerts). |

SSH from this PC: `ssh julio@pardo-cloud-lab` (Tailscale SSH). The first connection of a
session may print a `login.tailscale.com/a/...` link — give it to Julio to approve, then retry.
Gotcha: `docker compose exec -T ...` inside `ssh host 'bash -s' <<EOF` eats the rest of the
heredoc; run exec commands as separate ssh calls.

**Deploy procedure:** copy changed files to `~/sam-scanner/` (scp or tar), then
`cd ~/sam-scanner && docker compose -p sam-scanner up -d --build api worker`. The `.env` on the
laptop is the source of truth for secrets there (it already has `POSTGRES_PASSWORD`,
`SCANNER_PUBLIC_URL`, SMTP, webhook, SAM key, bot tokens) — edit it in place, never overwrite it
with the Windows copy.

### Pipeline (the `worker`, `scanner/scheduler.py`)
Loop ticks every 5 min. Every `SCANNER_INTERVAL_HOURS` (3) it runs a **cycle**; at
`SCANNER_DIGEST_HOUR` (7) America/New_York it runs a cycle **plus the email digest** (once per
day, recorded in `runs` as job `digest`). A cycle:
1. `ingest_bulk` — HEAD the SAM.gov daily bulk CSV (~200 MB, refreshed ~04:30 UTC); skip if the
   ETag is unchanged, else download and upsert. Logged in `runs` (job `ingest_bulk`, `source_etag`).
2. `ingest_api` — SAM.gov API delta for same-day freshness, capped by a **daily allowance**
   (`SAM_API_DAILY_CALLS`, default 4, spaced ≥6 h apart, shared key with the bots). Logged in
   `runs` (job `ingest_api`, `stats.requests`). Skips return a reason string, not a run row.
   `scanner.ingest.api_budget()` returns `{limit, used, left, last_call}`.
3. `score_all` — scores every notice for every profile (dedupes by solicitation number; newest
   wins, older ones get `rejected_by='duplicate'`). **Not logged in `runs` today.**
4. `notify.run` — webhook to the Grok bot routine for matches with score ≥ `notify.webhook.min_score`
   (55); instant email for `interested` with score ≥ `instant_alert` (55); daily digest of all
   un-digested `interested`+`maybe`. Every send is a row in `notifications`
   (channel `webhook`/`email`/`digest`, status, detail, `notice_version`). Failed sends aren't
   recorded so they retry. **The cycle itself isn't logged in `runs` today.**

### Scoring (`scanner/scoring.py`, profile `config/profiles/pardo-digital.yaml`)
Hard filters first (reject reasons stored in `scores.rejected_by`): `set_aside`, `inactive`,
`notice_type`, `cancelled`, `deadline_passed`, `deadline_too_close`, `not_relevant`, `geography`,
`duplicate`. Then score = best track's relevance (NAICS + PSC + keywords − negatives) + context
(set-aside bonus, notice type, state bonus, −10 tight deadline), clamped 0–100. Every point has
a human-readable reason in `scores.reasons` (JSON list like `"+30 NAICS 238330"`). Buckets:
**interested ≥ 50, maybe ≥ 35**, else not_useful. Tracks: `cloud_it` ("Cloud & IT",
remote OK) and `flooring` ("Commercial Flooring", must be in a target state). Target states:
GA (+10), AL, FL, SC, NC, TN, MS (+5). Set-asides kept: SDVOSBC/SDVOSBS (+20), VSA/VSS (+15),
SBA (+5), SBP (+3).

### Database (`scanner/db.py`, SQLAlchemy Core; SQLite locally, Postgres live)
- `opportunities` — one row per SAM notice (`notice_id` PK), latest content only, `content_hash`,
  `version` (bumped when content changes), `first_seen_at`, `updated_at`, `source` (bulk_csv|api).
- `scores` — unique (notice_id, profile_id): score, bucket, track, resolved_state,
  location_basis (pop|text|office|unknown), reasons JSON, rejected_by, notice_version, scored_at.
- `feedback` — label + note + author (token name). `annotations` — bot analysis (kind, fit_score,
  body, data). `proposals` — bot-proposed profile changes (summary, change JSON of dotted-path →
  value, evidence, status pending|accepted|rejected). `notifications` — every alert sent.
  `runs` — job, started_at, finished_at, status, stats JSON, source_etag.
- All datetimes are UTC; display in **America/New_York**.

### Existing API (`scanner/api.py`) — bearer-token auth via `SCANNER_API_TOKENS`
`GET /health` (public), `GET /opportunities` (filters: profile, bucket[], track, state, min_score,
q, updated_since, open_only, include_description, limit≤500, offset), `GET /opportunities/{id}`
(opportunity + score + feedback + annotations), `POST /opportunities/{id}/feedback`,
`POST /opportunities/{id}/annotations`, `GET /profiles`, `GET /profiles/{id}`,
`POST|GET /profiles/{id}/proposals`, `GET /stats`, `GET /tuning/{profile_id}`. FastAPI docs at `/docs`.
**Bots depend on all of these — keep them backward compatible.**

### Current real data (for sanity checks)
~23k notices with target set-asides; 2 interested (USCG Station Cortez Carpet Removal & LVP,
FL, score 85, due 2026-12-22; Ashe Nursery Floor Repair/Replacement, MS, 73, due 2026-11-23),
7 maybe.

## 4. Backend work (do this first; the UI depends on it)

1. **Make the timeline complete.** Log one `runs` row per worker cycle (job `cycle`) with
   start/finish, status `ok|failed`, and stats `{ingest_bulk, ingest_api, score, notify}` exactly
   as the worker prints them, plus the error text and traceback summary on failure. Also log a
   `cycle` row when run via `python -m scanner run`. This is the backbone of "did every scan run?".
2. **Keep amendment history.** New table `opportunity_versions` (notice_id, version, captured_at,
   snapshot JSON of the hashed fields). In `ingest.upsert`, when the hash changes, store the
   *previous* content before overwriting. The detail page shows "v3 — deadline moved
   Dec 1 → Dec 8, description changed". Also keep score history: new table `score_history`
   (notice_id, profile_id, notice_version, score, bucket, scored_at) appended whenever a score or
   bucket changes.
3. **Human login for Julio** (bots keep their bearer tokens):
   - Password hash in env `SCANNER_DASHBOARD_PASSWORD_HASH` (PBKDF2-SHA256, ≥600k iterations,
     random salt, stored as `pbkdf2_sha256$iters$salt$hash`). Add CLI
     `python -m scanner dashboard-password` that prompts (getpass, twice) and prints the hash line
     only. Julio runs it himself and pastes the line into `.env` (walk him through it, on the
     laptop: `docker compose -p sam-scanner run --rm api python -m scanner dashboard-password`,
     then add the line to `~/sam-scanner/.env`, then restart `api`).
   - `POST /auth/login` → HttpOnly, Secure, SameSite=Strict session cookie (HMAC-signed with a
     secret from env `SCANNER_SESSION_SECRET`, auto-generate one into the laptop `.env` if absent),
     30-day expiry, `POST /auth/logout`, `GET /auth/me`. Rate-limit login (e.g. 5 failures / 15 min
     per IP → 429). Author name for feedback from the dashboard = `julio`.
   - Every API endpoint accepts **either** a valid bearer token **or** a valid session cookie.
     State-changing requests with a cookie require a same-origin check (Origin header) to block CSRF.
4. **New read endpoints** (auth required):
   - `GET /system` — health detail: last successful + last failed `cycle`, last `ingest_bulk` (and
     whether the extract changed), last `ingest_api` + `api_budget()`, digest sent today?,
     next cycle ETA (last cycle start + interval) and next digest time, counts by bucket,
     notifications sent/failed in last 24 h, `status: ok|degraded|down` (down = no successful cycle
     in > 2 × interval; degraded = last cycle failed or any alert failed in 24 h).
   - `GET /activity?since=ISO` (default: Julio's last visit, else 24 h) — everything that happened:
     cycles, new matches (first_seen_at ≥ since and bucket ∈ interested/maybe), amended matches
     (version bumped since), matches that left the list (score history shows bucket dropped, or
     deadline passed), notifications sent/failed, feedback, annotations, proposals. Store
     `last_seen_at` per user when the brief is opened, and expose "since your last visit at …".
   - `GET /runs?job=&limit=` and `GET /notifications?since=&notice_id=&channel=&status=`.
   - Extend `GET /opportunities` (backward compatible): `set_aside`, `due_within_days`,
     `sort=score|deadline|posted|updated`, `labels` (filter by latest feedback label), and include
     each item's latest feedback label and annotation count.
5. **Proposals:** `PATCH /proposals/{id}` with `{status: accepted|rejected, note}` (human session
   only, not bots). Applying an accepted change to the YAML is **out of scope** for this build:
   the UI shows the exact YAML edit to make and marks it "accepted — apply in profile". Say this
   plainly in the UI.
6. **Hardening for the public URL:** `GET /health` returns only `{ok, status, last_cycle_at}`
   publicly (full detail moves to `/system`). Disable `/docs` and `/openapi.json` unless
   `SCANNER_PUBLIC_DOCS=1` (bots don't need them at runtime; keep a local way to see them).
   Add security headers on dashboard responses (CSP allowing self + Google Fonts, no inline
   scripts, `X-Content-Type-Options`, `Referrer-Policy`, `frame-ancestors 'none'`).
7. **Serve the app:** static files from `scanner/static/` at `/app/` (index, JS modules, CSS,
   icons, `manifest.webmanifest`, `sw.js`); `GET /` redirects to `/app/`. Ensure the Dockerfile
   copies `scanner/static`.

## 5. The dashboard (screens)

Navigation: left sidebar on desktop; bottom tab bar on phone. Tabs: **Brief · Opportunities ·
Pipeline · Activity · Bots · Settings**. Top bar always shows the **system status pill**
(green "All systems normal" / amber "Degraded" / red "Scanner down") + "Last scan 23 min ago ·
next 2:41 PM".

1. **Brief (home, the morning view)**
   - Header: "Good morning, Julio" + "Since your last visit (Tue 9:12 PM): …" one-line summary in
     plain English, e.g. "3 scans ran, 1 new strong match, 1 amendment, 2 emails and 2 bot alerts
     sent, nothing failed."
   - KPI tiles: New interested · New maybe · Amended · Due in 7 days · Alerts sent (failed in red).
   - **Top picks**: cards for interested matches, best first — title, agency, state, set-aside
     badge (SDVOSB stands out), track, score ring, "due in 4 days" countdown (red < 7 days),
     top 3 score reasons, latest bot fit assessment if any, quick actions (Interested / Bid / Pass).
   - **What happened overnight**: vertical timeline of cycles (time, ok/failed, "SAM file
     unchanged" / "pulled 1,572 new postings", API calls used), alerts sent, bot actions.
   - **Bots said**: newest annotations and pending proposals count.
   - If status isn't ok: a full-width banner at the very top saying what's wrong and what to do
     (e.g. "No scan for 9 hours — is the laptop on? Check `pardo-cloud-lab` in Tailscale.").
2. **Opportunities** — filterable list (bucket, track, state, set-aside, due window, label,
   search), sortable; table on desktop, cards on phone; "include not_useful" toggle with the
   reject reason shown ("rejected: geography") so Julio can sanity-check misses.
3. **Opportunity detail** — key facts, deadline countdown, place of performance + how it was
   determined (location_basis in plain words), **score breakdown** as a stacked bar / list of
   every reason (+/−), version history with field diffs, score history, full description,
   SAM.gov link, contacts, bot annotations (by bot), feedback history, alert log for this notice,
   and the decision buttons with a note field.
4. **Pipeline** — kanban by latest label: Interested → Bid → Won / Lost, plus No-bid; cards
   ordered by deadline; drag or button to move (writes feedback).
5. **Activity** — full log: cycles (expand for stats/errors), notifications (filter
   failed), feedback/annotations/proposals; date range picker.
6. **Bots** — per-bot activity counts, annotations feed, proposals queue with Accept / Reject
   (+ YAML snippet to apply), and the `/tuning` view (missed good opportunities / false positives).
7. **Settings (read-only)** — profile: states, set-asides, thresholds, tracks with NAICS/PSC/
   keywords; system: schedule, email recipients (masked), webhook configured yes/no + min score,
   SAM API allowance, public URL; "how to change this" notes pointing to the YAML/.env.

Empty states everywhere must explain *why* it's empty ("No interested matches yet — the
scanner checked 23,344 notices; best this week scored 49").

## 6. Look and feel — match pardodigital.com exactly

Extracted from the live site's CSS (dark-only brand; build dark-only):
```css
--background: oklch(16% .018 160);   /* deep green-black page */
--card:       oklch(20% .022 160);   --sidebar: oklch(18% .02 160);
--muted:      oklch(24% .02 160);    --input:   oklch(24% .02 160);
--foreground: oklch(100% 0 0);       --muted-foreground: oklch(78% .01 160);
--primary:    oklch(86% .24 152);    /* signature neon green */
--primary-foreground: oklch(12% .02 160);
--secondary / --accent: oklch(82% .16 160);
--border:     oklch(40% .05 160 / .35);
--destructive: oklch(62% .24 25);
--ring:       oklch(86% .24 152);
--radius:     .25rem;                /* nearly square corners */
--shadow-glow: 0 0 32px oklch(86% .24 152 / .45);
--primary-glow: oklch(86% .24 152 / .55);
--grid-line:  oklch(86% .24 152 / .06);  /* faint grid texture on backgrounds */
--gradient-hero: radial-gradient(ellipse at top, oklch(86% .24 152/.18), transparent 60%),
                 linear-gradient(180deg, oklch(18% .02 160), oklch(14% .018 160));
--chart-1: oklch(64.6% .222 41.116); --chart-2: oklch(60% .118 184.704);
--chart-3: oklch(39.8% .07 227.392); --chart-4: oklch(82.8% .189 84.429);
--chart-5: oklch(76.9% .188 70.08);
```
- **Fonts:** headings in **Bebas Neue** (uppercase display, slight negative tracking); body/UI
  in **Inter** (400/500/600/700/900) — Google Fonts link
  `https://fonts.googleapis.com/css2?family=Bebas+Neue&family=Inter:wght@400;500;600;700;900&display=swap`.
  Micro-labels in **monospace**, uppercase, small (≈11–12px on dashboard), wide letter-spacing
  (0.1em), muted or primary color — like the site's "01 / STAGE" labels. Use tabular numerals for
  scores, counts, dates.
- **Logo:** the site's mark is a square `PD` in Bebas Neue, primary-green background, dark text,
  with the green glow, next to "Pardo Digital" in Bebas Neue. Recreate it in the sidebar and as
  the PWA icon (generate SVG + 192/512 PNG + Apple touch icon + maskable icon).
- Primary buttons: solid neon green with dark text and the glow on hover; secondary buttons:
  outlined green. Cards: `--card` with `--border`, square-ish corners. Use the hero gradient +
  faint grid on the Brief header. Status colors: green = primary, amber = chart-4,
  red = destructive. Set-aside SDVOSB badge in primary green; VA veteran in accent;
  small business in muted.
- Professional, calm, information-dense but scannable. No emoji. Respect
  `prefers-reduced-motion`. WCAG AA contrast, keyboard navigable, visible focus rings (`--ring`).
- Copy is plain English for a business owner, not developer jargon ("SAM.gov file unchanged since
  last scan", not "ETag match").

## 7. PWA details
`manifest.webmanifest` (name "Pardo Digital — Opportunity Command", short_name "PD Scanner",
display standalone, theme/background colors from the palette, icons). Service worker caches the
app shell only; data requests go to the network, and if offline show the last loaded data with a
clear "Offline — showing data from 7:02 AM" banner. iOS: `apple-mobile-web-app-capable` meta and
touch icon. Must work at 375 px wide with no horizontal scroll.

## 8. Done means (verify all of it, report honestly)
1. `pytest` passes, with new tests for: cycle logging, version/score history, login (good/bad
   password, rate limit, cookie flags), cookie-or-bearer auth on every endpoint, `/system` status
   rules, `/activity` contents, proposals PATCH (human-only), public `/health` minimal, `/docs` off.
2. Run locally against `data/scanner.db`; check every screen in the browser at desktop and 375 px
   phone widths; screenshot the Brief.
3. Bots unaffected: an existing bearer token still gets 200 on `/opportunities`; no token → 401.
4. Deploy to the laptop (procedure above), help Julio set his password, and confirm at
   `https://pardo-cloud-lab.taildae460.ts.net:8443/` that: login works; Brief shows real data and
   the latest cycles; a feedback click on a real notice appears in Activity and in the API;
   `/docs` is not public; the `pardo-web` site on port 443 still works.
5. Walk Julio through installing it on his phone (Safari → Share → Add to Home Screen).
6. Update `README.md` (dashboard section, new endpoints, password setup) and the project memory.
7. Final message to Julio: what was built, the URL, what he does each morning, anything not done.
