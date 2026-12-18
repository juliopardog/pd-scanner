#!/usr/bin/env python3
"""One-time parser: TD SYNNEX Public Sector line-card PDF -> config/td_synnex_linecard.json.

This is a developer tool, not part of the running scanner. It needs PyMuPDF
(``pip install pymupdf``), which is deliberately NOT in requirements.txt: the
scanner only ever reads the committed JSON with the standard library.

How the March 2026 PDF is laid out (verified by inspecting all 6 pages):

* Every vendor name is a 6.0 pt ArialMT span. Headers, the legend, the
  copyright footer, the "07/2025" / "03/26" stamps and page numbers all use the
  TWKEverett fonts, so filtering on the font drops all layout text.
* Four columns per page (x0 near 45, 177, 309, 440).
* Text colour gives the channel:
    #005758 -> td_synnex  (TD SYNNEX Technology Vendors)
    #923a7f -> dlt        (DLT Solutions Technology Vendors)
    #08bed5 -> shared     (Shared TD SYNNEX and DLT Solutions Technology Vendors)
* A long name wraps onto a second line in the same column. Rows are normally
  about 10.8 pt apart; a wrapped continuation sits closer (dy < 10.5 pt), so
  lines closer than that are merged into the entry above.

Usage:
    python3 ops/parse_td_synnex_linecard.py PDF [--out config/td_synnex_linecard.json]

The ``non_linecard_gaps`` block is carried over from the existing JSON file if
there is one, so re-running the parser on a new PDF keeps the curated gaps.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

CHANNELS = {
    "#005758": "td_synnex",
    "#923a7f": "dlt",
    "#08bed5": "shared",
}
CHANNEL_LABELS = {
    "td_synnex": "TD SYNNEX Technology Vendors",
    "dlt": "DLT Solutions Technology Vendors",
    "shared": "Shared TD SYNNEX and DLT Solutions Technology Vendors",
}
COLUMN_X0 = (45.0, 177.0, 309.0, 440.0)
WRAP_DY = 10.5

# OEMs Pardo is asked for that are NOT on the line card. Kept by hand; a re-run
# of this script keeps whatever list is already in the JSON file.
#   aliases          matched as whole words in any letter case
#   context_aliases  matched only when Capitalized or UPPER CASE and a product
#                    word or model number is within two words (so "zebra
#                    mussel" or a person named Bogen does not count)
#   context_words    extra product words for this OEM (added to the built-in list)
#   deny_words       never count a context match next to these words
DEFAULT_GAPS = [
    {
        "key": "zebra",
        "name": "Zebra Technologies",
        "aliases": ["Zebra Technologies"],
        "context_aliases": ["Zebra"],
        "context_words": ["label", "labels", "barcode", "bar code", "printer", "printers", "scanner",
                          "scanners", "rfid", "handheld", "handhelds", "ribbon", "ribbons", "thermal",
                          "wristband", "wristbands", "kiosk", "mobile computer", "mobile computers"],
        "deny_words": ["mussel", "mussels", "fish", "danio", "finch", "crossing", "crossings", "stripe",
                       "stripes", "striped", "zoo", "animal", "animals", "pattern", "fabric", "print"],
        "note": ("Zebra Technologies is not on the TD SYNNEX March 2026 line card. Zebra printers, "
                 "scanners and barcode gear need another distributor or a Zebra partner quote."),
    },
    {
        "key": "bogen",
        "name": "Bogen Communications",
        "aliases": ["Bogen Communications"],
        "context_aliases": ["Bogen"],
        "context_words": ["paging", "intercom", "intercoms", "amplifier", "amplifiers", "speaker",
                          "speakers", "pa", "public address", "mass notification", "zone", "zones",
                          "horn", "horns", "bell", "bells", "clock", "clocks"],
        "deny_words": [],
        "note": ("Bogen Communications is not on the TD SYNNEX March 2026 line card. Bogen paging and "
                 "intercom equipment needs another distributor or a Bogen dealer quote."),
    },
]


def _column(x0: float) -> int:
    return min(range(len(COLUMN_X0)), key=lambda i: abs(COLUMN_X0[i] - x0))


def _clean(text: str) -> str:
    text = text.replace("\u2019", "'").replace("\u2018", "'")
    return re.sub(r"\s+", " ", text).strip()


# Layout artefacts that ride along with a name in the PDF. "W-9" is a tax-form
# marker printed after one vendor ("CORDANCE OPERATIONS DBA LABSTATS W-9"); it
# is not part of the company name.
_TRAILING_JUNK = re.compile(r"\s+W-9$")


def _finish(name: str) -> str:
    return _TRAILING_JUNK.sub("", _clean(name)).rstrip(" ,")


def parse(pdf_path: str) -> tuple[list[dict], list[tuple[str, str]]]:
    import pymupdf  # dev-only dependency

    doc = pymupdf.open(pdf_path)
    vendors: list[dict] = []
    merges: list[tuple[str, str]] = []
    for page in doc:
        rows: list[tuple[int, float, float, str, str]] = []
        for block in page.get_text("dict")["blocks"]:
            for line in block.get("lines", []):
                spans = [
                    s for s in line["spans"]
                    if s["font"] == "ArialMT" and round(s["size"], 1) == 6.0
                    and _clean(s["text"])
                ]
                if not spans:
                    continue
                color = "#%06x" % spans[0]["color"]
                channel = CHANNELS.get(color)
                if channel is None:
                    raise SystemExit(f"unknown vendor colour {color} on page {page.number + 1}")
                text = _clean(" ".join(s["text"] for s in spans))
                x0 = min(s["bbox"][0] for s in spans)
                y0 = min(s["bbox"][1] for s in spans)
                rows.append((_column(x0), y0, x0, text, channel))
        rows.sort(key=lambda r: (r[0], r[1]))
        prev = None
        for col, y0, _x0, text, channel in rows:
            if (prev is not None and prev["_col"] == col
                    and 0 < y0 - prev["_y"] < WRAP_DY):
                merges.append((prev["name"], text))
                prev["name"] = _clean(prev["name"] + " " + text)
                prev["_y"] = y0
                continue
            prev = {"name": text, "channel": channel, "_col": col, "_y": y0}
            vendors.append(prev)
    out = []
    seen = set()
    for v in vendors:
        key = (_finish(v["name"]).upper(), v["channel"])
        if key in seen:
            continue
        seen.add(key)
        out.append({"name": _finish(v["name"]), "channel": v["channel"]})
    out.sort(key=lambda v: (v["name"].upper(), v["channel"]))
    return out, merges


def dumps(data: dict) -> str:
    """JSON with one vendor per line, so a new line card reads well as a diff."""
    head = json.dumps(data["metadata"], indent=2, ensure_ascii=False).replace("\n", "\n  ")
    gaps = json.dumps(data["non_linecard_gaps"], indent=2, ensure_ascii=False).replace("\n", "\n  ")
    rows = ",\n".join("    " + json.dumps(v, ensure_ascii=False) for v in data["vendors"])
    return ("{\n"
            f'  "metadata": {head},\n'
            f'  "vendors": [\n{rows}\n  ],\n'
            f'  "non_linecard_gaps": {gaps}\n'
            "}\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("pdf")
    ap.add_argument("--out", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "config", "td_synnex_linecard.json"))
    ap.add_argument("--effective-date", default="2026-03")
    args = ap.parse_args(argv)

    vendors, merges = parse(args.pdf)
    gaps = DEFAULT_GAPS
    if os.path.exists(args.out):
        with open(args.out, encoding="utf-8") as fh:
            gaps = json.load(fh).get("non_linecard_gaps") or DEFAULT_GAPS
    data = {
        "metadata": {
            "source_pdf": os.path.basename(args.pdf),
            "publisher": "TD SYNNEX Public Sector",
            "effective_date": args.effective_date,
            "vendor_count": len(vendors),
            "channels": CHANNEL_LABELS,
            "generated_by": "ops/parse_td_synnex_linecard.py",
        },
        "vendors": vendors,
        "non_linecard_gaps": gaps,
    }
    with open(args.out, "w", encoding="utf-8") as fh:
        fh.write(dumps(data))
    for a, b in merges:
        print(f"merged wrap: {a!r} + {b!r}", file=sys.stderr)
    print(f"wrote {len(vendors)} vendors to {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
