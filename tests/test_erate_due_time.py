"""The due time an applicant states in a Form 470's restrictions text, in the lead description.

usac_restrictions.json holds the restrictions text of two real FY2027 forms, trimmed to the
fields needed here. Text only: nothing depends on today's date.
"""
import json
from pathlib import Path

import pytest

from scanner.erate import filters
from scanner.erate.due_time import find_due_time

FORMS = {r["application_number"]: r for r in json.loads(
    (Path(__file__).parent / "fixtures" / "erate" / "usac_restrictions.json").read_text())}
TEXT = "state_or_local_restrictions_description"
HEADING = "State or local restrictions (applicant's words):"
LINE = "Due time stated in restrictions:"


def fields(number="270000872", **changes):
    basic = dict(FORMS[number], allowable_contract_date="2026-11-20T00:00:00.000", **changes)
    services = [{"application_number": number, "service_category": "Category 2",
                 "service_type": "Internal Connections", "function": "Switches"}]
    return filters.build_lead(basic, services, "2027")["fields"]


def due_lines(description):
    return [x for x in description.splitlines() if x.startswith(LINE)]


@pytest.mark.parametrize("number, line", [
    ("270000872", f"{LINE} 2:00 PM EST (Proposals must be received by October 20, 2026, at 2:00 PM EST)"),
    ("270000674", f"{LINE} 10:00 AM ET (proposals no later than November 20, 2026, 10:00 AM ET)"),
])
def test_description_has_the_restrictions_text_and_the_due_time(number, line):
    description = fields(number)["description"]
    assert f"{HEADING}\n{FORMS[number][TEXT]}\n" in description
    assert f"{HEADING}\nYes" not in description
    assert due_lines(description) == [line]


def test_the_question_time_is_not_picked():
    words = FORMS["270000674"][TEXT].replace("2026, 10:00 AM ET and", "2026, 9:00 AM ET and")
    line, = due_lines(fields("270000674", **{TEXT: words})["description"])
    assert "10:00 AM ET" in line and "9:00" not in line and "October" not in line


@pytest.mark.parametrize("words", [None, "", "  "])
def test_without_text_the_flag_stays(words):
    description = fields(**{TEXT: words})["description"]
    assert description.endswith(f"{HEADING}\nYes") and not due_lines(description)


def test_no_due_time_line_when_none_is_stated():
    words = "Vendors must follow state procurement law."
    description = fields(**{TEXT: words})["description"]
    assert description.endswith(f"{HEADING}\n{words}")


def test_only_the_description_changes():
    with_time, without = fields(), fields(**{TEXT: None})
    assert {k for k in with_time if with_time[k] != without[k]} == {"description"}


@pytest.mark.parametrize("words, time", [
    ("Bids are due 11/20/2026 4:00PM eastern", "4:00PM eastern"),
    ("All bids due by 2pm est on November 20, 2026. Late bids are rejected.", "2pm est"),
    ("Responses must be received by Noon on Nov. 20, 2026.", "Noon"),
    ("Submissions are due Nov 20, 2026 by 10:00 a.m. CST. Questions due by 9:00 a.m. CST.", "10:00 a.m. CST"),
    ("Proposals due November 20, 2026, 3:00 PM ET and questions October 20, 2026, 10:00 AM ET.", "3:00 PM ET"),
    ("By 2:00 PM on October 20, 2026, all bids must be received.", "2:00 PM"),
    ("Deadlines on October 20: 10:00 AM for questions, 2:00 PM for proposals.", "2:00 PM"),
    ("Due date: October 20, 2026 at 2:00 PM (EST)", "2:00 PM (EST)"),
    ("Walkthrough November 3, 2026 at 9:00 AM; bids are due November 20, 2026, 1:00 PM CT.", "1:00 PM CT"),
    ("Bids after 4:00 PM count as the next day. Bids are due November 20, 2026 at 10:00 AM.", "10:00 AM"),
    ("Proposals must be received\nby October 20, 2026\nat 2:00 PM", "2:00 PM"),
])
def test_ways_to_write_the_due_time(words, time):
    found, quote = find_due_time(words)
    assert found == time and time in quote
    assert quote in " ".join(words.split())                  # always the form's own words


@pytest.mark.parametrize("words", [
    "Yes",
    "Proposals must be received by October 20, 2026.",
    "Questions about the bid must be submitted by October 20, 2026, 10:00 AM ET.",
    "Bid questions are due October 20, 2026 at 10:00 AM.",
    "All questions must be in writing. Deadline is October 20, 2026 10:00 AM.",
    "Question submission deadline: October 20, 2026 5:00 PM",
    "Responses to questions will be posted by 5:00 PM October 25, 2026.",
    "Pre-bid meeting November 3, 2026 at 9:00 AM.",
    "Bids will be opened at 2:00 PM on November 20, 2026.",
    "Deliver proposals to the office between 8:00 AM and 4:00 PM.",
    "Work under this bid must be performed after 3:30 PM.",
])
def test_times_that_are_not_the_proposal_due_time(words):
    assert find_due_time(words) is None
