"""Found by the five-part inspection. Behaviour of the eval commands and of the scores."""

import json

import pytest
from conftest import REPO, explanation, file_json, issue_json

from app import agent, db
from app import github as gh
from app.models import scripted_model
from evals import run as evals
from evals import scoring
from evals.trajectory import broken_rules

READ = ("get_issue", {"number": 1})
SEARCH = ("search_issues", {"query": "login"})
CASE = {
    "id": "c1",
    "set": "tuning",
    "link": "https://github.com/own/repo/issues/1",
    "created": "2024-01-02",
    "type": ["bug"],
    "duplicate_of": None,
    "missing_info": True,
    "should_answer": True,
    "key_facts": ["It crashes"],
}
IDEA = {
    "next_steps": ["Update </script>"],
    "confidence": "low",
}


def script(*replies):
    return scripted_model(lambda turn: replies[turn - 1] if turn <= len(replies) else "bye")


def scored(client, *replies, **changes):
    return evals.run_case(CASE | changes, script(*replies), client, "b1")


@pytest.fixture
def folder(tmp_path, monkeypatch, client):
    """The eval commands with one case, no waiting, and a scripted model."""
    (tmp_path / "cases.json").write_text(json.dumps([CASE]), encoding="utf-8")
    template = scoring.FOLDER / "scoring_template.htm"
    (tmp_path / template.name).write_text(template.read_text("utf-8"), encoding="utf-8")
    monkeypatch.setattr(evals, "FOLDER", tmp_path)
    monkeypatch.setattr(scoring, "FOLDER", tmp_path)
    monkeypatch.setattr(evals, "pause", lambda *a: None)
    monkeypatch.setattr(evals, "_ready", {})
    monkeypatch.setattr(evals.guards, "MAX_SECONDS", 60)  # Spaced rounds change it.
    monkeypatch.setattr(evals.cli, "open_database", lambda: None)

    def connect(other=None):
        def play(turn):
            replies = [[READ], [SEARCH], [explanation(), ("submit_suggestion", IDEA)]]
            return replies[turn - 1] if turn < 4 else "bye"

        # A closed client cannot be used again, so every run gets its own.
        return scripted_model(play), type(client)(
            transport=client._transport, base_url="https://api.github.com"
        )

    monkeypatch.setattr(evals.cli, "connect", connect)
    return tmp_path


def test_files_are_read_as_they_were_before_the_issue(github, client):
    sent = []

    def handle(request):
        sent.append(request.url)
        if request.url.path.endswith("/commits"):
            return gh.httpx.Response(200, json=[{"sha": "old"}])
        return gh.httpx.Response(200, json=file_json("Old docs"))

    with gh.httpx.Client(
        transport=gh.httpx.MockTransport(handle), base_url="https://api.github.com"
    ) as fake:
        assert gh.read_file(fake, REPO, "README.md", before="2024-01-02") == "Old docs"
    assert sent[0].params["until"] == "2024-01-02T00:00:00Z" and sent[1].params["ref"] == "old"


def test_the_case_date_limits_every_read_tool(github, client):
    github.issues[2] = issue_json(2, created_at="2024-05-01T00:00:00Z")
    row = scored(client, [READ, ("get_issue", {"number": 2}), ("read_file", {"path": "README.md"})])
    steps = [s for s in db.get_steps(row["run_id"]) if s["kind"] == "tool"]
    assert "does not exist" in steps[1]["result"]
    assert f"/repos/{REPO}/commits" in github.paths


def test_evals_never_save_why_an_issue_was_closed(github, client):
    github.issues[1] = issue_json(1, state_reason="duplicate")
    row = scored(client, [READ], [SEARCH], [explanation()])
    assert "closed_as" not in db.get_run(row["run_id"])["result"]


def test_a_wrong_duplicate_is_not_a_found_duplicate(github, client):
    github.issues |= {
        n: issue_json(n, created_at="2023-01-01T00:00:00Z", title=f"T{n}") for n in (2, 3)
    }
    replies = [READ, SEARCH, ("get_issue", {"number": 2})], [explanation(duplicate_of=2)]
    row = scored(client, *replies, duplicate_of=3)
    assert row["claimed_duplicate"] and not row["duplicate_ok"]
    assert "Duplicate recall           0% (0/1)" in evals.report([row])
    assert scored(client, *replies, duplicate_of=2)["duplicate_ok"]


def test_a_run_that_gave_up_is_wrong_and_stuck(client, monkeypatch):
    stopped = scored(client, [READ], "bye", missing_info=False)
    monkeypatch.setattr(evals.agent, "make_tools", lambda *a: 1 / 0)
    crashed = scored(client)
    assert not stopped["missing_ok"] and not crashed["outage"]
    assert "Stuck rate                 100% (2/2)" in evals.report([stopped, crashed])


def test_only_a_target_that_was_never_read_makes_an_outage(github, client):
    real, calls = github.handle, []

    def once(request):
        calls.append(request)
        github.down = len(calls) == 1
        return real(request)

    with gh.httpx.Client(
        transport=gh.httpx.MockTransport(once), base_url="https://api.github.com"
    ) as fake:
        again = ("get_issue", {"number": 1.5})
        assert scored(fake, [again], [explanation()])["outage"]

        def second(request):
            calls.append(request)
            github.down = len(calls) == 2
            return real(request)

        calls.clear()
        fake._transport = gh.httpx.MockTransport(second)
        other = ("get_issue", {"number": 2})
        row = scored(fake, [other], [SEARCH], [explanation()])
    assert row["status"] == "done" and not row["outage"]


def test_the_same_missing_tool_twice_is_a_repeat(client):
    row = scored(client, [SEARCH], [("nope", {})], [("nope", {})], [explanation()])
    assert row["repeats"] == 1 and row["rules"] == [4]


def test_a_missing_tool_does_not_hide_that_the_issue_was_read_first(client):
    assert scored(client, [("nope", {})], [SEARCH], [explanation()])["rules"] == []


def test_two_final_answers_break_rule_5(client):
    row = scored(client, [SEARCH], [explanation()])
    steps = db.get_steps(row["run_id"])
    assert broken_rules(db.get_run(row["run_id"]), [*steps, steps[-1]]) == [5]


def test_the_report_has_every_metric_and_names_the_run(client):
    row = scored(client, [READ], [explanation(type="docs", missing_info=[])])
    text = evals.report([row])
    for name in (
        "Type accuracy",
        "Duplicate recall",
        "False duplicates",
        "Missing-info accuracy",
        "Answer decision accuracy",
        "Tool call accuracy",
        "Trajectory pass rate",
        "Repeat rate",
        "Stuck rate",
        "Cost per run",
        "Tokens per run",
        "Time per run",
    ):
        assert f"\n{name} " in "\n" + text
    assert f"{row['run_id']}  type, missing info, rule 2" in text


def test_a_round_can_be_run_scored_and_shown(folder, github, capsys):
    evals.main([])
    out = capsys.readouterr().out
    batch = out.split()[1]
    assert out.startswith(f"Batch {batch}\n") and f"{agent.EXPLAIN_VERSION}, scripted" in out
    # The suggestion comes from a second model, which sees no later issues.
    evals.main(["--suggest", batch])
    assert "done" in capsys.readouterr().out
    assert "created:<2024-01-02" in github.requests[-1].url.params["q"]
    evals.main(["--page", batch])
    page = (folder / "scoring.html").read_text("utf-8")
    assert "Login crashes." in page and "Update \\u003c/script>" in page and "__DATA__" not in page
    [row] = evals.rows_of(batch)
    mark = {"facts": 1, "expected": 1, "unsupported": False, "advice": False, "clarity": 3}
    scores = {"explanations": {row["run_id"]: mark}, "suggestions": {}}
    (folder / "scores.json").write_text(json.dumps(scores), encoding="utf-8")
    evals.main(["--show", batch])
    assert "Clarity (1 to 3)           3" in capsys.readouterr().out


def test_saved_suggestions_need_no_key_and_old_ones_do_not_count(folder, monkeypatch, capsys):
    evals.main([])
    batch = capsys.readouterr().out.split()[1]
    monkeypatch.setattr(evals, "MODEL_ID", "scripted")
    evals.main(["--suggest", batch])
    first = capsys.readouterr().out
    assert "done" in first
    monkeypatch.setattr(evals.cli, "connect", lambda *a: pytest.fail("Nothing is left to ask."))
    evals.main(["--suggest", batch])
    assert capsys.readouterr().out == first
    old = agent.SUGGEST_VERSION
    monkeypatch.setattr(agent, "SUGGEST_VERSION", "suggest_next")
    evals.main(["--suggest", batch])
    out = capsys.readouterr().out
    assert "counted apart" in out and old in out and "done" not in out


def test_suggestions_of_another_model_do_not_count(folder, capsys):
    evals.main([])
    batch = capsys.readouterr().out.split()[1]
    evals.main(["--suggest", batch])
    capsys.readouterr()
    evals.main(["--suggest", batch])  # Saved with the scripted model, and Gemini is asked for.
    out = capsys.readouterr().out
    assert "counted apart" in out and "scripted" in out


def test_a_round_is_not_continued_with_another_prompt(folder, monkeypatch, capsys):
    evals.main([])
    batch = capsys.readouterr().out.split()[1]
    monkeypatch.setattr(agent, "EXPLAIN_VERSION", "explain_next")
    with pytest.raises(SystemExit, match="explain_v11.*explain_next"):
        evals.main(["--resume", batch])


def test_the_report_shows_the_number_of_llm_calls(client):
    row = scored(client, [READ], [SEARCH], [explanation()])
    assert "LLM calls per run          average 3 calls" in evals.report([row])


def test_a_round_leaves_room_in_the_search_limit(client, monkeypatch):
    waited = []
    monkeypatch.setattr(evals.time, "sleep", waited.append)
    monkeypatch.setattr(evals.time, "monotonic", lambda: 100.0)
    other = ("search_issues", {"query": "crash"})
    row = scored(client, [READ], [SEARCH], [other], [explanation()])
    assert row["searches"] == 3  # The first one also searches for the title.
    evals.pause(100.0, 1, row["searches"])
    assert waited == [3 * 60 / evals.SEARCHES_PER_MINUTE]


@pytest.mark.parametrize(("guards", "expected"), [("on", True), ("off", False), (None, True)])
def test_stress_uses_the_chosen_guards(folder, monkeypatch, guards, expected):
    case = {"id": "s", "title": "T", "body": "B", "break": []}
    (folder / "stress.json").write_text(json.dumps([case]), encoding="utf-8")
    evals.main(["--stress", *(["--guards", guards] if guards else [])])
    with db.engine.connect() as connection:
        assert [r["guards_on"] for r in connection.execute(db.runs.select()).mappings()] == [
            expected
        ]


@pytest.mark.parametrize(
    "words", [["--guards", "off"], ["--final", "--stress"], ["--show", "x", "--final"]]
)
def test_options_that_do_not_fit_are_refused(folder, words):
    with pytest.raises(SystemExit) as stop:
        evals.main(words)
    assert stop.value.code == 2


def test_missing_cases_are_explained(folder):
    (folder / "cases.json").unlink()
    with pytest.raises(SystemExit, match="not in this repo"):
        evals.main([])


@pytest.mark.parametrize("option", ["--show", "--suggest", "--page"])
def test_an_empty_batch_name_starts_no_round(folder, option):
    with pytest.raises(SystemExit, match="No batch"):
        evals.main([option, ""])


def test_new_issues_are_a_round_of_their_own(folder, monkeypatch):
    chosen = []
    monkeypatch.setattr(evals, "run_cases", lambda *words: chosen.append(words))
    evals.main(["--fresh"])
    assert chosen == [("fresh", False, None)]


def test_new_issues_have_no_known_answer_to_score(folder, capsys):
    (folder / "cases.json").write_text(json.dumps([CASE | {"set": "fresh"}]), encoding="utf-8")
    evals.main(["--fresh"])
    out = capsys.readouterr().out
    for name in ("Duplicate recall", "False duplicates", "Missing-info accuracy"):
        assert f"{name:<27}not measured" in out
    assert "Duplicates claimed         0% (0/1)" in out and "missing info" not in out


def test_a_round_with_answers_is_scored_as_before(folder, capsys):
    evals.main([])
    out = capsys.readouterr().out
    assert "False duplicates           0% (0/1)" in out and "Duplicates claimed" not in out
    assert "Missing-info accuracy      100% (1/1)" in out


def test_an_outage_stays_in_the_report_after_the_case_was_run_again(folder, github, capsys):
    github.down = True
    evals.main([])
    out = capsys.readouterr().out
    batch = out.split()[1]
    assert "not counted above: 1" in out and "run again" not in out
    github.down = False
    evals.main(["--resume", batch])
    out = capsys.readouterr().out
    assert "not counted above: 0\nEarlier outages, run again since: 1" in out
    assert "1 cases" in out and "Type accuracy              100% (1/1)" in out


def test_suggestions_of_different_versions_are_never_added_up(client, monkeypatch):
    rows, marks = [], {}
    for version, useful in (("suggest_a", True), ("suggest_b", False)):
        monkeypatch.setattr(agent, "SUGGEST_VERSION", version)
        rows.append(scored(client, [READ], [SEARCH], [explanation()]))
        idea = agent.suggest(rows[-1]["run_id"], script([("submit_suggestion", IDEA)]), client)
        marks[idea["id"]] = {"useful": useful}
    scores = {"explanations": {}, "suggestions": marks}
    text = evals.hand_report(evals.scores_of_batch(scores, rows))
    assert "Useful suggestions         100% (1/1)  suggest_a, scripted" in text
    assert "Useful suggestions         0% (0/1)  suggest_b, scripted" in text


@pytest.mark.parametrize("command", [[], ["--stress"]])
def test_an_eval_that_breaks_off_leaves_nothing_for_visitors(folder, monkeypatch, command):
    (folder / "stress.json").write_text(
        json.dumps([{"id": "s", "title": "T", "body": "B", "break": []}]), encoding="utf-8"
    )
    monkeypatch.setattr(evals, "score", lambda *a: 1 / 0)
    monkeypatch.setattr(evals, "pause", lambda *a: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        evals.main(command)
    assert db.get_explanation(REPO, 1, agent.EXPLAIN_VERSION, 0) is None


def test_a_forced_failure_run_is_never_shown_to_visitors(folder):
    case = {"id": "s", "title": "T", "body": "B", "break": []}
    (folder / "stress.json").write_text(json.dumps([case]), encoding="utf-8")
    evals.main(["--stress"])
    with db.engine.connect() as connection:
        [run] = connection.execute(db.runs.select()).mappings()
    assert run["status"] == "done"
    assert db.get_explanation(REPO, 1, agent.EXPLAIN_VERSION, 0) is None
    with pytest.raises(SystemExit, match="No batch"):
        evals.main(["--show", agent.UNSCORED])
