"""Dec 24: a None in scores.reasons crashed every scan cycle.

A lead kept because Julio labelled it (KEPT_BY_LABEL) after a geography reject got
_geography()'s None reason appended to its reasons, and '; '.join() in the HTML
email raised TypeError. The email now skips None entries, and scoring no longer
appends them.
"""
from datetime import datetime, timedelta, timezone

import pytest

from scanner import notify
from scanner.config import load_profiles
from scanner.scoring import score_notice

NOW = datetime.now(timezone.utc)


def _row(**kw):
    row = {
        "score": 72.0, "title": "Network switches", "link": "https://sam.gov/opp/abc/view",
        "set_aside_code": "SDVOSBC", "naics": "541519", "resolved_state": "MD",
        "response_deadline": NOW + timedelta(days=10), "pursuit": None,
        "reasons": ["+5 Combined Synopsis/Solicitation", None, 7, "", "lane C: hardware"],
    }
    row.update(kw)
    return row


def test_html_item_skips_none_and_stringifies_others():
    out = notify._html_item(_row())
    assert "+5 Combined Synopsis/Solicitation; 7; lane C: hardware" in out
    assert "None" not in out


def test_html_item_with_no_reasons():
    assert "<small></small>" in notify._html_item(_row(reasons=None))


def test_send_email_renders_with_none_in_reasons(monkeypatch):
    sent = []

    class FakeSMTP:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self): pass
        def login(self, *a): pass
        def send_message(self, msg): sent.append(msg)

    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)
    ok, info = notify.send_email(["a@x.com"], "matches", [_row()])
    assert ok, info
    html_body = sent[0].get_body(("html",)).get_content()
    assert "+5 Combined Synopsis/Solicitation" in html_body
    assert "lane C: hardware" in html_body


@pytest.fixture(scope="module")
def profile():
    return load_profiles()["pardo-digital"]


@pytest.mark.parametrize("label", ["bid", "research", "interested"])
def test_labelled_lead_rejected_on_geography_has_no_none_reason(profile, label):
    notice = {
        "notice_id": "null-reasons-md", "source": "sam",
        "title": "Janitorial and grounds maintenance services",
        "description": "On-site janitorial services at the Baltimore field office.",
        "type": "Combined Synopsis/Solicitation", "base_type": "Combined Synopsis/Solicitation",
        "set_aside_code": None, "naics": "561720", "psc": None,
        "pop_state": "MD", "office_state": "MD", "active": "Yes",
        "response_deadline": NOW + timedelta(days=12),
    }
    r = score_notice(notice, profile, NOW, label=label)
    assert r["rejected_by"] is None
    assert "KEPT_BY_LABEL" in r["flags"]
    assert None not in r["reasons"]
