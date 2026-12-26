"""Cheap static check of the dashboard's ES modules (no Node in CI).

A module that declares the same top-level name twice is a SyntaxError and the
whole view fails to load (phase 4 shipped `const money` next to `function
money` in detail.js: the Detail page went blank).
"""
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path

import pytest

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


def test_recompetes_navigation():
    app = (JS / "app.js").read_text()
    nav = app.split("const NAV = [")[1].split("];")[0]
    labels = re.findall(r'\["[^"]+",\s*"([^"]+)"', nav)
    assert [s for s in labels if re.fullmatch("re-?competes", s, re.I)] == ["Re-Competes"]
    assert '["expiring", "Re-Competes", "radar"' in nav
    assert 'recompetes: "expiring"' in app.split("const NAV_OF = ")[1].split(";")[0]
    assert "NAV_OF[r.name]" in app
    assert 'a.setAttribute("aria-current", "page")' in app


def test_recompetes_views():
    app = (JS / "app.js").read_text()
    hub = (JS / "views/recompetes_hub.js").read_text()
    for route, label, renderer, endpoint in (
        ("expiring", "Expiring contracts", "renderRadar", "/api/recompetes"),
        ("recompetes", "Recompete watch", "renderWatch", "/recompete-watch"),
    ):
        assert f'{route}: "./views/{route}.js"' in app
        assert re.search(fr'href="#/{route}"[^>]*>{label}</a>', hub)
        assert f'"./{route}.js"' in hub
        assert f'get("{endpoint}"' in (JS / f"views/{route}.js").read_text()
    # Dec 22: a third sub-tab, Buying offices (#/buyers)
    assert '["expiring", "recompetes", "buyers"].includes(r.name) ? "./views/recompetes_hub.js"' in app
    assert 'buyers: "./views/buyers.js"' in app and 'buyers: "expiring"' in app
    assert re.search(r'href="#/buyers"[^>]*>Buying offices</a>', hub)
    assert ('import(tab === "watch" ? "./recompetes.js" : tab === "buyers" ? "./buyers.js" : "./expiring.js")'
            in hub)


def test_recompetes_hub_loads_only_the_selected_subtab():
    """Codex P2 on PR #62: the hub must not eagerly import the watch (and its
    awardintel.js dependency), or opening #/expiring offline fails when
    awardintel.js was never cached."""
    hub = (JS / "views/recompetes_hub.js").read_text()
    static_imports = re.findall(r'^\s*import\b[^;]*?from\s+"([^"]+)"', hub, re.M)
    assert static_imports == ["../ui.js"], static_imports
    assert 'import "./recompetes.js"' not in hub and 'import "./expiring.js"' not in hub
    sw = (JS.parent / "sw.js").read_text()
    files = sw.split("const FILES = [")[1].split("];")[0]
    for name in ("recompetes_hub.js", "recompetes.js", "awardintel.js", "expiring.js", "buyers.js"):
        assert f'"./js/views/{name}"' in files, name
    # Every static import of a precached Re-Competes module is precached too.
    for name in ("recompetes.js", "awardintel.js", "expiring.js", "recompetes_hub.js", "buyers.js"):
        src = (JS / "views" / name).read_text()
        for dep in re.findall(r'^\s*import\b[^;]*?from\s+"(\./[^"]+)"', src, re.M):
            dep_path = "./js/views/" + dep[2:]
            assert f'"{dep_path}"' in files, f"{name} imports {dep}, which is not precached"


@pytest.mark.skipif(not shutil.which("node"), reason="Node unavailable")
def test_recompetes_hashes():
    subprocess.run(["node", "--input-type=module", "-e", """
        import assert from "node:assert/strict";
        globalThis.window = { addEventListener() {} };
        globalThis.document = { addEventListener() {}, getElementById() {} };
        globalThis.location = { hash: "" };
        if (!globalThis.navigator) globalThis.navigator = {};
        globalThis.fetch = () => new Promise(() => {}); // pause startup at /auth/me
        const { parseHash } = await import("./app.js");
        for (const slug of ["expiring", "re-competes", "recompetes"]) {
            location.hash = "#/" + slug + "?agency=Air+Force";
            const route = parseHash();
            assert.equal(route.name, slug === "recompetes" ? slug : "expiring");
            assert.equal(route.params.agency, "Air Force");
        }
    """], cwd=JS, check=True)


def test_approvals_tab_and_staged_actions():
    """Waiting on Julio: a nav tab with its own count, Approve/Hold/Skip buttons, a
    section on the lead page, and a badge on lead cards."""
    app = (JS / "app.js").read_text(encoding="utf-8")
    assert '["approvals", "Approvals"' in app and 'approvals: "./views/approvals.js"' in app
    assert 'data-count="approvals"' in app and '"/actions"' in app
    view = (JS / "views/approvals.js").read_text(encoding="utf-8")
    for act in ('data-act="approved"', 'data-act="held"', 'data-act="skipped"'):
        assert act in view
    assert "content_version" in view
    detail = (JS / "views/detail.js").read_text(encoding="utf-8")
    assert "stagedCard(d.staged_actions)" in detail and "bindActionButtons(staged" in detail
    common = (JS / "views/common.js").read_text(encoding="utf-8")
    assert "waitingBadge(o)" in common and "pending_actions_count" in common


def test_dashboard_keeps_leads_tracked_by_hand():
    """Bid or Research leads stay on the Opportunities list and the Brief's research tabs
    even when rated not useful or past SAM's date (keep_pinned)."""
    opps = (JS / "views/opportunities.js").read_text(encoding="utf-8")
    assert "keep_pinned: true" in opps
    brief = (JS / "views/brief.js").read_text(encoding="utf-8")
    assert brief.count("keep_pinned: true") == 2


def test_needs_page_is_named_for_the_team():
    """Dec 23: the team is bigger than Julio, so the page is "Needs the team".
    The route (#/needs) and the bots' API (GET /needs-julio) keep their names."""
    app = (JS / "app.js").read_text()
    nav = app.split("const NAV = [")[1].split("];")[0]
    assert '["needs", "Needs the team", "alert", "Needs"]' in nav
    needs = (JS / "views" / "needs.js").read_text()
    assert ">Needs the team<" in needs and ">Needs Julio<" not in needs
    assert '"/needs-julio?rundown=true"' in needs


def test_brief_lists_lean_bids_waiting_on_julio():
    """Dec 24: lean bids (bid proposals whose reason says LEAN BID) show on the Brief,
    read from Needs the team, each linked to its lead. Dec 25: no-bids stay on Needs the
    team with their Accept all button."""
    brief = (JS / "views" / "brief.js").read_text(encoding="utf-8")
    assert "Lean bids" in brief and "data-lean-bids" in brief
    assert 'get("/needs-julio").catch(() => null)' in brief
    assert 'p.status === "bid" && LEAN_RX.test(p.reason' in brief
    assert "${leanBids(needs)}" in brief
    assert 'href="#/opp/${encodeURIComponent(p.notice_id)}"' in brief
    needs = (JS / "views" / "needs.js").read_text(encoding="utf-8")
    assert '["no_bid", "Accept all no-bids"]' in needs


def test_dec26_contract_layout():
    """Dec 26: the lead page opens on the five-line summary and the contract's drafts,
    with the older cards folded; Approvals cards ask one plain question with the lead's
    own facts; blocked bids are red and first on Readiness."""
    detail = (JS / "views/detail.js").read_text(encoding="utf-8")
    assert 'id="contract-summary"' in detail and 'id="contract-drafts"' in detail
    for line in ("What", "Value", "Due", "Blockers", "Next step", "Drafts"):
        assert f'<span class="label">{line}</span>' in detail
    assert detail.count("${fold(") == 8 and "/work-record`" in detail and "/drafts`" in detail
    assert "personal Gmail" in detail
    assert "Not listed in the notice" in detail and "contractSummary(el, o.notice_id, d.value)" in detail
    appr = (JS / "views/approvals.js").read_text(encoding="utf-8")
    assert "asks</span>" in appr and "notice_agency" in appr and "notice_solicitation_number" in appr
    assert "FAR_DAYS" in appr and ">Ask me later<" in appr and ">Skip it<" in appr
    rd = (JS / "views/readiness.js").read_text(encoding="utf-8")
    assert "row-blocked" in rd and "open_blockers" in rd
