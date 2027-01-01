# E-Rate Form 470s (USAC Open Data)

Run `python -m scanner scan-erate` to add open E-Rate Category 2 hardware and
network Form 470s to the board. The worker runs the same check once a day after
8 AM Eastern (`erate_tick` in `scanner/scheduler.py`).

    python -m scanner scan-erate [--funding-year 2027] [--state GA] [--limit N] [--dry-run]

| Module | Job |
| --- | --- |
| `client.py` | GET-only reader for two public USAC datasets: Services Requested (`39tn-hjzv`) and Basic Information (`jp7a-89nd`). |
| `intake.py` | Adds named Form 470s on request (`POST /opportunities/erate-470`, `runs` job `erate-intake`). |
| `filters.py` | Which rows count, and how one Form 470 becomes one lead. The rules are in its docstring. |
| `backfill.py` | The backfill guard: which leads are hidden, tagging, promotion (see below). |
| `runner.py` | Fill-only save, first score, line-card tags, and the `runs` row (job `erate`). |

What gets on the board:

- Funding year 2027 by default (`--funding-year` or `ERATE_FUNDING_YEAR`).
- A certified Form 470 (latest version, see below) whose allowable contract date is today or later
  (Eastern). Forms past that date are never added.
- At least one Category 2 line item for Internal Connections, Managed Internal
  Broadband Services, or Basic Maintenance of Internal Connections, for switches,
  wireless access points or controllers, firewalls, routers, UPS / battery
  backup, caching, antennas and connectors, racks, or cabling.

Each Form 470 is one lead, `erate-470-<application number>`, with source `erate`.
Its line items, RFP document links and the Form 470 PDF link are in the
description and in `raw_json`. Bidding needs a USAC SPIN (Form 498).

A rerun only fills columns that are still blank. It never overwrites a value,
deletes a lead, or changes a label, status, note or existing score. Every field
from USAC is agency text: it is listed in `raw_json.untrusted_fields`.

## Adding forms by number

`POST /opportunities/erate-470` with `{"numbers": ["270008789"]}` adds exact forms a bot
or Julio names (up to 50). It skips the hardware filter, but a form that is not certified
or whose allowable contract date has passed is still refused. A lead we already have is
returned unchanged. USAC gives no time of day, so `raw_json.due_time_verified` is `false`
and the real deadline must come from the RFP. Request, outcomes and a curl example are in
`docs/bots.md`.

## Form versions

USAC lists a form that was never amended with `form_version` "Original" only. Once it is
amended it has both "Original" and "Current" rows. The daily sync and intake both use a
form's Current (or blank) rows when it has any, and its Original rows otherwise
(`filters.latest_rows()`).

The daily sync also:

- picks one Basic Information row per form, the latest version, whatever order USAC sends
  them in (`filters.latest_forms()`);
- leaves out an amended form whose Category 2 hardware lines exist only in the superseded
  Original version (`filters.superseded()`).

Before this fix the sync dropped every never-amended form, so the first run after it goes
live adds many leads at once (on Dec 31, 2026, FY2027 had 8,295 forms with an "Original" row
and 1,784 with a "Current" one, before the other filters). The backfill guard keeps that
catch-up off the board. Forms already on the board, including those added by number, are
matched by notice id and not added again.

## Backfill guard

The catch-up leads are stored but hidden, so they don't flood New, the counts, the alerts or
the digest.

- **Cutover.** The first real sync with this code records the time once in `app_settings`
  (`erate_backfill_cutover`). It never moves. A dry run only reports what it would tag.
- **Tagged:** a lead the sync adds whose form was certified before the cutover (or has no
  certified date) and that the sync before PR 130 would have missed. It gets
  `opportunities.backfill` and `backfill_reason`. Leads already stored and leads added by
  number are never tagged.
- **Never added:** a catch-up form whose contract date or due date is before today (Eastern).
  It counts as skipped.
- **Hidden:** while `backfill` is true and `backfill_promoted_at` is empty. Code that
  lists, counts or alerts on leads uses `backfill.visible_clause()`, `hidden_select()` or
  `hidden_ids()`; a new surface must too.
- **Shown by score:** each sync and each scan sets `backfill_promoted_at` on hidden leads that
  score 55 or more and are due 7 or more days out (Eastern). Such a lead is then an ordinary new
  match: one webhook each, and one email for all of them at the next scan. The rest stay hidden.
  The first wave is quieter, see below.
- **Shown by a label:** when Julio or a bot marks a hidden lead `bid`, `research` or
  `interested`, it shows from then on like any other lead (Pursuing, counts, digest, deadline
  alerts), whatever its score or due date. No `opportunity.match` webhook or instant email is
  sent for it. Any other label, or a proposal nobody accepted yet, leaves it hidden. Every label
  goes through `bidrecord.set_status()`, which calls `backfill.unhide_on_label()` in the same
  transaction. A label set before this existed does not count; set it again. Undoing the label
  does not hide the lead again.
- **Why it was shown:** `backfill_promoted_reason` is `score`, `first_wave_quiet` or
  `labeled <label> by <who>`. It is empty on leads promoted before the column existed.
- **To see them:** Opportunities, E-Rate Backfill tab, or `GET /opportunities?backfill=only`.
  `?include_backfill=1` adds them to a normal list. `GET /system` has the counts
  (`erate_backfill`).

### The first wave

The first wave is every promotion by score within a set time of the cutover. Settings (`.env`,
read when the api and worker start):

| Setting | Default | What it does |
|---|---|---|
| `SCANNER_ERATE_BACKFILL_QUIET_PROMOTE` | `1` (on) | Keeps the first wave quiet. `0`, `false`, `no` or `off` turns that off. |
| `SCANNER_ERATE_BACKFILL_FIRST_WAVE_HOURS` | `24` | How long after the cutover the first wave lasts. `0` means no first wave. |
| `SCANNER_ERATE_BACKFILL_FIRST_WAVE_MIN_SCORE` | `55` | The lowest score shown during the first wave. The 7-day rule still applies. |

With quiet on, first-wave leads go into New, the counts and the daily digest as usual, but:

- **No webhook.** `promote()` records the webhook as handled (`notifications`, status `skipped`)
  in the same transaction. The leads are also left out of `newtab.backlog`, which would start
  the same bot run, until someone labels them.
- **One instant email in total.** The first batch that reaches `notify.run()` is sent as one
  summary. Later batches are only recorded, and appear in New and the digest. The email is
  claimed in `app_settings` (`erate_first_wave_email:<profile>`) and committed before it is
  sent, so a second run or a restart can't send another. A failed send gives the claim back and
  is retried. If the worker dies mid-send, that email may be lost, but never doubled.

With quiet off, first-wave leads alert like any other promotion, still using the minimum score
above. After the window the score is 55 again and promotions alert normally. So with a higher
first-wave score, the leads between 55 and that score are shown, with a webhook each, at the
first run after the window. New forms always alert normally.

## Other notes

`USAC_APP_TOKEN` is optional. A failed run is logged and retried on the next
worker tick, at most 3 times a day.
