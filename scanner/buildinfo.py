"""Which commit is running. Shown in GET /system, GET /settings and Settings.

The laptop's copy is not a git clone, so the commit travels with the code:
`ops/stamp-build.sh` (run in a git clone before copying files over) writes
scanner/BUILD_INFO.json, and the Docker image picks it up with the rest of
scanner/. SCANNER_GIT_SHA overrides it (CI, or a build that passes it in).
Without either the commit is "unknown", which Settings flags.
"""
from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path

FILE = Path(__file__).resolve().parent / "BUILD_INFO.json"
REPO = "https://github.com/juliopardog/pd-scanner"


@lru_cache(maxsize=1)
def get() -> dict:
    sha = os.getenv("SCANNER_GIT_SHA", "").strip()
    if sha:
        info = {"commit": sha, "dirty": os.getenv("SCANNER_GIT_DIRTY", "") == "1", "source": "env"}
    else:
        try:
            raw = json.loads(FILE.read_text(encoding="utf-8"))
            info = {k: raw.get(k) for k in ("commit", "dirty", "committed_at", "branch", "stamped_at")}
            info["source"] = "file"
        except (OSError, ValueError):
            info = {"commit": None, "source": "unknown"}
    c = info.get("commit")
    if c and not all(ch in "0123456789abcdef" for ch in c.lower()):
        info["commit"] = c = None           # only a plain hex id is shown or linked
    info["short"] = c[:7] if c else "unknown"
    info["url"] = f"{REPO}/commit/{c}" if c else None
    return info
