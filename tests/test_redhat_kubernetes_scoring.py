"""Red Hat and Kubernetes keywords in the Cloud & IT track (Julio, Dec 28 2026)."""
from copy import deepcopy

import pytest

from scanner.config import load_profiles
from scanner.scoring import score_notice

NEW_WEIGHTS = {
    "kubernetes": 12,
    "red hat": 12,
    "openshift": 12,
    "rhel": 12,
    "red hat enterprise linux": 12,
}


@pytest.fixture
def profile():
    return deepcopy(load_profiles()["pardo-digital"])


def notice(**fields):
    return {"title": "Platform Support Services", "type": "Solicitation", "active": "Yes",
            "naics": "541512", "set_aside_code": "SDVOSBC",
            "description": "The agency needs support for its servers.", **fields}


def test_cloud_it_weights(profile):
    keywords = profile["tracks"]["cloud_it"]["keywords"]
    for word, points in NEW_WEIGHTS.items():
        assert keywords.get(word) == points, word


@pytest.mark.parametrize("term", ["Kubernetes", "Red Hat", "OpenShift", "RHEL",
                                  "Red Hat Enterprise Linux"])
def test_notice_mentioning_term_scores_higher(profile, term):
    base = notice()
    opp = notice(description=base["description"] + f" Work includes {term} administration.")
    before = score_notice(base, profile)
    after = score_notice(opp, profile)
    assert after["track"] == "cloud_it"
    assert f"+12 '{term.lower()}' in description" in after["reasons"]
    assert after["score"] >= before["score"] + 12
