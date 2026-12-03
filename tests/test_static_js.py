"""Cheap static check of the dashboard's ES modules (no Node in CI).

A module that declares the same top-level name twice is a SyntaxError and the
whole view fails to load (phase 4 shipped `const money` next to `function
money` in detail.js: the Detail page went blank).
"""
import re
from collections import Counter
from pathlib import Path

JS = Path(__file__).resolve().parent.parent / "scanner" / "static" / "js"
DECL = re.compile(r"^(?:export\s+)?(?:async\s+)?(?:const|let|var|function\*?|class)\s+([A-Za-z_$][\w$]*)", re.M)
IMPORT = re.compile(r"^import\s*\{([^}]*)\}\s*from", re.M)


def _names(src: str) -> list[str]:
    names = DECL.findall(src)                     # column-0 declarations only = top level
    for block in IMPORT.findall(src):
        names += [n.split(" as ")[-1].strip() for n in block.split(",") if n.strip()]
    return names


def test_no_duplicate_top_level_declarations():
    files = sorted(JS.rglob("*.js"))
    assert files
    dupes = {}
    for f in files:
        d = [n for n, c in Counter(_names(f.read_text(encoding="utf-8"))).items() if c > 1]
        if d:
            dupes[str(f.relative_to(JS))] = d
    assert not dupes, f"duplicate top-level declarations: {dupes}"
