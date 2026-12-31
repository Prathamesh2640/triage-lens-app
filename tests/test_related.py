"""A reason for each related issue, and long issues that keep their end."""

import pytest
from conftest import REPO, explanation, issue_json
from test_suggest import READ, script

from app import agent, db
from app import github as gh


def test_related_issues_come_with_a_reason(client):
    look = ("search_issues", {"query": "login"})
    final = explanation(related=[2], related_reasons=["Both fail at login."])
    run = agent.explain(REPO, 1, script([READ], [look], [final]), client)
    assert run["result"]["related"] == [2]
    assert run["result"]["why_related"] == {"2": "Both fail at login."}


@pytest.mark.parametrize("reasons", [None, [], ["a", "b"], [" "]])
def test_a_reason_that_does_not_fit_is_left_out(client, reasons):
    look = ("search_issues", {"query": "login"})
    final = explanation(related=[2], related_reasons=reasons)
    run = agent.explain(REPO, 1, script([READ], [look], [final]), client)
    assert run["result"]["related"] == [2] and "why_related" not in run["result"]


def test_a_long_issue_keeps_its_start_and_its_end(client, github):
    body = "START " + "line of a log\n" * 3000 + "ValueError: the real error at the END"
    github.issues[1] = github.issues[2] = issue_json(1, body=body)
    text = gh.describe(gh.get_issue(client, REPO, 1), gh.MAX_OWN_BODY)
    assert "START" in text and text.endswith("ValueError: the real error at the END")
    assert "left out here" in text and len(text) < gh.MAX_OWN_BODY + 300
    # The issue itself gets more room than an issue it is compared with.
    run = agent.explain(
        REPO, 1, script([READ], [("get_issue", {"number": 2})], [explanation()]), client
    )
    own, other = [len(s["result"]) for s in db.get_steps(run["id"]) if s["name"] == "get_issue"]
    assert own > 11_000 and other < 6_500


def test_the_end_of_a_long_issue_cannot_start_inside_a_link(client, github):
    body = "a " * 5000 + "https://evil.example/" + "b" * 4000 + "\nlast line"
    github.issues[1] = issue_json(1, body=body)
    text = gh.describe(gh.get_issue(client, REPO, 1), gh.MAX_OWN_BODY)
    assert text.endswith("\nlast line") and "bbbb" not in text.partition("left out here")[2]


@pytest.mark.parametrize("last", ["", "\n", "\nBye"])
def test_the_end_of_one_very_long_line_is_kept(last):
    text = gh._cut_middle("word " * 5000 + "https://a.example/x the real error" + last, 12_000)
    assert "the real error" in text.partition("left out here")[2]
    # Without a space nobody can tell whether the end starts inside a link.
    whole = gh._cut_middle("https://evil.example/" + "b" * 20_000 + last, 12_000)
    assert "bbbb" not in whole.partition("left out here")[2]
