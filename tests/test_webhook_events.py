"""notify.webhook.events: only listed events go to the webhook (each one is a bot run)."""
from scanner import notify
from scanner.config import load_profiles, settings
from scanner.profile_check import check


def test_webhook_wants_default_and_explicit(monkeypatch):
    monkeypatch.setattr(settings, "webhook_url", "https://bots.example.test/hook")
    on = {"webhook": {"enabled": True}}
    assert notify.webhook_wants(on, "opportunity.match")
    assert notify.webhook_wants(on, "gpr.daily")
    assert notify.webhook_wants(on, "newtab.backlog")
    assert not notify.webhook_wants(on, "opportunity.site_visit")
    assert not notify.webhook_wants(on, "opportunity.deadline")
    listed = {"webhook": {"enabled": True, "events": ["opportunity.deadline"]}}
    assert notify.webhook_wants(listed, "opportunity.deadline")
    assert not notify.webhook_wants(listed, "opportunity.match")
    assert not notify.webhook_wants({"webhook": {"enabled": False}}, "opportunity.match")
    monkeypatch.setattr(settings, "webhook_url", "")
    assert not notify.webhook_wants(on, "opportunity.match")


def test_real_profile_sends_only_what_the_bot_acts_on(monkeypatch):
    monkeypatch.setattr(settings, "webhook_url", "https://bots.example.test/hook")
    n = load_profiles()["pardo-digital"]["notify"]
    assert {e for e in notify.WEBHOOK_EVENTS if notify.webhook_wants(n, e)} == {
        "opportunity.match", "opportunity.updated", "gpr.daily", "newtab.backlog"}


def test_check_profile_rejects_unknown_event():
    prof = load_profiles()["pardo-digital"]
    prof["notify"]["webhook"]["events"] = ["opportunity.match", "opportunity.nope"]
    errors, _ = check(prof)
    assert any("opportunity.nope" in e for e in errors)
