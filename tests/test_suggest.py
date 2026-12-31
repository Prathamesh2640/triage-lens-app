import re
import threading
import time

import pytest
import sqlalchemy as sa
from conftest import REPO, explanation

from app import agent, cli, db, guards
from app.models import scripted_model
from app.tools import make_tools

LINK = "https://github.com/own/repo/issues/1"
READ = ("get_issue", {"number": 1})


def suggestion(**changes):
    arguments = {
        "possible_causes": ["A missing check."],
        "next_steps": ["Update the app."],
        "confidence": "medium",
        "sources": ["#1"],
    }
    return ("submit_suggestion", arguments | changes)


def script(*replies):
    return scripted_model(lambda turn: replies[turn - 1] if turn <= len(replies) else "bye")


@pytest.fixture
def parent(client):
    return agent.explain(
        REPO, 1, script([READ], [("read_file", {"path": "README.md"})], [explanation()]), client
    )


def child(parent, **changes):
    fields = {
        "mode": "suggest",
        "repo": REPO,
        "issue_number": 1,
        "model": "m",
        "prompt_version": "v",
    }
    return db.create_run(**fields | {"parent_run_id": parent["id"]} | changes)


def test_suggest_mode_has_its_own_final_tool(parent, client):
    names = [tool.name for tool in make_tools(child(parent), client)]
    assert "submit_suggestion" in names and "submit_explanation" not in names


def test_explaining_alone_creates_no_suggestion(parent):
    assert db.get_suggestion(parent["id"]) is None


def test_prints_the_suggestion(terminal, capsys):
    terminal(LINK, replies=[[READ], [explanation()]])
    run_id = re.search(r"Run ID: (\S+)", capsys.readouterr().out)[1]
    terminal("suggest", run_id, replies=[[suggestion()]])
    out = capsys.readouterr().out
    parts = [
        "not tested fixes",
        "Possible causes:\n  - A missing check.",
        "Next steps:\n  - Update the app.",
        "Confidence: medium",
        "Sources:\n  - https://github.com/own/repo/issues/1",
        "Run ID: ",
    ]
    places = [out.index(part) for part in parts]
    assert places == sorted(places)


def test_the_llm_gets_the_issue_and_the_explanation_without_new_requests(parent, client, github):
    seen, before = [], len(github.requests)
    model = script([suggestion()])
    real = model.invoke
    model.invoke = lambda *a, **k: seen.extend(k["messages"]) or real(*a, **k)
    run = agent.suggest(parent["id"], model, client)
    assert run["status"] == "done" and run["prompt_version"] == agent.SUGGEST_VERSION
    assert "It crashes." in seen[1].content and "Login crashes." in seen[1].content
    assert len(github.requests) == before


@pytest.mark.parametrize("sources", [["#1"], ["1"], ["README.md"], ["/README.md", "#1"]])
def test_sources_from_the_explanation_are_accepted(parent, client, sources):
    run = agent.suggest(parent["id"], script([suggestion(sources=sources)]), client)
    assert run["status"] == "done"
    assert set(run["result"]["sources"]) <= {"#1", "README.md"}


@pytest.mark.parametrize("sources", [["#555"], ["nope.md"], ["https://evil.com"], ["docs"]])
def test_unknown_sources_are_refused(parent, client, sources):
    looked = [("read_file", {"path": "nope.md"}), ("read_file", {"path": "docs"})]
    run = agent.suggest(parent["id"], script(looked, [suggestion(sources=sources)]), client)
    assert run["status"] == "stopped" and run["result"] is None


@pytest.mark.parametrize(
    "changes",
    [
        {"sources": [], "confidence": "medium"},
        {"next_steps": []},
        {"next_steps": ["Update.", "  "]},
        {"possible_causes": [""]},
        {"next_steps": ["x"] * 6},
        {"possible_causes": ["x"] * 4},
        {"confidence": "certain"},
    ],
)
def test_dishonest_or_oversized_suggestions_are_refused(parent, client, changes):
    run = agent.suggest(parent["id"], script([suggestion(**changes)]), client)
    assert run["result"] is None


def test_no_sources_is_fine_with_low_confidence(parent, client):
    run = agent.suggest(parent["id"], script([suggestion(sources=[], confidence="low")]), client)
    assert run["status"] == "done"


def test_asking_twice_returns_the_saved_one_without_an_llm_call(parent, client):
    first = agent.suggest(parent["id"], script([suggestion()]), client)
    model = script([suggestion(next_steps=["Other"])])
    second = agent.suggest(parent["id"], model, client)
    assert second["id"] == first["id"] and second["result"] == first["result"]
    assert model.turn == 0


def test_only_a_finished_explanation_can_be_used(parent, client):
    failed = agent.explain(REPO, 1, script("nothing"), client)
    done = agent.suggest(parent["id"], script([suggestion()]), client)
    for run_id in ("nope", failed["id"], done["id"]):
        model = script([suggestion()])
        with pytest.raises(agent.CannotSuggest):
            agent.suggest(run_id, model, client)
        assert model.turn == 0


def test_a_running_suggestion_blocks_a_second_one(parent, client):
    child(parent)
    model = script([suggestion()])
    with pytest.raises(agent.CannotSuggest, match="already"):
        agent.suggest(parent["id"], model, client)
    assert model.turn == 0


def test_the_database_allows_only_one_of_two_simultaneous_requests(parent):
    gate, results = threading.Barrier(2), []

    def ask():
        gate.wait()
        try:
            results.append(child(parent)["status"])
        except sa.exc.IntegrityError:
            results.append("refused")

    threads = [threading.Thread(target=ask) for _ in range(2)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert sorted(results) == ["refused", "running"]


def test_can_try_again_after_a_failure(parent, client):
    assert agent.suggest(parent["id"], script("nothing"), client)["status"] == "stopped"
    assert agent.suggest(parent["id"], script([suggestion()]), client)["status"] == "done"


def test_can_try_again_when_a_run_is_stuck(parent, client, monkeypatch):
    stuck = child(parent)
    later = time.time() + guards.STUCK_SECONDS + 1
    monkeypatch.setattr(db.time, "time", lambda: later)
    assert agent.suggest(parent["id"], script([suggestion()]), client)["status"] == "done"
    assert db.get_run(stuck["id"])["status"] == "error"
    # The stuck run wakes up late. It must not overwrite anything or crash.
    stuck.update(status="done", result={})
    db.finish_run(stuck)
    assert db.get_run(stuck["id"])["status"] == "error"


def test_a_slow_but_healthy_run_is_not_given_up(parent, client, monkeypatch):
    # The 60 second limit is checked before an LLM call, and that call may take 30 more.
    child(parent)
    later = time.time() + guards.MAX_SECONDS + 40
    monkeypatch.setattr(db.time, "time", lambda: later)
    with pytest.raises(agent.CannotSuggest, match="already"):
        agent.suggest(parent["id"], script([suggestion()]), client)


def test_the_same_guards_apply(parent, client):
    run = agent.suggest(parent["id"], scripted_model(lambda turn: [("missing", {})]), client)
    assert (run["status"], run["stop_reason"]) == ("stopped", "max_calls")
    assert db.get_run(run["id"])["llm_calls"] == 8


def test_trace_works(parent, client, monkeypatch, capsys):
    run = agent.suggest(parent["id"], script([suggestion()]), client)
    monkeypatch.setattr(cli, "open_database", lambda: None)
    cli.main(["trace", run["id"]])
    assert "submit_suggestion" in capsys.readouterr().out


def test_wrong_run_id_is_a_clear_message(terminal):
    with pytest.raises(SystemExit, match="No finished explanation"):
        terminal("suggest", "nope")


def test_a_refused_source_can_be_corrected_in_the_same_run(parent, client):
    replies = [suggestion(sources=["#1", "docs/never-read.md"])], [suggestion()]
    run = agent.suggest(parent["id"], script(*replies), client)
    assert run["status"] == "done" and run["result"]["sources"] == ["#1"]
    assert run["llm_calls"] == 2 and db.get_suggestion(parent["id"])["id"] == run["id"]


def test_a_failed_preparation_leaves_no_running_suggestion(parent, client, monkeypatch):
    def broken(run_id):
        raise RuntimeError("database is gone")

    with monkeypatch.context() as patch:
        patch.setattr(db, "get_steps", broken)
        with pytest.raises(RuntimeError):
            agent.suggest(parent["id"], script([suggestion()]), client)
    assert agent.suggest(parent["id"], script([suggestion()]), client)["status"] == "done"


def test_only_a_stuck_suggestion_is_given_up(parent, client, monkeypatch):
    judge = child(parent, mode="judge")
    later = time.time() + guards.STUCK_SECONDS + 1
    monkeypatch.setattr(db.time, "time", lambda: later)
    agent.suggest(parent["id"], script([suggestion()]), client)
    assert db.get_run(judge["id"])["status"] == "running"
