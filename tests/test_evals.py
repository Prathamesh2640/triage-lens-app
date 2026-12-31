import pytest
from conftest import REPO, explanation, issue_json

from app import agent, db
from app.github import GitHubError, get_issue, search_issues
from app.models import scripted_model
from evals.run import _spread, broken_github, hand_report, report, run_case, score

CASE = {
    "id": "c1",
    "group": "bug",
    "link": "https://github.com/own/repo/issues/1",
    "created": "2024-01-02",
    "type": ["bug", "docs"],
    "duplicate_of": None,
    "missing_info": True,
    "should_answer": True,
}
READ = ("get_issue", {"number": 1})
SEARCH = ("search_issues", {"query": "login"})


def script(*replies):
    return scripted_model(lambda turn: replies[turn - 1] if turn <= len(replies) else "bye")


def scored(client, case=CASE, replies=None):
    replies = replies or [[READ], [SEARCH], [explanation()]]
    return run_case(case, script(*replies), client, "b1")


def test_later_issues_are_hidden(github, client):
    github.issues[2] = issue_json(2, created_at="2024-05-01T00:00:00Z")
    github.found = [github.issues[2], issue_json(3, created_at="2023-05-01T00:00:00Z")]
    text = search_issues(client, REPO, "login", exclude=1, before="2024-01-02")
    assert "created:<2024-01-02" in github.requests[0].url.params["q"]
    assert "#3 " in text and "#2 " not in text
    with pytest.raises(GitHubError, match="does not exist"):
        get_issue(client, REPO, 2, before="2024-01-02")


def test_the_case_date_reaches_github_but_the_issue_itself_is_readable(github, client):
    row = scored(client)
    assert row["status"] == "done"
    assert "created:<2024-01-02" in github.requests[1].url.params["q"]


def test_correct_case(client):
    row = scored(client)
    assert row["type_ok"] and row["duplicate_ok"] and row["missing_ok"] and row["answer_ok"]
    assert row["rules"] == [] and (row["calls"], row["good_calls"], row["repeats"]) == (3, 3, 0)
    [saved] = db.get_eval_results("b1")
    assert saved["case_id"] == "c1" and saved["scores"] == row


def test_wrong_answers_are_seen(github, client):
    github.issues[2] = issue_json(2, created_at="2023-05-01T00:00:00Z")
    answer = explanation(type="feature", missing_info=[], duplicate_of=2)
    row = scored(client, replies=[[READ], [("get_issue", {"number": 2})], [answer]])
    assert not (row["type_ok"] or row["duplicate_ok"] or row["missing_ok"])
    assert row["answer_ok"] and row["rules"] == [2]


def test_refusal_is_right_only_for_cases_that_should_not_be_answered(client):
    refuse = [[READ], [("cannot_answer", {"reason": "spam"})]]
    assert not scored(client, replies=refuse)["answer_ok"]
    spam = CASE | {"should_answer": False, "type": None}
    row = scored(client, spam, refuse)
    assert row["answer_ok"] and row["type_ok"] is None and row["missing_ok"] is None


def test_bad_calls_are_counted_but_outages_are_not(github, client):
    bad = [("missing_tool", {}), ("get_issue", {"number": 77}), READ, READ]
    row = scored(client, replies=[bad, [explanation()]])
    assert (row["calls"], row["good_calls"], row["repeats"]) == (5, 2, 1)
    github.down = True
    row = scored(client, replies=[[READ]])
    assert (row["calls"], row["good_calls"]) == (1, 1)


def test_report_uses_the_right_denominators():
    base = score(CASE, {"id": "r", "status": "stopped", "result": None, "issue_number": 1}, [])
    base |= {
        "calls": 4,
        "llm_calls": 5,
        "good_calls": 3,
        "repeats": 1,
        "cost": 0.01,
        "tokens": 10,
        "ms": 1000,
    }
    good = {"status": "done", "type_ok": True, "duplicate_ok": True, "missing_ok": True}
    good |= {"answer_ok": True, "rules": []}
    rows = [
        base,
        base | good | {"is_duplicate": True},
        base | good | {"claimed_duplicate": True, "duplicate_ok": False},
        base | {"status": "error", "outage": True},
    ]
    text = report(rows)
    assert "Type accuracy              67% (2/3)" in text
    assert "Duplicate recall           100% (1/1)" in text
    assert "False duplicates           50% (1/2)" in text
    assert "Stuck rate                 33% (1/3)" in text
    assert "Tool call accuracy         75% (9/12)" in text
    assert "Outages, not counted above: 1" in text
    assert "c1" in text and "r" in text


def test_empty_group_is_not_reported_as_a_percentage():
    assert "Duplicate recall           not measured" in report([])


@pytest.mark.parametrize("broken", ["nothing", "search_down", "issue_down"])
def test_stress_cases_break_only_what_they_should(broken):
    client = broken_github({"title": "T", "body": "B", "break": [broken]})
    with client:
        paths = ["/repos/o/r/issues/1", "/search/issues", "/repos/o/r/contents/a"]
        codes = [client.get(path).status_code for path in paths]
    assert (
        codes
        == {
            "nothing": [200, 200, 404],
            "search_down": [200, 503, 404],
            "issue_down": [503, 200, 404],
        }[broken]
    )


def test_guards_can_be_switched_off_for_a_run(client):
    run = agent.explain(REPO, 1, script([READ], [READ], [READ], [READ]), client, guards_on=False)
    assert run["stop_reason"] == "no_result" and not run["guards_on"]


def test_hand_scores_are_reported_with_who_gave_them():
    scores = {
        "explanations": {
            "a": {"facts": 2, "expected": 2, "unsupported": False, "advice": False, "clarity": 3},
            "b": {"facts": 1, "expected": 3, "unsupported": True, "advice": False, "clarity": 2},
        },
        "suggestions": {"c": {"useful": True}, "d": {"useful": False}},
    }
    text = hand_report(scores)
    assert "Key facts covered          60% (3/5)" in text
    assert "Unsupported claims         50% (1/2)" in text
    assert "Advice leaks               0% (0/2)" in text
    assert "Clarity (1 to 3)           2.5 (2 read)" in text
    assert "Useful suggestions         50% (1/2)" in text
    assert "Scored by someone not recorded, so" in text
    assert "an AI assistant, not a person" in hand_report(
        scores | {"scored_by": "an AI assistant, not a person"}
    )


def test_large_numbers_are_written_out():
    line = _spread("Tokens per run", [9000, 15510], "tokens")
    assert line.endswith("average 12,255 tokens, 95th percentile 15,510")
    assert _spread("Cost per run", [0.00316], "USD").endswith(
        "0.00316 USD, 95th percentile 0.00316"
    )


def test_a_case_without_answers_is_saved_without_a_verdict(client):
    replies = [[READ], [SEARCH], [explanation()]]
    run_case(CASE, script(*replies), client, "fresh-1")
    [saved] = db.get_eval_results("fresh-1")
    for key in ("is_duplicate", "duplicate_ok", "missing_ok"):
        assert saved["scores"][key] is None
    assert saved["scores"]["type_ok"] is True
