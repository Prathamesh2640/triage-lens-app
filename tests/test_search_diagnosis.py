"""Where a confirmed duplicate is lost, measured without any AI."""

import json

import httpx
import pytest
from conftest import REPO, issue_json

from app import github as gh
from evals import search

PAIR = {"repo": REPO, "issue": 90, "original": 7, "date": "2024-06-01", "title": "Login fails"}


def ranked(position, size=20):
    """A search answer with the original (#7) at this position."""
    numbers = [n for n in range(100, 100 + size)]
    numbers[position - 1] = 7
    return [issue_json(n) for n in numbers]


@pytest.mark.parametrize(
    ("position", "place"), [(1, "shown"), (5, "shown"), (6, "6 to 20"), (20, "6 to 20")]
)
def test_the_place_of_the_original(github, client, position, place):
    github.found = ranked(position)
    row = search.look(client, PAIR)
    assert (row["rank"], search.place(row)) == (position, place)


def test_the_issue_itself_other_repos_and_newer_issues_do_not_count(github, client):
    late = issue_json(12, created_at="2024-06-01T00:00:00Z")
    github.found = [issue_json(90), issue_json(11, repo="evil/x"), late, issue_json(7)]
    row = search.look(client, PAIR)
    assert (row["rank"], row["found"]) == (1, 1)


def test_an_issue_that_is_listed_twice_counts_once(github, client):
    github.found = [issue_json(3), issue_json(3), issue_json(7)]
    assert search.look(client, PAIR)["rank"] == 2


def test_nothing_found_a_miss_and_an_outage_are_told_apart(github, client):
    github.found = []
    assert search.place(search.look(client, PAIR)) == "empty"
    github.found = [issue_json(3)]
    assert search.place(search.look(client, PAIR)) == "not returned"
    github.down = True
    assert search.place(search.look(client, PAIR)) == "unknown"


def test_a_partial_answer_without_the_original_proves_nothing():
    def answer(request):
        return httpx.Response(200, json={"items": [issue_json(3)], "incomplete_results": True})

    transport = httpx.MockTransport(answer)
    with httpx.Client(transport=transport, base_url="https://api.github.com") as fake:
        assert search.place(search.look(fake, PAIR)) == "unknown"


def test_requests_are_counted_with_the_fallback(github, client):
    github.search_status = {"hybrid": 403}
    assert search.look(client, PAIR)["requests"] == 2


def test_a_finished_pair_is_not_searched_again(github, client, tmp_path):
    github.found, saved = [issue_json(7)], tmp_path / "saved.json"
    first = search.measure(client, [PAIR], saved, wait=0)
    count = len(github.requests)
    assert search.measure(client, [PAIR], saved, wait=0) == first
    assert len(github.requests) == count and "It crashes" not in json.dumps(first)


@pytest.mark.parametrize(
    "change", [{"title": "Sign-in fails"}, {"date": "2024-07-01"}, {"original": 8}]
)
def test_an_answer_for_another_question_is_not_used_again(github, client, tmp_path, change):
    github.found, saved = [issue_json(7), issue_json(8)], tmp_path / "saved.json"
    search.measure(client, [PAIR], saved, wait=0)
    count = len(github.requests)
    rows = search.measure(client, [PAIR | change], saved, wait=0)
    assert len(github.requests) > count and len(rows) == 1


def test_answers_of_an_older_search_are_not_used_again(github, client, tmp_path, monkeypatch):
    github.found, saved = [issue_json(7)], tmp_path / "saved.json"
    search.measure(client, [PAIR], saved, wait=0)
    count = len(github.requests)
    monkeypatch.setattr(gh, "clean_query", lambda query: query.lower())
    search.measure(client, [PAIR], saved, wait=0)
    assert len(github.requests) > count


def test_answers_saved_without_their_question_are_not_used_again(github, client, tmp_path):
    github.found, saved = [issue_json(7)], tmp_path / "saved.json"
    old = {"repo": REPO, "issue": 90, "original": 7, "rank": None, "found": 0, "error": None}
    saved.write_text(json.dumps([old | {"requests": 1}]), encoding="utf-8")
    assert [row["rank"] for row in search.measure(client, [PAIR], saved, wait=0)] == [1]


def test_a_removed_pair_leaves_the_report(github, client, tmp_path):
    github.found, saved = [issue_json(7)], tmp_path / "saved.json"
    search.measure(client, [PAIR, PAIR | {"issue": 91}], saved, wait=0)
    assert [row["issue"] for row in search.measure(client, [PAIR], saved, wait=0)] == [90]


@pytest.fixture
def command(github, client, tmp_path, monkeypatch):
    """The command with one pair, and only a GitHub token in the settings."""
    github.found = [issue_json(7)]
    (tmp_path / "pairs.json").write_text(json.dumps([PAIR]), encoding="utf-8")
    monkeypatch.setattr(search, "FOLDER", tmp_path)
    monkeypatch.setattr(search, "WAIT", 0)
    monkeypatch.setattr(search.cli, "load_dotenv", lambda: None)
    monkeypatch.setattr(search.cli, "open_database", lambda: pytest.fail("It needs no database."))
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    def connect(token):
        return httpx.Client(transport=client._transport, base_url="https://api.github.com")

    monkeypatch.setattr(gh, "make_client", connect)
    return search.main


def test_it_needs_only_the_github_token(command, monkeypatch, capsys):
    command(["pairs.json"])
    assert "1 pairs from 1 projects" in capsys.readouterr().out
    monkeypatch.delenv("GITHUB_TOKEN")
    with pytest.raises(SystemExit, match="Missing in .env: GITHUB_TOKEN$"):
        command(["pairs.json"])


def test_a_fresh_round_asks_github_again(command, github, capsys):
    command(["pairs.json"])
    count = len(github.requests)
    command(["pairs.json"])
    assert len(github.requests) == count
    command(["pairs.json", "--fresh"])
    assert len(github.requests) > count


def test_the_report_counts_pairs_and_projects(github, client):
    github.found = ranked(6)
    text = search.report([search.look(client, PAIR)])
    assert "1 pairs from 1 projects" in text and "6 to 20" in text


def test_the_agent_still_gets_five_results(github, client):
    github.found = ranked(6)
    text = gh.search_issues(client, REPO, "login", exclude=90)
    assert text.count("[closed]") == 5 and "#7 " not in text
