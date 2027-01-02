import pytest
from conftest import explanation

from app import cli

LINK = "https://github.com/own/repo/issues/1"
READ = [("get_issue", {"number": 1})]
SEARCH = [("search_issues", {"query": "login"})]


def test_prints_every_part_in_order(terminal, capsys):
    terminal(LINK, replies=[READ, SEARCH, [explanation(related=[2])]])
    out = capsys.readouterr().out
    parts = [
        "Login crashes.",
        "Type: bug",
        "What happens: The app closes.",
        "Expected: Login works.",
        "Affected area: Login",
        "Missing information:\n  - App version",
        "Related issues:\n  - https://github.com/own/repo/issues/2",
        "Run ID: ",
    ]
    places = [out.index(part) for part in parts]
    assert places == sorted(places)


def test_says_when_something_is_not_known(terminal, capsys):
    answer = explanation(expected=None, affected_area=None, missing_info=[])
    terminal(LINK, replies=[READ, [answer]])
    out = capsys.readouterr().out
    assert "Expected: not covered" in out and "Affected area: not covered" in out
    assert "Missing information: none noticed" in out and "Related issues: none found" in out


def test_duplicate_is_shown_with_a_link(terminal, capsys):
    terminal(LINK, replies=[READ, [("get_issue", {"number": 2})], [explanation(duplicate_of=2)]])
    assert "Possible duplicate of: https://github.com/own/repo/issues/2" in capsys.readouterr().out


def test_bad_link_never_reaches_the_llm(terminal, capsys):
    with pytest.raises(SystemExit) as stop:
        terminal("https://example.com/x")
    assert "https://github.com/owner/repo/issues/123" in str(stop.value)


def test_no_arguments_shows_help(terminal):
    with pytest.raises(SystemExit, match="Usage"):
        terminal()


def test_stopped_and_refused_runs_are_explained(terminal, capsys):
    terminal(LINK, replies=["nothing"])
    assert "without giving an answer" in capsys.readouterr().out
    terminal(LINK, replies=[[("cannot_answer", {"reason": "It is spam."})]])
    assert "It is spam." in capsys.readouterr().out


def test_terminal_control_codes_are_removed(terminal, capsys):
    terminal(LINK, replies=[READ, [explanation(summary="Hi\x1b[2J there")]])
    assert "\x1b" not in capsys.readouterr().out


def test_missing_key_is_named_but_no_value_is_shown(monkeypatch):
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    monkeypatch.setenv("GEMINI_API_KEY", "SECRET")
    monkeypatch.setenv("GITHUB_TOKEN", "")
    with pytest.raises(SystemExit) as stop:
        cli.connect()
    assert "GITHUB_TOKEN" in str(stop.value) and "SECRET" not in str(stop.value)


def test_no_suggestion_for_a_repo_that_became_private(terminal, github, capsys):
    terminal(LINK, replies=[READ, [explanation()]])
    run_id = capsys.readouterr().out.split("Run ID: ")[1].strip()
    github.repo, github.requests[:] = {"private": True}, []
    with pytest.raises(SystemExit, match="public"):
        terminal("suggest", run_id)
    assert github.paths == ["/repos/own/repo"]


def test_a_private_repo_is_refused_in_the_terminal_too(terminal, github):
    """It may save to the database of the website, which gives a saved answer to anyone."""
    github.repo = {"private": True}
    with pytest.raises(SystemExit, match="public"):
        terminal("https://github.com/own/repo/issues/1")
    assert github.paths == ["/repos/own/repo"]
    github.down = True
    with pytest.raises(SystemExit, match="unavailable"):
        terminal("https://github.com/own/repo/issues/1")
