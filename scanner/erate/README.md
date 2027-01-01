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
and 1,784 with a "Current" one, before the other filters). Forms already on the board,
including those added by number, are matched by notice id and not added again.

## Other notes

`USAC_APP_TOKEN` is optional. A failed run is logged and retried on the next
worker tick, at most 3 times a day.
