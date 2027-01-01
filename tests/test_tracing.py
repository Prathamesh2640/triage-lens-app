"""The owner's private dashboard. It must never cost a visitor an answer."""

import json

import httpx
import pytest
from conftest import REPO, explanation

from app import agent, db, tracing
from app.models import scripted_model

REPLIES = [[("read_file", {"path": "README.md"})], [explanation()]]


@pytest.fixture
def sent(monkeypatch):
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "SECRET-KEY")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "https://dashboard.test/")
    calls = []

    def post(url, **request):
        calls.append({"url": url, **request})
        return httpx.Response(200, json={}, request=httpx.Request("POST", url))

    monkeypatch.setattr(tracing.httpx, "post", post)
    return calls


def explain(client):
    return agent.explain(REPO, 1, scripted_model(lambda turn: REPLIES[turn - 1]), client)


def spans_of(call):
    spans = call["json"]["resourceSpans"][0]["scopeSpans"][0]["spans"]
    for span in spans:
        span["attributes"] = {a["key"]: next(iter(a["value"].values())) for a in span["attributes"]}
    return spans


def test_a_run_is_sent_with_all_its_steps(client, sent):
    run = explain(client)
    assert len(sent) == 1
    assert sent[0]["url"] == "https://dashboard.test/api/public/otel/v1/traces"
    assert sent[0]["auth"] == ("pk", "SECRET-KEY") and sent[0]["timeout"] <= 5
    root, *steps = spans_of(sent[0])
    saved = db.get_steps(run["id"])
    assert [s["name"] for s in steps] == [s["name"] for s in saved]
    assert {s["parentSpanId"] for s in steps} == {root["spanId"]}
    assert len({s["spanId"] for s in [root, *steps]}) == len(saved) + 1
    assert {(len(s["traceId"]), len(s["spanId"])) for s in [root, *steps]} == {(32, 16)}
    kinds = [s["attributes"]["langfuse.observation.type"] for s in steps]
    assert kinds == ["tool", "generation", "tool", "generation", "tool"]
    cost = json.loads(steps[1]["attributes"]["langfuse.observation.cost_details"])
    assert cost == {"total": saved[1]["cost_usd"]}
    # The dashboard filters steps on their own, so each one says where it belongs.
    for span in [root, *steps]:
        assert span["attributes"]["langfuse.session.id"] == run["id"]
        assert span["attributes"]["langfuse.environment"] == "local"


def test_steps_follow_each_other_inside_the_run(client, sent):
    explain(client)
    root, *steps = spans_of(sent[0])
    times = [int(s[key]) for s in steps for key in ("startTimeUnixNano", "endTimeUnixNano")]
    assert times == sorted(times)
    starts = [int(s["startTimeUnixNano"]) // 1_000_000 for s in steps]
    assert len(set(starts)) == len(steps)  # Else instant steps change places on the screen.
    assert int(root["startTimeUnixNano"]) <= times[0] and times[-1] <= int(root["endTimeUnixNano"])


def test_a_failed_step_and_a_stopped_run_stand_out(sent, run):
    db.add_step(run["id"], kind="guard", name="get_issue", result="again", was_repeat=True)
    db.add_step(run["id"], kind="tool", name="nope", result="No such tool", is_error=True)
    run.update(status="stopped", stop_reason="loop")
    db.finish_run(run)
    tracing.send(run["id"])
    levels = [s["attributes"]["langfuse.observation.level"] for s in spans_of(sent[0])]
    assert levels == ["ERROR", "WARNING", "ERROR"]


def test_nothing_is_sent_without_keys(client, sent, monkeypatch):
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "")
    assert explain(client)["status"] == "done" and sent == []


@pytest.mark.parametrize("problem", ["down", "refused", "bug"])
def test_a_broken_dashboard_never_costs_the_answer(client, sent, monkeypatch, caplog, problem):
    def post(url, **request):
        if problem == "refused":
            return httpx.Response(401, text="bad key", request=httpx.Request("POST", url))
        raise httpx.ConnectError("no network") if problem == "down" else ZeroDivisionError

    monkeypatch.setattr(tracing.httpx, "post", post)
    assert explain(client)["status"] == "done"
    assert "could not be sent" in caplog.text and "SECRET-KEY" not in caplog.text


def test_a_trace_is_never_made_public(client, sent):
    explain(client)
    assert "public" not in json.dumps(sent[0]["json"])


def test_a_run_that_cannot_be_read_for_the_dashboard_costs_nothing(sent, monkeypatch, caplog):
    def broken(run_id):
        raise RuntimeError("database is gone")

    monkeypatch.setattr(db, "get_run", broken)
    tracing.send("x")
    assert sent == [] and "could not be sent" in caplog.text
