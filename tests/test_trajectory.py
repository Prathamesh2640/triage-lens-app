import pytest

from evals.trajectory import broken_rules


def step(name, kind="tool", error=False, **args):
    return {
        "name": name,
        "kind": kind,
        "args": args,
        "is_error": error,
        "was_repeat": kind == "guard",
    }


READ = step("get_issue", number=1)
SEARCH = step("search_issues", query="a")
FINAL = step("submit_explanation")


def run(duplicate_of=None, status="done"):
    return {"issue_number": 1, "status": status, "result": {"duplicate_of": duplicate_of}}


def test_good_run_breaks_no_rule():
    other = step("get_issue", number=2)
    assert broken_rules(run(duplicate_of=2), [READ, SEARCH, other, FINAL]) == []


def test_correct_answer_with_a_repeated_call_fails():
    repeat = step("search_issues", kind="guard", query="a")
    assert broken_rules(run(), [READ, SEARCH, repeat, FINAL]) == [4]


def test_repeat_with_guards_off_also_fails():
    steps = [READ, SEARCH | {"fingerprint": "f"}, SEARCH | {"fingerprint": "f"}, FINAL]
    assert broken_rules(run(), steps) == [4]


@pytest.mark.parametrize(
    ("rule", "steps", "result"),
    [
        (1, [SEARCH, READ, FINAL], run()),
        (1, [step("get_issue", number=9), SEARCH, READ, FINAL], run()),
        (2, [READ, FINAL], run()),
        (3, [READ, SEARCH, FINAL], run(duplicate_of=2)),
        (5, [READ, SEARCH], run(status="stopped") | {"result": None}),
    ],
)
def test_each_rule_can_fail(rule, steps, result):
    assert broken_rules(result, steps) == [rule]


def test_refusing_needs_no_search():
    result = run(status="not_answered") | {"result": {"message": "Spam"}}
    assert broken_rules(result, [READ, step("cannot_answer")]) == []


def test_a_corrected_final_answer_is_fine():
    assert broken_rules(run(), [READ, SEARCH, FINAL | {"is_error": True}, FINAL]) == []
