"""Bid-call emoji on a fit assessment.

The rater's call is free text ("Recommendation: LEAN BID (conditional)") or a
structured field. BID is green, LEAN BID / conditional / review is yellow,
NO-BID / pass is red. Anything we can't tell stays unmarked.
"""
import pytest

from scanner.bidcall import badge, classify, decorate

SCREENSHOT = (
    "Carpet tile replacement, USCG Air Station Clearwater FL. "
    "Suggested bid ~$46K-$50K. Past performance is the main risk for Pardo. "
    "A lean bid at his own rates would come in over the cap.\n"
    "Recommendation: LEAN BID (conditional) - core flooring, FL, small job, no bond. "
    "Go only if someone attends the site visit."
)


@pytest.mark.parametrize("text", [
    "Recommendation: BID",
    "recommendation: bid.",
    "Recommendation: recommended bid",
    "Recommendation: Recommend a bid",
    "RECOMMENDATION: Recommended BID.",
    "**Recommendation:** BID",
    "Bid recommendation: bid this",
])
def test_bid_variants(text):
    assert classify(text) == "bid"
    assert badge("bid") == "🟢 BID"
    marked = decorate(text, "bid")
    assert "🟢" in marked
    assert marked.lower().index("recommendation") < marked.index("🟢")


@pytest.mark.parametrize("text", [
    "Recommendation: LEAN BID",
    "Recommendation: lean-bid",
    "Recommendation: LEAN BID (conditional) - core flooring",
    "recommendation: conditional",
    "Recommendation: conditional bid",
    "Recommendation: review",
    "Recommendation: Needs review",
    "Recommendation: worth a review",
    SCREENSHOT,
])
def test_lean_conditional_and_review_are_not_a_straight_bid(text):
    assert classify(text) == "lean"
    assert badge("lean") == "🟡 LEAN BID"
    marked = decorate(text, "lean")
    assert "🟡" in marked and "🟢" not in marked and "🔴" not in marked
    # The emoji sits on the recommendation, not on an earlier "bid" in the writeup.
    assert marked.index("🟡") > marked.lower().rfind("recommendation")


def test_screenshot_lean_bid_does_not_mark_suggested_bid():
    marked = decorate(SCREENSHOT, classify(SCREENSHOT))
    suggested = marked.lower().index("suggested bid")
    assert "🟢" not in marked
    assert marked.index("🟡") > suggested
    assert "Recommendation: 🟡 LEAN BID (conditional)" in marked


@pytest.mark.parametrize("text", [
    "Recommendation: NO-BID",
    "Recommendation: No bid",
    "Recommendation: NO BID.",
    "recommendation: nobid",
    "Recommendation: no_bid",
    "Recommendation: pass",
    "Recommendation: PASS on this",
    "Recommendation: hard pass",
    "Recommendation: don't bid",
    "Recommendation: do not bid",
])
def test_no_bid_and_pass(text):
    assert classify(text) == "no_bid"
    assert badge("no_bid") == "🔴 NO-BID"
    marked = decorate(text, "no_bid")
    assert "🔴" in marked and "🟢" not in marked and "🟡" not in marked


@pytest.mark.parametrize("text", [
    None,
    "",
    "   ",
    "ok",
    "Strong fit",
    "Recommendation: watch this space",
    "Recommendation: further analysis needed",
    "Recommendation: BID or NO-BID",
    "Recommendation: LEAN BID or NO-BID",
    # Words that show up in the writeup, but not as the call.
    "Suggested bid is $46K. Past performance must pass review before we talk.",
])
def test_unknown_gets_no_emoji(text):
    assert classify(text) is None
    assert badge(None) is None
    assert decorate(text, None) == text
    assert decorate(text, classify(text)) == text


def test_long_writeup_without_a_recommendation_line_is_unknown():
    body = (
        "Suggested bid ~$46K. Past performance is the risk. "
        "The crew must pass a background check. Julio should review the bond. "
        "This is not a recommendation line, just the narrative."
    ) * 3
    assert len(body) > 200
    assert classify(body) is None
    assert decorate(body, None) == body


def test_later_recommendation_wins_over_earlier_bid_talk():
    body = (
        "A lean bid at his rates is over the cap. Suggested bid would be $18K.\n"
        "Recommendation: NO-BID. Walk away."
    )
    assert classify(body) == "no_bid"
    marked = decorate(body, "no_bid")
    assert marked.index("🔴") > marked.lower().rfind("recommendation")
    assert "🟢" not in marked and "🟡" not in marked


def test_qualifier_after_the_call_does_not_flip_it():
    # "pass" here is a site test, not the call.
    text = "Recommendation: LEAN BID (conditional) - must pass moisture tests"
    assert classify(text) == "lean"
    assert decorate(text, "lean").startswith("Recommendation: 🟡 ")


@pytest.mark.parametrize("data,expected", [
    ({"recommendation": "BID"}, "bid"),
    ({"recommendation": "recommended_bid"}, "bid"),
    ({"bid_call": "lean_bid"}, "lean"),
    ({"verdict": "conditional"}, "lean"),
    ({"decision": "review"}, "lean"),
    ({"recommended_action": "no-bid"}, "no_bid"),
    ({"recommendation": "pass"}, "no_bid"),
    ({"recommendation": "NO_BID"}, "no_bid"),
    ({"fit": {"recommendation": "lean bid"}}, "lean"),
    ({"recommendation": "unsure"}, None),
    ({"notes": "BID"}, None),
    (None, None),
    ("lean bid", None),
])
def test_structured_field(data, expected):
    assert classify("Strong fit, no recommendation line here at all.", data) == expected


def test_clear_structured_call_wins_over_the_prose():
    data = {"recommendation": "no_bid"}
    body = "Recommendation: BID"
    assert classify(body, data) == "no_bid"


def test_unrecognized_structured_value_falls_through_to_the_prose():
    assert classify("Recommendation: LEAN BID", {"recommendation": "tbd"}) == "lean"


def test_other_note_kinds_are_not_marked():
    from scanner.bidcall import apply_annotation

    row = apply_annotation({
        "kind": "risk", "body": "Recommendation: NO-BID", "fit_score": None, "data": None,
    })
    assert row["bid_call"] is None and row["bid_emoji"] is None
    assert row["display_body"] == row["body"]
    assert "🔴" not in row["display_body"]


def test_decorate_is_idempotent_and_leaves_the_original_body():
    original = "Recommendation: LEAN BID (conditional) - small job"
    once = decorate(original, "lean")
    twice = decorate(once, "lean")
    assert once == twice
    assert original == "Recommendation: LEAN BID (conditional) - small job"
    assert once == "Recommendation: 🟡 LEAN BID (conditional) - small job"


def test_short_call_with_no_marker_is_still_marked():
    assert classify("LEAN BID") == "lean"
    assert decorate("LEAN BID", "lean") == "🟡 LEAN BID"
    assert classify("pass") == "no_bid"
    assert decorate("pass", "no_bid") == "🔴 pass"
