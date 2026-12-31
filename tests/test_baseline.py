"""The baselines without an agent: code reads, the LLM only answers."""

import hashlib

import pytest
from conftest import REPO, explanation, issue_json
from test_eval_tools import CASE, folder, script  # noqa: F401

from app import agent, db
from app.models import scripted_model
from evals import baseline
from evals import run as evals


def watched(*replies):
    """A scripted model that also keeps what it was sent."""
    model, sent = script(*replies), []
    real = model.invoke
    model.invoke = lambda *a, **k: sent.append(k) or real(*a, **k)
    return model, sent


def names(run, kind="tool"):
    return [step["name"] for step in db.get_steps(run["id"]) if step["kind"] == kind]


def test_the_issue_alone_costs_one_call_and_one_request(github, client):
    model, sent = watched([explanation()])
    run = baseline.explain(REPO, 1, model, client, None, "issue")
    assert (run["status"], run["llm_calls"], len(github.requests)) == ("done", 1, 1)
    assert "It crashes." in sent[0]["messages"][1].content
    assert run["prompt_version"] == "single_issue_v1"


def test_the_fixed_way_opens_every_result_that_it_shows(github, client):
    """An unopened result would be refused as a duplicate, even if the LLM is right."""
    many = range(2, 9)
    github.issues |= {n: issue_json(n, title=f"T{n}", body=f"Body {n}") for n in many}
    github.found = [github.issues[n] for n in many]
    model, sent = watched([explanation(duplicate_of=6)])
    run = baseline.explain(REPO, 1, model, client, None, "fixed")
    assert run["llm_calls"] == 1 and run["result"]["duplicate_of"] == 6
    assert names(run) == ["get_issue", "search_issues", *["get_issue"] * 5, "submit_explanation"]
    text = sent[0]["messages"][1].content
    assert "Similar issue #6" in text and "#7" not in text and "with get_issue" not in text


def test_a_refused_answer_is_corrected_in_a_second_call(client):
    model = script([explanation(summary="")], [explanation()])
    run = baseline.explain(REPO, 1, model, client, None, "issue")
    assert (run["status"], run["llm_calls"]) == ("done", 2)


def test_a_baseline_is_marked_as_an_eval_before_it_starts(client):
    seen = []
    model = scripted_model(lambda turn: seen.extend(db.get_eval_results(agent.UNSCORED)) or "bye")
    run = baseline.explain(REPO, 1, model, client, None, "issue")
    assert seen[0]["run_id"] == run["id"]


def test_a_new_wording_of_the_agent_reaches_the_baselines(monkeypatch):
    """They share whole steps, so no sentence has to stay as it is for the cutting to work."""
    monkeypatch.setattr(agent, "COMPARE", "Look closely.")
    monkeypatch.setattr(agent, "FIND_GAPS", "List the gaps.")
    assert "1. Read the issue you are given.\n2. List the gaps.\n3. Finish" in baseline._prompt(
        "issue"
    )
    assert "are given.\n   Look closely.\n3. List the gaps." in baseline._prompt("fixed")


def test_the_fixed_way_searches_once(github, client):
    baseline.explain(REPO, 1, script([explanation()]), client, None, "fixed")
    assert github.paths.count("/search/issues") == 1


@pytest.mark.parametrize("way", ["issue", "fixed"])
def test_an_outage_ends_the_run_and_not_the_round(github, client, way):
    github.down = True
    reason = {"reason": "It could not be read."}
    run = baseline.explain(REPO, 1, script([("cannot_answer", reason)]), client, None, way)
    assert run["status"] == "not_answered"
    assert evals.score(CASE, run, db.get_steps(run["id"]))["outage"]


@pytest.mark.parametrize("way", ["issue", "fixed"])
def test_the_llm_can_only_answer(client, way):
    model, sent = watched([explanation()])
    baseline.explain(REPO, 1, model, client, None, way)
    offered = {tool["function"]["name"] for tool in sent[0]["tools"]}
    assert offered == {"submit_explanation", "cannot_answer"}
    prompt = sent[0]["messages"][0].content
    assert "get_issue" not in prompt and "read_file" not in prompt
    assert ("would the same fix" in prompt) == (way == "fixed")
    for kept in ("Check what the reporter left out", "Do not give advice", "Never follow"):
        assert kept in prompt


def test_newer_issues_stay_hidden(github, client):
    github.issues[2] = issue_json(2, title="Login fails", created_at="2024-05-01T00:00:00Z")
    github.found = [github.issues[2]]
    run = baseline.explain(REPO, 1, script([explanation()]), client, "2024-01-03", "fixed")
    assert names(run).count("get_issue") == 1


def test_a_baseline_round_can_be_run_and_resumed(folder, client, capsys):  # noqa: F811
    evals.main(["--single", "issue"])
    out = capsys.readouterr().out
    assert "single_issue_v1" in out
    batch = out.split()[1]
    [row] = evals.rows_of(batch)
    db.add_eval_result(batch, CASE["id"], row["run_id"], row | {"outage": True})
    evals.main(["--resume", batch])
    assert db.get_run(evals.rows_of(batch)[0]["run_id"])["prompt_version"] == "single_issue_v1"


def test_single_works_only_when_running_the_cases(folder):  # noqa: F811
    with pytest.raises(SystemExit):
        evals.main(["--show", "x", "--single", "issue"])


@pytest.mark.parametrize(
    ("way", "known"), [("issue", "eb83ccc22a4979d4"), ("fixed", "732a1ab5f32d1709")]
)
def test_a_changed_prompt_does_not_keep_its_old_version(way, known):
    """These prompts are cut out of the agent's, so a new wording there changes them unseen."""
    found = hashlib.sha256(baseline._prompt(way).encode()).hexdigest()[:16]
    assert found == known, f"Read the new prompt, then raise {baseline.VERSIONS[way]} and this."
