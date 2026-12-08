# Bring the remaining scans into pd-scanner — spec from Julio (2026-12-02)

You are working in the `juliopardog/pd-scanner` repo (Python, FastAPI, SQLAlchemy, Postgres/SQLite, YAML profiles in `config/profiles/`). I (Julio) currently run several scans outside the app, using scripts on a separate machine. I want the app to own them. This prompt tells you what the app already does, what is missing, and how the external scans work, including the gotchas we hit. Do not rebuild what exists. Never log or commit secrets (SAM key, scanner tokens, webhook secrets, SMTP creds).

## 1. What pd-scanner already does (verified in the repo; do not rebuild)

* Ingest: SAM daily bulk CSV (ETag-gated) plus optional keyed SAM API v2 delta (1 unfiltered query per run, budgeted, ~4 calls/day). Ingest currently only keeps notices whose set-aside is in the profile.
* Scoring: YAML profile (`config/profiles/pardo-digital.yaml`) with two tracks (`cloud_it`, `flooring`), hard filters (`set_aside`, `notice_type`, `deadline_passed`, `deadline_too_close`, `not_relevant`, `geography`, `duplicate`), NAICS/PSC/keyword points, thresholds (interested 50, maybe 35, instant alert 55), `geo.py` text-based location resolution, and optional Jev second opinion (active mode).
* Versions/amendments: Same solicitation under a new notice id merges into one record, `versions` with field diffs, `opportunity.updated` alert labelled `Amendment to <sol#>` on material changes (due date, set-aside, value, location). Description-only edits do not re-alert.
* Attachments: Public SAM resources/download endpoints (no key), text extraction, re-read on amendment, document-based keyword scoring, and negative-keyword flags.
* USAspending awards (`awards.py`): Same-office/same-NAICS history, "possibly current contract", same-NAICS-in-state stats including SDVOSB count.
* Alerts & Health: Email (instant >=55, daily digest), signed webhook, `/system`, `health.py`, health events, heartbeat, backups.
* API & Dashboard: Opportunities, documents, awards, annotations, feedback labels, tuning, proposals, `/activity`, and the full dashboard UI.

## 2. Gaps (what to build), in priority order

### GAP 1 (highest value): Intake of notices the app currently rejects

Today `scoring.py` rejects any notice whose set-aside code is not in `set_asides` ("set-aside none not targeted"), and ingest only keeps set-aside notices. That hides:

1. No-set-aside / unrestricted IT, software, hardware, and supply resells (e.g. DLA/Navy computer buys, Dell servers, Webex, Bitwarden licenses). These are real targets (resell with a distributor quote) even though I compete against large businesses.
2. Sources Sought and Presolicitation notices at any set-aside (capture leads, not bids). The app scores them only if their set-aside is already allowed.
3. Drone/UAS notices (new lane D).
4. Expanded NAICS list.

Spec:

* Add `set_aside: none` (key `NONE`/blank/null) as an allowed value with a small or zero bonus, flagged in `reasons` as "No set-aside: competing with large businesses". Make it track-specific: allow it for a new `resell_supply` track, `drone`, and `cloud_it`. Do NOT allow it for `flooring` by default (configurable).
* Keep rejecting set-aside codes I am not certified for: `8A`, `8AN`, `HZC`, `HZS`, `WOSB`, `WOSBSS`, `EDWOSB`, `EDWOSBSS`, `IEE`, `ISBEE` (and `BICiv`/`VSBCiv`). For Sources Sought / Presolicitation with these codes, do not reject silently: bucket as `capture` with risk `CERTIFICATION` so I can decide if there is a teaming angle. Eligible: `SDVOSBC`, `SDVOSBS`, `VSA`, `VSS` (I am SBA VetCert SDVOSB and VOSB certified, active 2026-11-03, renews 2029-11-03), `SBA`, `SBP`.
* SDVOSB/VOSB set-asides are always kept regardless of NAICS if the work is plausibly in my lanes (never drop on NAICS alone).
* Notice types: keep Solicitation, Combined Synopsis/Solicitation, Presolicitation, Sources Sought. Add a distinct `capture` bucket (or flag) for Sources Sought/Presolicitation so they are shown as "not a bid yet".
* NAICS plan (with lane): `541512` B, `541519` B, `541513` B, `541511` B, `518210` B, `611420` B, `238330` A (flooring), `238320` A (painting), `236220` A*, `238390` A*, `238990` A*, `561210` A*, `334111` C, `423430` C, `423220` C. `A*` means construction/facility NAICS: only keep if flooring is dominant (see below). Lane `A+`: any notice with NAICS starting `23` or PSC starting `Y`/`Z` whose title matches the flooring regex. Deliberately excluded: `238210`, `334310`, `513210`, `611430`.
* Lanes: A = flooring/finishes (on-site, states below), B = IT/software/cloud (remote OK), C = supply/resell (computers, servers, printers, flooring materials, delivery-only), D = drone/UAS.
* Flooring-dominant rule for A*/A+ notices: title matches `\b(floor|flooring|carpet|lvp|lvt|vinyl plank|vct|resilient|terrazzo|epoxy floor|tile)\b`, OR description has >=3 such matches AND title does not match `renovat|construct|expand|matoc|macc|joc|job order|design[- ]build|hvac|roof`. Otherwise reject as `not_flooring`.
* Geography:
  * Flooring (on-site): GA, AL, FL, SC, NC, TN, MS only.
  * IT/software (lane B): remote OK. Allow outside target states when title/description matches `\b(remote|remotely|virtual|telework|off-site|offsite|cloud|saas|software|license|subscription)\b`, or when no place of performance is stated. Keep existing `remote_it_pass` Jev behaviour.
  * Supply (lane C): allowed anywhere when title indicates delivery-only goods (laptop, computer, desktop, monitor, workstation, tablet, server, printer, equipment, hardware, supplies, brand name, carpet, flooring, floor covering, tile, vinyl).
  * Drone (lane D): any East Coast state (ME, NH, VT, MA, RI, CT, NY, NJ, PA, DE, MD, DC, VA, WV, NC, SC, GA, FL) or no stated place; any NAICS. Title regex `\b(drones?|uas|suas|uav|unmanned aircraft|unmanned aerial|counter-uas|c-uas)\b`.
  * Reject overseas places of performance (country not US/USA).
  * Place-of-performance fallback when blank: infer state from description text (state names, `, GA 30303` patterns), then ZIP3 ranges (300–319 & 398–399 GA, 290–299 SC, 320–349 FL, 370–385 TN, 350–369 AL), then contracting office state as LOW confidence. Extend `geo.py` and record the basis ("inferred from description", "contracting office, verify").
* Never auto-NO-BID IT, software, or hardware resells. For lanes B/C, hard-fail only on certification mismatch, expired deadline, overseas, or clearance. Everything else is `maybe`/review with the risk flags in Gap 4. Unknown value is not a reason to drop.
* Do not auto-reject capture notices for being "too large"; flag `SIZE` instead.
* Title signals to flag for review (not reject): `gwac|on-ramp|enterprise|consolidated|recompete|idiq|indefinite delivery` (large vehicle), roman-numeral follow-ons (`II`, `III`, `IV`, `VI`...) (incumbent-held vehicle), `call for solutions|commercial solutions opening|cso|other transaction|ota|prototype` (special program, not a FAR quote).
* Out-of-capability title patterns (reject for solicitations, flag for capture): HVAC/mechanical, major electrical (switchgear, transformer, generator, high/medium voltage), plumbing/fire sprinkler/sewer, roofing/paving/runway/bridge/dredging/earthwork, security clearance (TS/SCI, secret clearance), MATOC/SATOC/MACC/design-build/JOC/multiple-award vehicles, whole-building/new construction/renovate building.

### GAP 2: Keyless SAM amendment/cancellation watcher with an UNKNOWN state

The app detects amendments only when a changed notice shows up in the CSV/API. It cannot see cancellations, attachment changes, or full version chains on tracked notices, and it has no "could not check" state. Run this daily for every active tracked record (labelled `interested`/`bid`, or score above threshold, not past deadline by more than 1 day).

Endpoints (no key, no quota; send `Accept: application/hal+json, application/json`; pace >= 1s per call; retry up to 3 times):

* Detail: `GET https://sam.gov/api/prod/opps/v2/opportunities/{noticeId}` -> `data2.title`, `data2.type`, `data2.solicitationNumber`, `data2.solicitation.setAside`, `data2.solicitation.deadlines.response` (ISO with offset) + `.responseTz`, `data2.pointOfContact[]`, `data2.placeOfPerformance`, `description[].body` (HTML).
* History: `GET .../v2/opportunities/{noticeId}/history` -> `history[]` with `index`, `opportunityId`, `requestType` (`submit`/`modify`), `postedDate` (UTC, suffix `+00` with no minutes: normalize to `+00:00` before parsing), `latest` (`"1"` = current), `cancelNotice`, `deleted`, `archiveNotice`, `parentOpportunityId`.
* Resources: `GET .../v3/opportunities/{noticeId}/resources` -> `_embedded.opportunityAttachmentList[].attachments[]` with `resourceId`, `name`, `type`, `size`, `postedDate`, `accessLevel`, `deletedFlag`, `attachmentOrder`.
* Download: `GET .../v3/opportunities/resources/files/{resourceId}/download` (redirects to S3).

Rules:

* Current notice = the `latest="1"` version with the HIGHEST `index` (history can contain multiple chains, e.g. an old presolicitation chain and the current solicitation chain both flagged `latest`).
* Versions are not amendments. A SAM `modify` can be a minor typo fix. Official amendment numbers come from attachment names / title (e.g. `... 0001.docx`, "Amendment 0002"); if none is visible, count `modify` versions, mark "verify", and never overwrite a manually set number.
* Store a per-notice snapshot: latest id, version ids, response deadline + tz, title, set-aside, SHA-256 of description, attachments keyed by `resourceId` (never by list position), links, cancelled flag.
* Diff on every run: new version, response deadline changed (compare as instants, not strings), set-aside changed, title changed, description changed, new attachment, attachment size changed, attachment removed, new link, notice cancelled.
* If diffs exist, fetch new attachments, re-run extraction, and raise "RE-VALIDATION REQUIRED" (email + webhook `opportunity.updated`, `alert_label: "Amendment to <sol#>"` plus diff list) for records labelled `interested`/`bid` or later; log only for lower stages.
* Preserve manual values: if I edited due date, amendment count, or labels by hand, report the SAM change without overwriting my value.
* Gotcha: keyless history sometimes 404s or fails (seen repeatedly on `20150PR270000020` and `36C10B27Q0056`). Set `amendment_status = UNKNOWN`, show a warning ("SAM history unavailable, amendment state UNKNOWN, not 'no change'"), keep retrying on later runs, and surface the UNKNOWN count in `/system`. Same for failed resources calls. Never report "no change" on a failed check.
* When a SAM response deadline has a date with no time/zone, assume 11:59 PM ET, mark confidence LOW, and say so.
* Track keyless call counts by kind (`detail`/`history`/`resources`/`download`) and failures per run.

### GAP 3: Georgia Procurement Registry (GPR) daily check (state, USG, city, county, school districts)

Add a `gpr` source running weekdays around 7:40 AM ET. No login, no API key.

Endpoints:

* Listing (DataTables server-side JSON): first `GET https://ssl.doas.state.ga.us/gpr/` with a cookie jar and normal browser User-Agent (session cookie is required), then `POST https://ssl.doas.state.ga.us/gpr/eventSearch` with headers `X-Requested-With: XMLHttpRequest`, `Referer: https://ssl.doas.state.ga.us/gpr/`, `Content-Type: application/x-www-form-urlencoded; charset=UTF-8`. Form fields: `draw=1`, `start=<offset>`, `length=100`, `responseType=ALL`, `eventStatus=OPEN`, `eventIdTitle=`, `govType=ALL`, `govEntity=`, `catType=ALL`, `eventProcessType=ALL`, `dateRangeType=`, `rangeStartDate=`, `rangeEndDate=`, `isReset=false`, `persisted=false`, `refreshSearchData=true` on page 1 and `false` after, `order[0][column]=5`, `order[0][dir]=asc`, `search[value]=`, `search[regex]=false`, and DataTables `columns[i][data|name|searchable|orderable|search][value|regex]` for `i=0..7` with data names `"", esourceNumber, title, agencyName, postingDate, closingDate, "", status` (`searchable=true`; `orderable=false` for columns 0, 6, 7). Page with `start += 100` until `start >= recordsTotal` (~520–550 open events). Response fields: `esourceNumber`, `sourceId` / `eSourceId` (`gpr20` for most local events, `jag` for state/USG via Team Georgia Marketplace), `title`, `agencyCode`, `agencyName`, `postingDate`, `postingDateStr`, `closingDate`, `closingDateStr` (e.g. `"Dec 01, 2026 @ 08:00 AM"`, Eastern), `closingDateSort` (epoch ms), `endingIn`, `status`, `governmentType` (`state`, `county`, `city`, `K-12`, `other`), `bidProcessType`, `soleSource`, `electronicBid`.
* Detail page: `GET https://ssl.doas.state.ga.us/gpr/eventDetails?eSourceNumber={esourceNumber}&sourceSystemType={sourceId}` using the same cookie session. Required for new and tracked events because the listing JSON lacks descriptions, conferences, attachments, and buyers. Parse server-rendered HTML with BeautifulSoup: `[data-header]` fields ("Category Type", "Event Type", "Purchase Type", "Government Type", "Conference Attendance", "Conference Date/Time", "Location", "Street", "City", "State", "Zip Code", "Agency Site", "Event Status"); description in `#pane-eventDetails` (between "Description" and "NIGP Codes"/"Buyer"); NIGP table `#nigp`; attachments via `a[href*='downloadAttachment']`; conference comments in `#pane-Offerors` under "Comments"; buyer from "Buyer Contact:"; external portal links (Bonfire/Euna, BidNet, GA@Works). Pace requests at ~0.25s. Gotcha: detail pages fail or return empty without the cookie-seeded session; save raw HTML for audit.
* Display URL: `https://ssl.doas.state.ga.us/gpr/eventDetails?eSourceNumber=<id>&sourceSystemType=<gpr20|jag>`.

Dedup, fit filter & pre-bid alerts:

* Store daily open-event snapshots keyed by `esourceNumber` (`first_seen`, `last_seen`, `last_payload_hash`). Track `new` (in today, not yesterday), `dropped` (closed since yesterday—report any closed event previously surfaced), and a `surfaced` set so each new event is shown once. Re-fetch still-open surfaced events daily to catch conference/due-date/attachment changes.
* Fit filter: target flooring/floor coverings, painting, facilities/finishes, IT/software, web development, hardware/computers, AV, structured cabling, and telecom using `Category Type`, NIGP codes (e.g. `91577`/`91576` telephone, `92005`/`92007`/`92045` software/hosting, `90927` building construction), title/description keywords, and a Jev/LLM pass. Keep an explicit negative/exclusion list (e.g. electrical-contractor lighting, chiller/metal-building design-build, land clearing, CDBG grant admin, cooperative purchasing for HVAC/vehicles/seating).
* Known gotchas: (a) GPR close time can disagree with the RFP PDF (e.g. GPR 8:00 AM ET vs PDF 1:00 PM ET)—show both and flag the discrepancy. (b) Many packages live on Bonfire/Euna with no GPR attachments; capture the portal URL, never register or log in.
* 3-business-day mandatory pre-bid alert: For every open event with `Conference Attendance = Mandatory`, parse `Conference Date/Time` (Eastern) and flag when it falls today or within the next 3 business days (Mon–Fri excluding configurable GA state + federal observed holidays; seed 2026–2027 including the day after Thanksgiving, `2026-11-27` and `2027-11-26`). Include venue/address, verbatim conference comments, due date, and link. Re-flag daily while inside the window; flag optional conferences at a lower tier. Stay silent when there is nothing new and no mandatory pre-bid in the window. Apply the same 3-business-day alert to SAM notices once Gap 4 extracts site-visit dates.

### GAP 4: Solicitation-document gate (structured risk extraction)

Run a rule-based "quick gate" on SAM description + already-extracted attachment text (`documents.py`, do not re-download) and store structured fields on the notice (shown on Detail and in webhook payloads):

* Site visit / pre-bid: scan for `site visit|site-visit|pre-?bid|pre-?proposal|pre-?quote|walk[- ]?through|site inspection`. Classify per sentence: optional (`not mandatory|non-mandatory|no site visit|optional|encouraged|will not be (a|held|conducted)|is not a requirement`) overrides mandatory (`mandatory|is required|must attend|attendance (is )?(required|mandatory)|required to attend`); neutral sentences borrow the next sentence's class. Pull nearest date (forward 260 chars, else backward 160 chars). Outcomes: none / unknown (no text read) / mandatory + date / optional / `CONFLICT` (mixed mandatory + optional -> human read) / multiple dates / `SITE_VISIT_MISSED` (mandatory + single past date).
* Questions deadline: extract date from "questions ... due|deadline|no later than|by <date>".
* Stated value/magnitude: extract `$` ranges near `magnitude|estimated (price|value|cost)|range` (ignore < $1,000). Flags: >= $1M on a bid = `TOO_LARGE`, > $150K = `SIZE`, < $5K = `SMALL`.
* Davis-Bacon & SCA: explicit "does not apply / not applicable / not subject to" wins over clause references (`52.222-6`, `GA20xxxxxx`); both yes and no = `AMBIGUOUS`. Also detect Service Contract Act / wage determinations.
* Other flags: bonding (`performance and payment bond|payment bond|bid bond|bid guarantee`), past-performance/minimum experience, limitations on subcontracting (`52.219-14`), VAAR 852.219-75/-76 signed certification due with offer (bare clause number is enough; REVIEW), licensing, IDIQ/BPA minimums.
* Multi-trade / whole-building detector (construction/facility notices only: NAICS `23*`, PSC `Y*`/`Z*`, or lane A): count non-finish core trades (foundation/concrete, structural steel/framing, envelope/roofing, HVAC/mechanical, electrical/lighting, plumbing, fire protection, sitework/civil, security/low-voltage, vertical transport). Count a trade if in title/SAM description, or >=3 times in docs (avoids flooring SOW boilerplate). Exclude demo, abatement, painting, drywall, flooring. Hit = (`>=4` trades AND (`>=10,000 SF` OR new-building language)) OR `>=6` trades. Hit on solicitation = `TOO_MANY_TRADES` fail; hit on Sources Sought/Presolicitation = `REVIEW` + "flooring-sub teaming lead"; 3+ trades without hit = `MULTI_TRADE` review.
* Gate result: `PASS` / `REVIEW` / `FAIL`, reason codes, plain-English notes, `confidence` (`MEDIUM` if text read, `LOW` if metadata-only, `HIGH` for official set-aside/deadline fails). Capture notices are never `FAIL`, only `REVIEW`. Short deadlines: <2 days on a bid = `DEADLINE` fail, <7 days = flag. Use Jev as second opinion where regex is ambiguous.

### GAP 5: Contract value scoping ladder (never fabricate a number)

Reuse `awards.py` and add `est_value_low`, `est_value_high`, `est_value_basis`, `est_value_confidence` using this ladder (stop at first match):

1. Stated magnitude in notice/attachments -> `HIGH`.
2. Linked predecessor awards -> `min..max`, `MEDIUM`.
3. Same office (6-char office code / sol prefix) + same PSC in last 5 years (`>=3` awards) -> `p25..p75`, `MEDIUM` if `>=8` awards else `LOW`.
4. Same sub-agency + PSC (`>=5` awards) -> `p25..p75`, `LOW`, labelled "agency-wide proxy, not this office".
5. Otherwise store `unknown` with what is needed ("IGCE/magnitude from CO or attachments" for capture; "quantities/line items or vendor quote" for bids).

* Never invent a range. If historical awards span wildly (e.g. $152 to $4.5M), show as "history, not an estimate" and keep value `unknown`. Round displayed estimates: >=$1M to $100K, >=$100K to $10K, >=$10K to $1K, else $100.
* For resells, store a cash-to-front note ("unknown until distributor pricing") rather than guessing.

### GAP 6: SAM API key hygiene and scan-health visibility

* Personal SAM keys without an entity role get 10 requests/day (resets 00:00 UTC). Keep budgeted broad queries (<=2/run, no NAICS filter, `ptype` `o/k/p/r`, `limit=1000`, filter locally, `postedFrom=today`). Count calls locally, persist `blocked_until` from 429 responses, and halt keyed calls for the rest of the UTC day on 401/403 unless a retry flag is passed.
* Surface in `/system` and the Brief: key set/not set, calls used today of cap, key status (`ok`/`invalid`/`throttled until X`), and an explicit warning when skipped ("SCAN INCOMPLETE: same-day keyed search skipped — key not set; postings arrive with next CSV").
* Also report keyless call counts & failures by kind, count of notices with `amendment_status = UNKNOWN`, CSV date/size/newest posting date, rows kept by lane, and screened-out tallies by reason (`EXPIRED`, `TYPE`, `OLD_OR_SHORT`, `NO_DEADLINE`, `NOT_FLOORING`, `GEOGRAPHY`).
* CSV gotchas: the CSV has one row per notice version (dedupe via SAM history `latest`/highest `index`), includes expired notices (enforce deadlines locally), and awarded notices keep their original type (verify current type).

### GAP 7 (nice to have, after the above): Deadline ladder

Track per-notice deadlines (`DUE`, `QUESTIONS`, `SITE_VISIT`, `AMENDMENT_ACK`, `ORAL`, `OTHER`) and alert at 7 days, 72 hours, 24 hours, and 4 hours for `bid`-labelled notices. Supersede old dates on change while keeping history.

## 3. Out of scope (do not build now)

Partner/teaming capture tables (recompete watch, competitor tables, forecast sites, sub-target lists), auto-submitting, emailing buyers, portal registration, or logging into SAM/GPR/Bonfire.

## 4. Implementation constraints

* Must work on both SQLite and Postgres 16 (follow existing `db.py` migration style); keep CI green and add unit tests with recorded fixtures (GPR listing JSON, GPR detail HTML with mandatory conference, SAM history with two chains, SAM history 404, document with conflicting site-visit wording).
* Put all new rules/config in YAML (no-set-aside tracks, NAICS/lanes, states, holiday table, GPR schedule/toggle, keyword/NIGP lists, thresholds) and extend `check-profile` to validate them.
* Preserve existing alert semantics (first threshold crossing alerts once; description-only edits don't re-alert; keep `notice_id` stable in webhooks and include `alert_label`).
* Never overwrite labels authored by `julio`.
* Never log, print, or commit secrets.

## 5. Suggested phases (ship one at a time)

1. Intake widening (Gap 1): no-set-aside tracks, capture bucket, NAICS/lanes/geography, drone track, review flags instead of auto-no-bid for resells, `check-profile`, tests, and a backfill count against the latest CSV.
2. Scan health & key hygiene (Gap 6).
3. Keyless amendment watcher with UNKNOWN state (Gap 2).
4. Document gate + site-visit extraction/alerts (Gap 4).
5. GPR source + 3-business-day mandatory pre-bid alerts (Gap 3).
6. Value scoping ladder (Gap 5).
7. Deadline ladder (Gap 7).
