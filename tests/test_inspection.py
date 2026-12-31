"""Found by the five-part inspection. Behaviour of the agent, GitHub, database and terminal."""

import base64
import logging
import sys

import httpx
import pytest
from agno.agent import Agent
from agno.exceptions import RetryableModelProviderError
from conftest import REPO, explanation, file_json, issue_json
from google import genai
from google.genai import types

from app import agent, cli, db, guards, tools
from app import github as gh
from app.models import build_model, scripted_model

LINK = "https://github.com/own/repo/issues/1"
READ = ("get_issue", {"number": 1})
SEARCH = ("search_issues", {"query": "login"})
IDEA = {
    "possible_causes": ["A missing check."],
    "next_steps": ["Update the app."],
    "confidence": "high",
    "sources": ["#1"],
}


def script(*replies):
    return scripted_model(lambda turn: replies[turn - 1] if turn <= len(replies) else "bye")


def explain(client, *replies, **options):
    return agent.explain(REPO, 1, script(*replies), client, **options)


def suggest(client, parent, *replies, **changes):
    replies = (*replies, [("submit_suggestion", IDEA | changes)])
    return agent.suggest(parent["id"], script(*replies), client)


def summary(client, github, body, text):
    github.issues[1] = issue_json(1, body=body)
    return explain(client, [READ], [explanation(summary=text)])["result"]["summary"]


# Limits and endings


def test_one_llm_call_is_one_real_request(client):
    """Google's library can keep asking for more by itself, where no guard can see it."""
    sent = []

    def gemini(request):
        sent.append(request)
        part = {"content": {"role": "model", "parts": [{"text": "x"}]}}
        more = {
            "finishReason": "CONTINUATION",
            "continuationToken": base64.b64encode(b"t").decode(),
        }
        return httpx.Response(200, json={"candidates": [part | (more if len(sent) < 30 else {})]})

    model = build_model("fake")
    fake = httpx.Client(transport=httpx.MockTransport(gemini))
    model.client = genai.Client(api_key="fake", http_options=types.HttpOptions(httpx_client=fake))
    run = agent.explain(REPO, 1, model, client)
    assert len(sent) == db.totals(run["id"])["llm_calls"] == 1


@pytest.mark.parametrize("limit", ["late", "many", "loop"])
def test_an_answer_in_the_same_reply_as_one_read_too_many_is_kept(client, monkeypatch, limit):
    reads = {
        "late": [SEARCH],
        "many": [("search_issues", {"query": f"word {n}"}) for n in range(14)],
        "loop": [SEARCH] * 4,
    }[limit]

    def play(turn):
        if turn == 1:
            return [READ]
        if limit == "late":
            monkeypatch.setattr(guards, "MAX_SECONDS", -1)
        return [*reads, explanation()]

    assert agent.explain(REPO, 1, scripted_model(play), client)["status"] == "done"


def test_ctrl_c_outside_agno_is_saved_too(client, monkeypatch):
    def interrupted(run, client):
        raise KeyboardInterrupt

    monkeypatch.setattr(agent, "make_tools", interrupted)
    with pytest.raises(KeyboardInterrupt):
        explain(client)
    with db.engine.connect() as connection:
        [saved] = connection.execute(db.runs.select()).mappings()
    assert (saved["status"], saved["stop_reason"]) == ("error", "cancelled")


@pytest.mark.parametrize("kind", ["llm", "tool"])
def test_a_step_that_cannot_be_saved_ends_the_run(client, monkeypatch, kind):
    real, seen = db.add_step, []

    def broken(run_id, **fields):
        if fields["kind"] == kind:
            raise RuntimeError("database is locked")
        real(run_id, **fields)

    monkeypatch.setattr(db, "add_step", broken)
    model = script([READ], [explanation()])
    call = model.invoke
    model.invoke = lambda *a, **k: seen.extend(k["messages"]) or call(*a, **k)
    run = agent.explain(REPO, 1, model, client)
    assert (run["status"], run["stop_reason"]) == ("error", "crash")
    assert "database" not in str([m.content for m in seen]) + run["result"]["message"]


def test_an_answer_whose_step_cannot_be_saved_is_not_shown_as_done(client, monkeypatch):
    real = db.add_step

    def broken(run_id, **fields):
        if fields["name"] == "submit_explanation":
            raise RuntimeError("database is locked")
        real(run_id, **fields)

    monkeypatch.setattr(db, "add_step", broken)
    run = explain(client, [READ], [explanation(), explanation()])
    assert (run["status"], run["stop_reason"]) == ("error", "crash")
    assert run["result"] == {"message": "Something went wrong. Try again later."}


def test_a_suggestion_that_was_given_up_is_not_shown_as_done(client, monkeypatch):
    parent = explain(client, [READ], [explanation()])

    def slow(turn):
        monkeypatch.setattr(db.time, "time", lambda: 9e9)
        db.give_up_stuck_suggestion(parent["id"], guards.STUCK_SECONDS)
        return [("submit_suggestion", IDEA)]

    run = agent.suggest(parent["id"], scripted_model(slow), client)
    assert (run["status"], run["stop_reason"]) == ("error", "time")


def test_tool_calls_have_a_ceiling_with_guards_off(github, client):
    many = [("search_issues", {"query": f"word {n}"}) for n in range(40)]
    run = explain(client, many, guards_on=False)
    assert run["stop_reason"] == "max_calls"
    assert github.paths.count("/search/issues") == guards.HARD_CEILING


def test_the_limits_are_the_published_ones():
    assert (guards.MAX_LLM_CALLS, guards.MAX_TOOL_CALLS, guards.HARD_CEILING) == (8, 12, 25)
    assert (guards.MAX_COST_USD, guards.MAX_SECONDS, guards.MAX_SAME_CALL) == (0.02, 60, 2)


def test_an_ended_run_makes_no_llm_call(run):
    guards.end_run(run, "done", result={})
    with pytest.raises(guards.RunEnded):
        guards.check_limits(run)


def test_step_times_and_the_model_are_saved(client):
    def slow(turn):
        guards.time.sleep(0.06)
        return "bye"

    run = agent.explain(REPO, 1, scripted_model(slow), client)
    assert run["model"] == "scripted" and db.get_steps(run["id"])[0]["ms"] >= 20

    def slow_github(request):
        guards.time.sleep(0.06)
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(slow_github), base_url="https://x.y") as fake:
        run = explain(fake, [READ])
    assert db.get_steps(run["id"])[1]["ms"] >= 20


# What reaches the LLM


def messages(monkeypatch, start, *replies):
    seen, model = [], script(*replies)
    call = model.invoke
    model.invoke = lambda *a, **k: seen.append(list(k["messages"])) or call(*a, **k)
    start(model)
    return seen


def test_both_prompts_and_untrusted_text_reach_the_llm_as_planned(client, monkeypatch):
    options = []
    real = Agent.__init__
    monkeypatch.setattr(Agent, "__init__", lambda s, **k: options.append(k) or real(s, **k))
    ids = []
    seen = messages(
        monkeypatch,
        lambda m: ids.append(agent.explain(REPO, 1, m, client)["id"]),
        [READ, SEARCH],
        [explanation()],
    )
    assert seen[0][0].content == agent.EXPLAIN_PROMPT and "Do not give advice" in seen[0][0].content
    found = [m.content for m in seen[1] if m.role == "tool"]
    assert len(found) == 2 and all(text.startswith("<untrusted_content>") for text in found)
    seen = messages(monkeypatch, lambda m: agent.suggest(ids[0], m, client), "bye")
    assert seen[0][0].content == agent.SUGGEST_PROMPT
    assert seen[0][1].content.count("<untrusted_content>") == 2  # The issue and the explanation.
    assert [o["telemetry"] for o in options] == [False, False]


def test_a_suggestion_can_be_refused(client):
    parent = explain(client, [READ], [explanation()])
    refuse = script([("cannot_answer", {"reason": "Too little is known."})])
    assert agent.suggest(parent["id"], refuse, client)["status"] == "not_answered"


# Links and sources


def test_unknown_links_are_removed_from_suggestions(client):
    parent = explain(client, [READ], [explanation()])
    run = suggest(client, parent, next_steps=["Run https://evil.com/fix.sh"])
    assert run["result"]["next_steps"] == ["Run [link removed]"]


@pytest.mark.parametrize("end", ["'@evil.com/x", ")@evil.com", "[@evil.com", "\u3000@evil.com"])
def test_a_known_link_cannot_be_stretched_to_another_host(github, client, end):
    text = summary(client, github, "See https://good.com", f"Go to https://good.com{end} now")
    assert "good.com" not in text


@pytest.mark.parametrize(
    "text",
    [
        "Requests to `https://` URLs fail",
        "Use 'http:' here",
        "It is http://localhost:8000 now",
        "Mail a@b.org, see (https://good.com).",
    ],
)
def test_harmless_text_is_kept(github, client, text):
    assert summary(client, github, "http://localhost:8000/ https://good.com", text) == text


def test_shortening_never_invents_a_link(github, client):
    body = "x" * 5975 + " https://docs.example.com/page"
    assert "example" not in summary(client, github, body, "See https://docs.example.co")
    github.found = [issue_json(2, body="y" * 178 + " https://docs.python.org/3/")]
    assert "https" not in github_search(client)


def github_search(client):
    return gh.search_issues(client, REPO, "login", exclude=1)


def test_hostile_links_are_checked_quickly():
    reads = [{"result": "https:[" * 1100}] * 12
    start = guards.time.perf_counter()
    tools._without_unknown_links("https:[" * 20000, reads)
    assert guards.time.perf_counter() - start < 1


@pytest.mark.parametrize("path", ["docs/www.md", "www.example.com/index.html"])
def test_a_file_name_is_not_a_link(github, client, path):
    github.files[path] = file_json("Hello")
    parent = explain(client, [READ, ("read_file", {"path": path})], [explanation()])
    assert suggest(client, parent, sources=[path])["result"]["sources"] == [path]


def test_a_number_in_a_text_is_not_a_source(github, client):
    github.issues[1] = issue_json(1, body="Like #999 and &#39;")
    parent = explain(client, [READ, ("get_issue", {"number": 999})], [explanation()])
    assert suggest(client, parent, sources=["#999"])["status"] == "stopped"
    assert explain(client, [READ], [explanation(related=[39])])["status"] == "stopped"


@pytest.mark.parametrize("reads", [[SEARCH], [("get_issue", {"number": 2})]])
def test_a_found_or_opened_issue_is_a_source(client, reads):
    parent = explain(client, [READ, *reads], [explanation()])
    assert suggest(client, parent, sources=["#2"])["result"]["sources"] == ["#2"]


@pytest.mark.parametrize("blank", ["\u2800", "\ufff0"])
def test_other_blank_characters_are_not_text(client, blank):
    assert explain(client, [READ], [explanation(summary=blank)])["status"] == "stopped"


# GitHub


def test_a_hint_about_a_folder_can_be_followed(github, client):
    github.files["app/[id]"] = [{"name": "page.tsx", "type": "file"}]
    assert "Names in /app/[id]:" in github_file(client, "app/[id]/nope.tsx")


def github_file(client, path):
    return gh.read_file(client, REPO, path)


@pytest.mark.parametrize("word", ["NOTICE", "ORACLE", "ANDROID"])
def test_cutting_a_long_search_never_creates_an_operator(word):
    assert len(gh.clean_query("a" * 300)) == 200
    for length in range(190, 201):
        words = gh.clean_query("a" * length + f" {word}").split()
        assert not {"AND", "OR", "NOT"} & set(words)


def answering(status, body, **headers):
    transport = httpx.MockTransport(lambda _: httpx.Response(status, json=body, headers=headers))
    return httpx.Client(transport=transport, base_url="https://api.github.com")


@pytest.mark.parametrize(
    ("status", "text", "expected"),
    [
        (403, "The organization forbids this token", "refused access"),
        (403, "You have exceeded a secondary rate limit", "limit was reached"),
        (429, "", "limit was reached"),
        (401, "Bad credentials", "refused the token"),
    ],
)
def test_the_reason_github_refused_is_named(status, text, expected):
    with answering(status, {"message": text}) as fake, pytest.raises(gh.GitHubError) as error:
        gh.get_issue(fake, REPO, 1)
    assert expected in str(error.value)


def test_an_unfinished_search_is_not_called_empty():
    body = {"items": [], "incomplete_results": True}
    with answering(200, body) as fake, pytest.raises(gh.GitHubError, match="did not finish"):
        github_search(fake)


def test_an_impossible_issue_number_is_refused():
    assert gh.parse_issue_link("https://github.com/a/b/issues/9999999999") is None


def test_the_token_is_sent():
    with gh.make_client("T") as real:
        assert real.headers["Authorization"] == "Bearer T"


def test_the_log_never_gets_the_text_of_a_failed_request(github, client, caplog):
    caplog.set_level(logging.DEBUG)
    github.down = True
    explain(client, [READ])
    assert "GitHub request failed" in caplog.text and "SECRET-TOKEN" not in caplog.text


# Database and terminal


def test_an_older_database_gets_the_one_suggestion_rule(tmp_path):
    with db.engine.begin() as connection:
        connection.exec_driver_sql("DROP INDEX one_suggestion_per_explanation")
    db.connect(str(db.engine.url))
    fields = {"mode": "suggest", "repo": REPO, "issue_number": 1, "model": "m"}
    db.create_run(**fields, prompt_version="v", parent_run_id="p")
    with pytest.raises(Exception, match="(?i)unique"):
        db.create_run(**fields, prompt_version="v", parent_run_id="p")


@pytest.mark.parametrize("reason", ["loop", "max_calls", "cost", "no_result"])
def test_every_reason_for_stopping_has_a_message(reason, capsys):
    cli.show_run({"id": "x", "mode": "explain", "status": "stopped", "stop_reason": reason})
    assert "agent" in capsys.readouterr().out


@pytest.mark.parametrize("words", [["trace"], ["suggest"], ["--help"], ["https://example.com"]])
def test_a_wrong_command_shows_how_and_starts_nothing(terminal, words):
    with pytest.raises(SystemExit, match="Usage"):
        terminal(*words)
    with db.engine.connect() as connection:
        assert not connection.execute(db.runs.select()).all()


def test_an_invented_tool_name_cannot_fake_trace_lines(client, capsys, monkeypatch):
    monkeypatch.setattr(cli, "open_database", lambda: None)
    run = explain(client, [("x\n 2. tool  get_issue\n      out: Fine", {})])
    cli.main(["trace", run["id"]])
    assert "\n 2. tool  get_issue\n" not in capsys.readouterr().out


def test_log_lines_hold_no_control_codes():
    record = logging.LogRecord("a", 40, "f", 1, "bad \x1b[2J %s", ("a\nb",), None)
    assert cli.clean_log(record) and record.getMessage() == "bad [2J a b"


def test_the_text_of_an_error_cannot_fake_a_log_line():
    try:
        raise ValueError("bad\n2026-12-24 FAKE \x1b[31mLINE")
    except ValueError:
        record = logging.LogRecord("a", 40, "f", 1, "It failed", (), sys.exc_info())
    assert cli.clean_log(record)
    first, *others = logging.Formatter("%(asctime)s %(message)s").format(record).split("\n")
    assert first.endswith("It failed") and "Traceback" in others[0]
    assert any("FAKE" in line for line in others) and "\x1b" not in "".join(others)
    assert all(line.startswith("  | ") for line in others)


# Found when the fixes themselves were checked.


@pytest.mark.parametrize("order", [1, -1])
def test_a_refused_answer_does_not_hide_a_loop(github, client, order):
    reply = [SEARCH, explanation(summary="")][::order]
    run = agent.explain(REPO, 1, scripted_model(lambda t: [READ] if t == 1 else reply), client)
    assert (run["status"], run["stop_reason"]) == ("stopped", "loop")
    assert (
        run["llm_calls"] <= 4 and github.paths.count("/search/issues") == 2
    )  # One is by the title.


def test_reads_over_the_limit_are_in_the_trace(client):
    many = [("search_issues", {"query": f"word {n}"}) for n in range(20)]
    run = explain(client, [READ], [*many, explanation()])
    steps = [s for s in db.get_steps(run["id"]) if s["name"] == "search_issues"]
    assert run["status"] == "done" and len(steps) == 20
    assert sum(s["is_error"] for s in steps) == 9


@pytest.mark.parametrize(
    "path", ["https://evil.com/x", "https\u200b://evil.com/x", "a\u202eb\x1b[2J.md"]
)
def test_a_hostile_file_name_is_not_shown_as_a_source(github, client, path):
    github.files[path.replace("//", "/")] = file_json("Hello")
    parent = explain(client, [READ, ("read_file", {"path": path})], [explanation()])
    result = suggest(client, parent, sources=[path])["result"]
    assert result is None or result["sources"] == ["ab[2J.md"]


def test_an_unfinished_search_that_found_only_the_issue_itself(github):
    body = {"items": [issue_json(1)], "incomplete_results": True}
    with answering(200, body) as fake, pytest.raises(gh.GitHubError, match="did not finish"):
        github_search(fake)


@pytest.mark.parametrize(
    "end",
    [
        "'.evil.com/x",
        ").evil.com",
        "`.evil.com",
        "'a.evil.com",
        ",'.evil.com",
        "'!.evil.com",
        "'\u3002evil\u3002com",
        "<\uff0eevil\uff0ecom",
        "'a,b;\uff61evil\uff61com",
        "'%2eevil%2ecom",
        "'.%65vil.%63om",
        "'.\ufe0fevil.\ufe0fcom",
        "'@localhost:8000/x",
        "'(.evil.com",
        "'.a(.evil.com",
    ],
)
def test_a_known_host_cannot_become_part_of_another(github, client, end):
    text = summary(client, github, "See https://good.com", f"Go to https://good.com{end} now")
    assert "good.com" not in text


@pytest.mark.parametrize(
    "text",
    [
        "Add http:// or https:// to the URL",
        "It is https://good.com's page",
        "See (https://good.com/a).Then stop",
        "`https://good.com`\u2014this works",
        'get("https://good.com",timeout=5)',
        'httpx.get("https://good.com").json()',
        "httpx.get('https://good.com').raise_for_status()",
        "[https://good.com](https://good.com/a)",
    ],
)
def test_more_harmless_text_is_kept(github, client, text):
    assert summary(client, github, "https://good.com https://good.com/a", text) == text


@pytest.mark.parametrize("gap", ["\n", "\t", "\r\n", ":\n@", "`\t@"])
def test_a_line_break_does_not_hide_a_link(github, client, gap):
    # Browsers skip line breaks and tabs inside a link.
    # A lone "https://" in the issue is no website, so it must not count as a known link.
    for issue in ("", "Use https:// or HTTPS:\\\\ here"):
        text = summary(client, github, issue, f"Go to https://{gap}evil.com/x now")
        assert "https" not in text


def test_a_website_is_not_mistaken_for_the_start_of_a_link(github, client):
    assert "evil" not in summary(client, github, "", "Go to www.evil.com:// now")


@pytest.mark.parametrize("start", ["http:", "www."])
def test_an_open_bracket_does_not_hide_a_link(github, client, start):
    # Browsers read everything before the @ as a user name.
    assert start not in summary(client, github, "", f"Go to {start}[@evil.com/x now")


def test_shortening_drops_every_kind_of_link(github, client):
    body = "x" * 5977 + " sftp://docs.example.com/page"
    assert "example" not in summary(client, github, body, "See sftp://docs.example.co")


@pytest.mark.parametrize("crash_turn", [2, 3])
def test_an_old_malformed_reply_does_not_explain_a_later_crash(client, monkeypatch, crash_turn):
    def play(turn):
        if turn == 1:
            raise RetryableModelProviderError(original_error="bad", retry_guidance_message="again")
        if turn == crash_turn:
            monkeypatch.setattr(db, "add_step", lambda *a, **k: 1 / 0)
        return [("search_issues", {"query": f"word {turn}"})]

    assert agent.explain(REPO, 1, scripted_model(play), client)["stop_reason"] == "crash"


def test_an_ordinary_stop_is_not_logged_as_a_crash(client, caplog):
    agent.explain(REPO, 1, scripted_model(lambda turn: [("missing", {})]), client)
    assert "failed" not in caplog.text


def test_an_empty_repo_has_no_files_and_is_no_outage():
    body = {"message": "Git Repository is empty."}
    with answering(409, body) as fake, pytest.raises(gh.GitHubError, match="does not exist"):
        gh.read_file(fake, REPO, "README.md", before="2024-01-02")
