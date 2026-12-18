# E-Rate Form 470s (USAC Open Data)

Run `python -m scanner scan-erate` to add open E-Rate Category 2 hardware and
network Form 470s to the board. The worker runs the same check once a day after
8 AM Eastern (`erate_tick` in `scanner/scheduler.py`).

    python -m scanner scan-erate [--funding-year 2027] [--state GA] [--limit N] [--dry-run]

| Module | Job |
| --- | --- |
| `client.py` | GET-only reader for two public USAC datasets: Services Requested (`39tn-hjzv`) and Basic Information (`jp7a-89nd`). |
| `filters.py` | Which rows count, and how one Form 470 becomes one lead. The rules are in its docstring. |
| `runner.py` | Fill-only save, first score, line-card tags, and the `runs` row (job `erate`). |

What gets on the board:

- Funding year 2027 by default (`--funding-year` or `ERATE_FUNDING_YEAR`).
- A certified, current Form 470 whose allowable contract date is today or later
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

`USAC_APP_TOKEN` is optional. A failed run is logged and retried on the next
worker tick, at most 3 times a day.
