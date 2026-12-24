"""Dec 24: a lead marked research is protected like bid and interested.

The Augusta fiber bid (GPR, NAICS 423610) scored relevance 0 and was rejected as
not_relevant although Julio had marked it research, while the dashboard list
kept research leads pinned. Scoring and the lists now use one label set.
"""
from datetime import datetime, timedelta, timezone

import pytest

from scanner import api
from scanner.config import load_profiles
from scanner.scoring import KEEP_LABELS, score_notice

NOW = datetime.now(timezone.utc)


@pytest.fixture(scope="module")
def profile():
    return load_profiles()["pardo-digital"]


def augusta(**kw):
    row = {
        "notice_id": "gpr-PE72155NONST2027000000226", "source": "gpr",
        "title": "26-178 Fiber Optic Materials",
        "description": ("City of Augusta Utilities. Drop-ship goods ITB for 12 fiber optic material lines: "
                        "Teldor and Corning fiber, 45 Quazite/Hubbell hand holes, patch cables, AFL patch panels."),
        "type": "Solicitation", "base_type": "Solicitation", "set_aside_code": None, "naics": "423610", "psc": None,
        "pop_state": "GA", "office_state": None, "active": "Yes",
        "response_deadline": NOW + timedelta(days=12),
    }
    row.update(kw)
    return row


def test_research_is_a_protected_label():
    assert "research" in KEEP_LABELS
    assert set(api.PINNED_LABELS) == set(KEEP_LABELS)        # lists and scoring agree


@pytest.mark.parametrize("label", ["research", "interested", "bid"])
def test_a_chosen_lead_is_flagged_not_rejected_on_a_low_score(profile, label):
    r = score_notice(augusta(title="26-178 Widget Materials", description="Drop-ship goods ITB."),
                     profile, NOW, label=label)
    assert r["rejected_by"] is None and r["bucket"] == "maybe"
    assert "KEPT_BY_LABEL" in r["flags"]
    assert any(f"you labelled it {label}" in x for x in r["reasons"])


def test_a_fact_still_rejects_a_research_lead(profile):
    r = score_notice(augusta(response_deadline=NOW - timedelta(days=1)), profile, NOW, label="research")
    assert r["rejected_by"] == "deadline_passed"


def test_unlabelled_low_relevance_is_still_rejected(profile):
    r = score_notice(augusta(title="26-178 Widget Materials", description="Drop-ship goods ITB."),
                     profile, NOW)
    assert r["rejected_by"] == "not_relevant"

