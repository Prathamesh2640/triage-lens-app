"""Finding the original of a duplicate: the first search also uses the title of the issue."""

import threading
import time

from conftest import REPO, issue_json

from app import agent, db
from app import github as gh
from app.models import scripted_model

READ = ("get_issue", {"number": 1})
SEARCH = ("search_issues", {"query": "login"})


def play(client, *replies):
    model = scripted_model(lambda turn: replies[turn - 1] if turn <= len(replies) else "bye")
    return agent.explain(REPO, 1, model, client)


def queries(github):
    return [r.url.params["q"] for r in github.requests if r.url.path == "/search/issues"]


def results(run):
    return [s["result"] for s in db.get_steps(run["id"]) if s["name"] == "search_issues"]


def test_the_first_search_also_looks_for_the_title_of_the_issue(github, client):
    github.issues[1] = issue_json(1, title="Cookies are lost: 0.14.0 (regression)")
    run = play(client, [READ], [SEARCH], [("search_issues", {"query": "session"})])
    *both, last = [q.partition("is:issue ")[2] for q in queries(github)]
    assert sorted(both) == ["Cookies are lost 0.14.0 regression", "login"] and last == "session"
    first, second = results(run)
    assert "title of this issue" in first and "title of this issue" not in second
    # Our own words stand outside the mark for text from strangers.
    assert "Open the most similar" in first.partition("</untrusted_content>")[2]


def test_an_issue_found_twice_is_listed_once(client):
    [found] = results(play(client, [READ], [SEARCH]))
    assert found.count("#2 [closed]") == 1


def test_the_same_words_are_not_searched_twice(github, client):
    same = ("search_issues", {"query": "crash on: LOGIN"})
    [found] = results(play(client, [READ], [same]))
    assert len(queries(github)) == 1
    # The LLM reads exactly what it read when both searches were sent.
    assert "#2 [closed]" in found and "By your words:\nNothing else." in found
    github.found = []
    assert "No issues found." in results(play(client, [READ], [same]))[0]


def test_a_failed_title_search_does_not_hide_the_other_results(github, client):
    real, calls = github.handle, []

    def handle(request):
        calls.append(request)
        if "Crash" in request.url.params.get("q", ""):
            return gh.httpx.Response(503)
        return real(request)

    transport = gh.httpx.MockTransport(handle)
    with gh.httpx.Client(transport=transport, base_url="https://api.github.com") as fake:
        [found] = results(play(fake, [READ], [SEARCH]))
    assert "#2 [closed]" in found


def test_an_excerpt_shows_the_problem_and_not_the_form(github, client):
    form = "### Checklist\n<!-- Tick\nall -->\n- [x] I searched\n* [ ] Latest\n\n### Bug\n"
    github.found = [issue_json(2, body=form + "Cookies are lost. " + "x" * 900)]
    [found] = results(play(client, [READ], [SEARCH]))
    assert "\n  Cookies are lost. xxx" in found and 550 < found.count("x") < 650
    short = gh.search_issues(client, REPO, "login", exclude=1)
    assert short.count("x") < 200


def test_a_hostile_form_cannot_slow_the_search_down(github, client):
    body = "<!--" * 16_000 + "\n" + " \t" * 16_000 + "\n" + "- [x] " * 10_000
    github.found = [issue_json(n, body=body) for n in range(2, 22)]
    start = time.monotonic()
    gh.search_issues(client, REPO, "login", exclude=1)
    assert time.monotonic() - start < 1


def test_a_link_that_is_cut_early_is_dropped(github, client):
    comment = "<!--" + "x" * (gh.MAX_BODY - 27) + "-->"
    github.found = [issue_json(2, body=f"{comment} See https://example.com/page")]
    assert "example" not in gh.search_issues(client, REPO, "login", exclude=1)


def test_a_failed_search_does_not_hide_what_the_title_found(github, client):
    real = github.handle

    def handle(request):
        if "login" in request.url.params.get("q", "").split():
            return gh.httpx.Response(503)
        return real(request)

    github.issues[1] = issue_json(1, title="Crash at start")
    transport = gh.httpx.MockTransport(handle)
    with gh.httpx.Client(transport=transport, base_url="https://api.github.com") as fake:
        [found] = results(play(fake, [READ], [SEARCH]))
        assert "#2 [closed]" in found and "This search failed. GitHub is unavailable." in found
        github.found = []
        [found] = results(play(fake, [READ], [SEARCH]))  # Nothing to keep, so it is an error.
    assert found == "GitHub is unavailable. Do not retry this call."


def test_the_two_first_searches_run_at_the_same_time(github, client):
    both, real = threading.Barrier(2, timeout=5), github.handle

    def handle(request):
        if request.url.path == "/search/issues":
            both.wait()  # Fails unless the other search is on its way too.
        return real(request)

    transport = gh.httpx.MockTransport(handle)
    with gh.httpx.Client(transport=transport, base_url="https://api.github.com") as fake:
        [found] = results(play(fake, [READ], [SEARCH]))
    assert "By the title of this issue:\n#2" in found and "By your words:\nNothing else." in found
