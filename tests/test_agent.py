from agno.exceptions import RetryableModelProviderError
from conftest import REPO, explanation

from app import agent, db
from app.models import PRICES, scripted_model


def explain(client, *replies):
    model = scripted_model(lambda turn: replies[turn - 1] if turn <= len(replies) else "bye")
    return agent.explain(REPO, 1, model, client)


def test_explanation_is_saved(client):
    run = explain(client, [("get_issue", {"number": 1})], [explanation()])
    saved = db.get_run(run["id"])
    assert saved["status"] == "done" and saved["result"]["type"] == "bug"
    assert saved["prompt_version"] == agent.EXPLAIN_VERSION and saved["llm_calls"] == 2


def test_no_final_answer_is_stopped(client):
    saved = db.get_run(explain(client, "I am done.")["id"])
    assert (saved["status"], saved["stop_reason"]) == ("stopped", "no_result")


def test_llm_failure_is_saved(client):
    def broken(turn):
        raise ValueError("boom")

    run = agent.explain(REPO, 1, scripted_model(broken), client)
    assert db.get_run(run["id"])["status"] == "error"


def test_crash_outside_the_llm_never_leaves_a_run_running(client, monkeypatch):
    def broken(run, client):
        raise ValueError("boom")

    monkeypatch.setattr(agent, "make_tools", broken)
    saved = db.get_run(explain(client, "x")["id"])
    assert saved["status"] == "error" and "boom" not in saved["result"]["message"]


def test_the_llm_gets_our_prompt(client):
    seen = []
    model = scripted_model(lambda turn: "bye")
    real = model.invoke
    model.invoke = lambda *a, **k: seen.extend(k["messages"]) or real(*a, **k)
    agent.explain(REPO, 1, model, client)
    assert seen[0].content.startswith("You explain GitHub issues")
    assert "#1" in seen[1].content


def failing_first(times):
    """A model whose first replies are malformed, which Agno repeats with a hint."""

    def script(turn):
        if turn <= times:
            raise RetryableModelProviderError(original_error="bad", retry_guidance_message="again")
        return [("get_issue", {"number": 1})] if turn == times + 1 else [explanation()]

    return scripted_model(script)


def test_one_malformed_reply_is_retried_and_counted(client):
    saved = db.get_run(agent.explain(REPO, 1, failing_first(1), client)["id"])
    assert saved["status"] == "done" and saved["llm_calls"] == 3


def test_malformed_replies_forever_end_as_an_error(client):
    saved = db.get_run(agent.explain(REPO, 1, failing_first(99), client)["id"])
    assert saved["stop_reason"] == "bad_reply" and saved["llm_calls"] == 2


def test_reply_without_token_counts_is_still_recorded(client, monkeypatch):
    monkeypatch.setitem(PRICES, "scripted", (1.0, 1.0))
    model = scripted_model(lambda turn: "bye")
    real = model.invoke

    def without_usage(*args, **kwargs):
        response = real(*args, **kwargs)
        response.response_usage = None
        return response

    model.invoke = without_usage
    saved = db.get_run(agent.explain(REPO, 1, model, client)["id"])
    assert saved["stop_reason"] == "no_result" and saved["llm_calls"] == 1
    assert saved["cost_usd"] > 2048 / 1_000_000  # Unknown, so its highest cost is saved.
