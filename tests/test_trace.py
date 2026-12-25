import re

import pytest
from conftest import explanation

from app import cli, db, models

LINK = "https://github.com/own/repo/issues/1"


def run_id_from(text):
    return re.search(r"Run ID: (\S+)", text)[1]


def test_trace_lists_steps_and_adds_up(terminal, capsys, monkeypatch):
    monkeypatch.setitem(models.PRICES, "scripted", (1.0, 10.0))
    terminal(
        LINK,
        replies=[[("get_issue", {"number": 77}), ("get_issue", {"number": 1})], [explanation()]],
    )
    run_id = run_id_from(capsys.readouterr().out)
    cli.main(["trace", run_id])
    out = capsys.readouterr().out
    names = re.findall(r"^\s*\d+\. (\w+) +(\w+)", out, re.MULTILINE)
    assert names == [
        ("llm", "scripted"),
        ("tool", "get_issue"),
        ("tool", "get_issue"),
        ("llm", "scripted"),
        ("tool", "submit_explanation"),
    ]
    assert '"number": 77' in out and "[FAILED]" in out
    costs = [float(c) for c in re.findall(r"^\s*\d+\..*\$(\d+\.\d+)", out, re.MULTILINE)]
    total = float(re.search(r"Total:.*\$(\d+\.\d+)", out)[1])
    assert total == pytest.approx(sum(costs)) == pytest.approx(0.0005)
    assert total == pytest.approx(db.get_run(run_id)["cost_usd"])
    assert "2 LLM calls" in out and "Status: done" in out


def test_trace_marks_repeats(terminal, run, capsys):
    db.add_step(run["id"], kind="guard", name="search_issues", result="again", was_repeat=True)
    db.finish_run(run)
    cli.main(["trace", run["id"]])
    assert "[REPEAT]" in capsys.readouterr().out


def test_trace_of_a_run_that_never_finished(terminal, run, capsys):
    db.add_step(run["id"], kind="llm", name="m", result="hi", tokens_in=7)
    cli.main(["trace", run["id"]])
    out = capsys.readouterr().out
    assert "Status: running" in out and "1 LLM calls, 7 tokens in" in out


def test_unknown_run_id(terminal):
    with pytest.raises(SystemExit, match="No run"):
        cli.main(["trace", "nope"])


@pytest.fixture(autouse=True)
def keep_test_database(monkeypatch):
    monkeypatch.setattr(cli, "open_database", lambda: None)
