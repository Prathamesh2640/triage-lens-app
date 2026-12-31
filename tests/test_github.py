import time

import httpx
import pytest
from conftest import REPO, file_json, issue_json

from app import github as gh
from app.github import (
    GitHubError,
    describe,
    get_issue,
    make_client,
    parse_issue_link,
    read_file,
    search_issues,
)


@pytest.mark.parametrize("end", ["", "/", "#issuecomment-1", "?x=y"])
def test_accepts_issue_links(end):
    assert parse_issue_link(f"https://github.com/own/repo.js/issues/12{end}") == ("own/repo.js", 12)


@pytest.mark.parametrize(
    "link",
    [
        "",
        "hello",
        "https://github.com/own/repo",
        "https://github.com/own/repo/pull/12",
        "https://github.com/own/repo/issues/0",
        "https://github.com/../repo/issues/1",
        "https://evil.com/own/repo/issues/12",
        "https://github.com.evil.com/own/repo/issues/12",
        "https://github.com/own/repo/issues/12abc",
    ],
)
def test_refuses_other_links(link):
    assert parse_issue_link(link) is None


def test_issue_text_is_shortened_and_hides_the_answer(github, client):
    github.issues[1] = issue_json(1, body="x" * 7000)
    text = describe(get_issue(client, REPO, 1))
    assert "Crash on login" in text and "2024-01-02" in text
    assert text.count("x") == 6000
    assert "SECRET" not in text and "99" not in text


def test_issue_without_text(github, client):
    github.issues[1] = issue_json(1, body=None)
    assert "(no description)" in describe(get_issue(client, REPO, 1))


def test_missing_issue_gives_a_plain_message(client):
    with pytest.raises(GitHubError, match="Issue #77 does not exist"):
        get_issue(client, REPO, 77)


def test_moved_issue_is_not_followed_to_another_repo():
    def moved(request):
        return httpx.Response(301, headers={"location": "https://api.github.com/repositories/5"})

    c = httpx.Client(transport=httpx.MockTransport(moved), base_url="https://api.github.com")
    with c, pytest.raises(GitHubError, match="moved"):
        get_issue(c, REPO, 1)


def test_search_skips_the_issue_itself_and_other_repos(github, client):
    github.found = [issue_json(1), issue_json(5, repo="evil/x")]
    github.found += [issue_json(n) for n in range(10, 20)]
    text = search_issues(client, REPO, "login", exclude=1)
    assert [f"#{n} " in text for n in (1, 5, 10, 14, 15)] == [False, False, True, True, False]
    assert "SECRET" not in text


def test_search_with_no_result(github, client):
    github.found = []
    assert search_issues(client, REPO, "login", exclude=1) == "No issues found."


@pytest.mark.parametrize(
    "query",
    [
        "crash repo:evil/x",
        "-repo:own/repo crash",
        'crash OR (org:"evil")',
        "crash NOT repo:own/repo",
    ],
)
def test_search_cannot_leave_the_repo(github, client, query):
    search_issues(client, REPO, query, exclude=1)
    sent = github.requests[0].url.params["q"]
    assert sent.startswith("repo:own/repo is:issue ") and "crash" in sent
    rest = sent.removeprefix("repo:own/repo is:issue ")
    assert not set(rest) & set(':()"')
    assert not {"OR", "NOT", "AND"} & set(rest.split())


def test_search_keeps_error_names(github, client):
    search_issues(client, REPO, "TypeError: bad value", exclude=1)
    assert "TypeError bad value" in github.requests[0].url.params["q"]


def test_empty_search_does_not_call_github(github, client):
    with pytest.raises(GitHubError, match="plain words"):
        search_issues(client, REPO, " :: ", exclude=1)
    assert github.requests == []


def test_refused_hybrid_search_falls_back_once(github, client):
    github.search_status = {"hybrid": 403}
    assert "#2 " in search_issues(client, REPO, "login", exclude=1)
    assert len(github.requests) == 2
    github.search_status = {"hybrid": 403, "normal": 429}
    with pytest.raises(GitHubError, match="limit"):
        search_issues(client, REPO, "login", exclude=1)
    assert len(github.requests) == 4


def test_reads_and_shortens_a_file(github, client):
    github.files["README.md"] = file_json("x" * 9000)
    text = read_file(client, REPO, "/README.md")
    assert text.startswith("x" * 8000 + "\n[") and text.count("x") == 8000


def test_folder_and_missing_file_list_the_names(client):
    assert "guide.md" in read_file(client, REPO, "docs")
    text = read_file(client, REPO, "docs/nope.md")
    assert "does not exist" in text and "guide.md" in text
    assert "docs/" in read_file(client, REPO, "no/such/file.md")


def test_binary_file_is_refused(github, client):
    github.files["a.png"] = file_json("\0\0")
    with pytest.raises(GitHubError, match="not a text file"):
        read_file(client, REPO, "a.png")


@pytest.mark.parametrize("path", ["../../evil/x/contents/a", "docs/../../a", "..\\a", "./a"])
def test_file_path_cannot_leave_the_repo(github, client, path):
    with pytest.raises(GitHubError, match="path"):
        read_file(client, REPO, path)
    assert github.requests == []


def test_strange_path_characters_are_escaped(github, client):
    read_file(client, REPO, "a?ref=x#y")
    assert github.requests[0].url.raw_path == b"/repos/own/repo/contents/a%3Fref%3Dx%23y"


def test_github_failure_is_short_and_keeps_the_token_secret(github, client):
    github.down = True
    with pytest.raises(GitHubError) as error:
        get_issue(client, REPO, 1)
    assert str(error.value) == "GitHub is unavailable. Do not retry this call."


def test_only_get_requests_are_sent(github, client):
    get_issue(client, REPO, 1)
    search_issues(client, REPO, "login", exclude=1)
    read_file(client, REPO, "README.md")
    read_file(client, REPO, "nope.md")
    assert {request.method for request in github.requests} == {"GET"}


def test_real_client_refuses_to_write():
    with make_client("token") as real, pytest.raises(RuntimeError, match="GET"):
        real.post("/repos/own/repo/issues/1/comments", json={"body": "hi"})


def test_the_llm_is_told_when_something_was_cut(github, client):
    assert "[Cut" not in describe(get_issue(client, REPO, 1)) + read_file(client, REPO, "README.md")
    github.issues[1] = issue_json(1, body="y" * 6001)
    github.files["big"] = [{"name": f"f{n}", "type": "file"} for n in range(101)]
    assert "[Cut" in describe(get_issue(client, REPO, 1)) and "[Cut" in read_file(
        client, REPO, "big"
    )


def test_path_below_a_file_does_not_return_that_file(client):
    with pytest.raises(GitHubError, match="does not exist"):
        read_file(client, REPO, "README.md/foo")


@pytest.mark.parametrize("start", ["https://a", "www.", "http://", "https:"])
def test_a_long_run_of_half_links_is_cut_quickly(start):
    """Each start used to read the rest of the text again, so a stranger could keep us busy."""
    text = (start * 30_000)[:30_000] + " end of the text"
    began = time.perf_counter()
    assert gh._shorten(text, 30_010) == text[:30_010]
    assert time.perf_counter() - began < 1
