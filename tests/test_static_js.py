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


def test_rejected_notices_tab_name():
    label = "Rejected Notices"
    for name in ("views/brief.js", "views/opportunities.js"):
        assert label in (JS / name).read_text(encoding="utf-8")
    labels = (JS / "ui.js").read_text(encoding="utf-8")
    assert 'not_useful: "Not useful"' in labels


def test_market_research_tab_name():
    """The morning screen and the opportunities list use Julio's exact tab name."""
    label = "Market Research - Review Later"
    for name in ("views/brief.js", "views/opportunities.js"):
        text = (JS / name).read_text(encoding="utf-8")
        assert label in text, name
    brief = (JS / "views/brief.js").read_text(encoding="utf-8")
    assert 'pursuit: "bid"' in brief
    assert 'pursuit: "capture"' in brief
    # The briefing shows only what Julio has not answered; his Bids live on Pursuing.
    assert "mine: true, unanswered: true" in brief
    assert '"Pursuing"' in brief and 'labels: ["bid", "won"]' in brief
    assert "limit: 8 }" not in brief
    opps = (JS / "views/opportunities.js").read_text(encoding="utf-8")
    assert 'params.pursuit === "capture" ? "capture" : "bid"' in opps
    assert 'f.view === "capture" ? "capture" : "bid"' in opps


def test_no_duplicate_top_level_declarations():
    files = sorted(JS.rglob("*.js"))
    assert files
    dupes = {}
    for f in files:
        d = [n for n, c in Counter(_names(f.read_text(encoding="utf-8"))).items() if c > 1]
        if d:
            dupes[str(f.relative_to(JS))] = d
    assert not dupes, f"duplicate top-level declarations: {dupes}"


def test_brief_splits_revenue_from_market_research():
    """Revenue (real solicitations) and market research (no award) are two groups,
    and each card says which side it is on."""
    brief = (JS / "views/brief.js").read_text(encoding="utf-8")
    assert 'class="tab-group revenue"' in brief and 'class="tab-group research"' in brief
    assert '"tracking"' in brief and 'labels: ["research", "interested", "bid", "won"]' in brief
    # Pursuing and Interested are revenue only.
    assert 'labels: ["bid", "won"], pursuit: "bid"' in brief
    common = (JS / "views/common.js").read_text(encoding="utf-8")
    assert "researchActions" in common and "is-research" in common and "$ Revenue" in common


def test_brief_has_a_submitted_tab():
    """Bids marked submitted leave Pursuing and show on their own tab, with the
    send date, price and award watch."""
    brief = (JS / "views/brief.js").read_text(encoding="utf-8")
    assert 'const SUBMITTED_TAB = "Submitted"' in brief
    assert 'data-brief-panel="submitted"' in brief
    assert '"/submitted-bids"' in brief
    assert "Watching for the award" in brief
    common = (JS / "views/common.js").read_text(encoding="utf-8")
    assert "Mark submitted" in common
