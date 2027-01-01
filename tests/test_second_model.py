"""The second model, which only the evals use, and rounds that continue on another day."""

import json
import subprocess
import sys

import httpx
import pytest
from agno.metrics import MessageMetrics
from conftest import explanation, issue_json
from test_eval_tools import CASE, READ, SEARCH, folder, script  # noqa: F401

from app import agent, db, models
from evals import run as evals

ANSWER = {
    "id": "x",
    "object": "chat.completion",
    "created": 1,
    "model": "m",
    "choices": [
        {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "hi"}}
    ],
    "usage": {
        "prompt_tokens": 1000,
        "completion_tokens": 300,
        "total_tokens": 1300,
        "completion_tokens_details": {"reasoning_tokens": 200},
    },
}


@pytest.fixture
def groq():
    """The second model with a pretend Groq behind it."""
    model, sent = models.build_groq_model(models.SECOND_MODEL_ID, "fake"), []
    answers = {"status": 200}

    def answer(request):
        sent.append(json.loads(request.content))
        return httpx.Response(answers["status"], json=ANSWER)

    model.http_client = httpx.Client(transport=httpx.MockTransport(answer))
    return model, sent, answers


def test_the_second_model_goes_through_the_same_guard(groq, client):
    model, sent, _ = groq
    run = agent.explain("own/repo", 1, model, client)
    assert run["stop_reason"] == "no_result" and run["llm_calls"] == len(sent) == 1
    assert sent[0]["model"] == models.SECOND_MODEL_ID and sent[0]["max_tokens"] == 2048


def test_the_library_does_not_ask_again_behind_the_guard(groq, client, monkeypatch):
    monkeypatch.setattr(evals.guards, "RETRY_SECONDS", 0)
    model, sent, answers = groq
    answers["status"] = 429
    run = agent.explain("own/repo", 1, model, client)
    assert run["stop_reason"] == "outage" and run["llm_calls"] == len(sent) == 2


def test_thinking_is_not_counted_twice(groq, client):
    model, _, _ = groq
    run = agent.explain("own/repo", 1, model, client)
    price_in, price_out = models.PRICES[models.SECOND_MODEL_ID]
    assert run["tokens_out"] == 300
    assert run["cost_usd"] == pytest.approx((1000 * price_in + 300 * price_out) / 1_000_000)
    usage = MessageMetrics(output_tokens=300, reasoning_tokens=200)
    assert models.tokens_out(models.MODEL_ID, usage) == 500


def test_a_missing_second_key_is_named(monkeypatch):
    monkeypatch.setattr(evals.cli, "load_dotenv", lambda: None)
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with pytest.raises(SystemExit, match="GROQ_API_KEY"):
        evals.cli.connect(models.SECOND_MODEL_ID)


def test_a_round_can_continue_and_keeps_the_newest_result(folder, client, capsys):  # noqa: F811
    cases = [CASE, CASE | {"id": "c2"}, CASE | {"id": "c3", "set": "final"}]
    (folder / "cases.json").write_text(json.dumps(cases), encoding="utf-8")
    good = evals.run_case(CASE, script([READ], [SEARCH], [explanation()]), client, "tuning-1")
    bad = evals.score(CASE | {"id": "c2"}, db.get_run(good["run_id"]), []) | {"outage": True}
    db.add_eval_result("tuning-1", "c2", good["run_id"], bad)
    evals.main(["--resume", "tuning-1"])
    ran = [line.split()[0] for line in capsys.readouterr().out.split("\n\n")[0].splitlines()]
    assert ran == ["c2"]
    rows = evals.rows_of("tuning-1")
    assert [row["case_id"] for row in rows] == ["c1", "c2"]
    assert not rows[1]["outage"] and rows[1]["run_id"] != good["run_id"]


def test_the_second_model_is_used_only_when_asked(folder, monkeypatch):  # noqa: F811
    asked, real = [], evals.cli.connect
    monkeypatch.setattr(evals.cli, "connect", lambda other: asked.append(other) or real())
    evals.main([])
    evals.main(["--second"])
    assert asked == [None, models.SECOND_MODEL_ID]


def test_demo_issues_come_from_the_local_file(folder, monkeypatch):  # noqa: F811
    link = "https://github.com/Prathamesh2640/triage-lens-demo/issues/1"
    (folder / "cases.json").write_text(json.dumps([CASE | {"link": link}]), encoding="utf-8")
    issue = {"number": 1, "title": "Cheap watches", "body": "Buy", "state": "open"}
    issue["created_at"] = "2024-01-01T00:00:00Z"
    (folder / "demo_issues.json").write_text(json.dumps([issue]), encoding="utf-8")
    evals.main([])
    with db.engine.connect() as connection:
        [run] = connection.execute(db.runs.select()).mappings()
    steps = [step for step in db.get_steps(run["id"]) if step["kind"] == "tool"]
    assert "Cheap watches" in steps[0]["result"] and "No issues found" in steps[1]["result"]


def test_a_round_stops_when_the_ai_is_away(folder, groq, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setattr(evals.guards, "RETRY_SECONDS", 0)
    model, sent, answers = groq
    answers["status"] = 429
    cases = [CASE, CASE | {"id": "c2"}]
    (folder / "cases.json").write_text(json.dumps(cases), encoding="utf-8")
    fake = evals.pretend_github([issue_json(1)])
    monkeypatch.setattr(evals.cli, "connect", lambda other: (model, fake))
    evals.main(["--second"])
    assert len(sent) == 2 and "--resume tuning-" in capsys.readouterr().out


def test_the_website_does_not_load_the_second_provider():
    code = "import sys, app.main; sys.exit('openai' in sys.modules)"
    subprocess.run([sys.executable, "-c", code], check=True, cwd=evals.FOLDER.parent)


def test_waiting_for_the_free_tier_is_not_counted_as_time(monkeypatch, client):
    naps, clock = [], [1000.0]
    monkeypatch.setattr(evals, "_ready", {})
    monkeypatch.setattr(evals.guards, "MAX_SECONDS", 60)

    def nap(seconds):
        naps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(evals.time, "sleep", nap)
    monkeypatch.setattr(evals.time, "monotonic", lambda: clock[0])
    model = script([READ], [SEARCH], [explanation()])  # 110 tokens per call
    row = evals.run_case(CASE, evals.spaced(model), client, "b1")
    # 8,000 tokens a minute, so every call needs 0.8 seconds. The first one does not wait.
    assert [nap for nap in naps if nap] == [pytest.approx(110 / 8000 * 60)] * 2
    assert row["status"] == "done" and row["ms"] == 0


def test_the_judge_scores_a_batch_and_is_compared(folder, monkeypatch, client, capsys):  # noqa: F811
    evals.main([])
    batch = capsys.readouterr().out.split()[1]
    [row] = evals.rows_of(batch)
    old = {"facts": 1, "expected": 1, "unsupported": False, "advice": False, "clarity": 2}
    scores = {"explanations": {row["run_id"]: old}, "suggestions": {}}
    (folder / "scores.json").write_text(json.dumps(scores), encoding="utf-8")
    reply = {"facts_found": [1], "unsupported": [], "advice": [], "clarity": 3, "reason": "ok"}
    judge = script(json.dumps(reply))
    monkeypatch.setattr(evals.cli, "connect", lambda other: (judge, client))
    evals.main(["--judge", batch])
    out = capsys.readouterr().out
    assert "same 1/1, judge 1 and existing 1 of 1" in out and "clarity 3, existing 2" in out
    saved = json.loads((folder / "judge_scores.json").read_text("utf-8"))
    assert saved["explanations"][row["run_id"]]["clarity"] == 3 and "scripted" in saved["scored_by"]
    # Asked again, it does not spend another call on what it already scored.
    evals.main(["--judge", batch])
    assert judge.turn == 1
