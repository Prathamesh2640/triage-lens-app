import pytest
from agno.agent import Agent
from agno.exceptions import RetryableModelProviderError
from agno.metrics import MessageMetrics

from app import db, guards
from app.models import PRICES, build_model, cost_of, scripted_model


def forever(turn):
    return [("missing_tool", {})]


def start(run, script):
    model = guards.guard_model(scripted_model(script), run)
    Agent(model=model, telemetry=False).run("go")
    return model


def test_cost_includes_thinking_tokens():
    usage = MessageMetrics(input_tokens=1_000_000, output_tokens=100_000, reasoning_tokens=100_000)
    # 1M in at $0.30 + 0.2M out at $2.50
    assert cost_of("gemini-3.5-flash-lite", usage) == pytest.approx(0.80)


def test_unknown_model_has_no_silent_zero_price():
    with pytest.raises(KeyError):
        cost_of("mystery", MessageMetrics())


def test_real_model_uses_the_planned_id():
    model = build_model("key")
    assert model.id == "gemini-3.5-flash-lite" and model.timeout
    assert model.max_output_tokens == 2048  # Else one runaway reply has no maximum cost.


def test_endless_model_ends_at_25_calls_with_guards_off(run):
    run["guards_on"] = False
    start(run, forever)
    assert db.totals(run["id"])["llm_calls"] == 25
    assert (run["status"], run["stop_reason"]) == ("stopped", "max_calls")


def test_run_past_60_seconds_is_an_error(run):
    run["started"] -= 61
    start(run, forever)
    assert db.totals(run["id"])["llm_calls"] == 0
    assert run["status"] == "error" and "60 seconds" in run["result"]["message"]


def test_each_llm_call_is_saved(run):
    start(run, lambda turn: "hello" if turn == 2 else [("missing_tool", {"a": 1})])
    first, second = db.get_steps(run["id"])
    assert (first["kind"], first["name"]) == ("llm", "scripted")
    assert first["tokens_in"] == 100 and first["tokens_out"] == 15
    assert first["args"]["messages"] >= 1
    assert "missing_tool" in first["result"] and second["result"] == "hello"


def test_llm_failure_is_short_and_recorded(run, caplog):
    def broken(turn):
        raise ValueError("long provider details")

    start(run, broken)
    assert run["status"] == "error"
    assert run["result"]["message"] == "The AI is not available right now. Please try again later."
    [step] = db.get_steps(run["id"])
    assert step["is_error"] and "long provider details" not in step["result"]
    assert "long provider details" in caplog.text


def test_first_ending_wins(run):
    guards.end_run(run, "done", result={"a": 1})
    guards.end_run(run, "error")
    assert (run["status"], run["result"]) == ("done", {"a": 1})


def use_tools(run, script):
    """Run a scripted model with one search tool. Returns the searches that really ran."""
    ran = []

    def search(query: str) -> str:
        """Search."""
        ran.append(query)
        return f"result {len(ran)}"

    model = guards.guard_model(scripted_model(script), run)
    hooks = [guards.guard_tools(run)]
    Agent(model=model, tools=[search], tool_hooks=hooks, telemetry=False).run("go")
    return ran


def searches(*queries):
    def script(turn):
        return [("search", {"query": queries[turn - 1]})] if turn <= len(queries) else "bye"

    return script


def test_second_identical_call_returns_the_saved_result(run):
    assert use_tools(run, searches("Login bug", "login  bug ")) == ["Login bug"]
    second = [s for s in db.get_steps(run["id"]) if s["kind"] != "llm"][1]
    assert second["kind"] == "guard" and second["was_repeat"]
    assert second["result"].startswith("result 1") and "already did this" in second["result"]


def test_third_identical_call_stops_the_run(run):
    assert use_tools(run, searches("a", "a", "a", "a")) == ["a"]
    assert (run["status"], run["stop_reason"]) == ("stopped", "loop")
    assert db.totals(run["id"])["llm_calls"] == 3
    assert db.get_steps(run["id"])[-1]["kind"] == "guard"


def test_different_searches_are_not_blocked(run):
    assert use_tools(run, searches("a", "b", "c")) == ["a", "b", "c"]


def test_repeats_are_allowed_with_guards_off(run):
    run["guards_on"] = False
    assert use_tools(run, searches("a", "a", "a", "a")) == ["a"] * 4


def test_missing_tool_is_stopped_at_8_calls(run):
    start(run, forever)
    assert db.totals(run["id"])["llm_calls"] == 8
    assert (run["status"], run["stop_reason"]) == ("stopped", "max_calls")


def test_cost_limit_is_passed_by_at_most_one_call(run, monkeypatch):
    monkeypatch.setitem(PRICES, "scripted", (90.0, 0.0))  # $0.009 per call
    start(run, forever)
    assert db.totals(run["id"])["llm_calls"] == 3
    assert (run["status"], run["stop_reason"]) == ("stopped", "cost")


class Unavailable(Exception):
    status_code = 503


class TimedOut(Exception):
    status_code = 502  # What Agno makes of a timeout.


class TimedOutAtGoogle(Exception):
    status_code = 504


@pytest.mark.parametrize(
    ("error", "charged"),
    [
        (TimedOut(), True),
        (TimedOutAtGoogle(), True),
        (RetryableModelProviderError(original_error="bad", retry_guidance_message="x"), True),
        (Unavailable(), False),  # Refused, so nothing was written or charged.
    ],
)
def test_a_call_of_unknown_cost_is_saved_at_its_highest_cost(run, monkeypatch, error, charged):
    monkeypatch.setattr(guards, "RETRY_SECONDS", 0)
    monkeypatch.setitem(PRICES, "scripted", (1.0, 1.0))

    def script(turn):
        raise error

    start(run, script)
    # 2048 tokens of reply, and at least the 2 characters of "go".
    costs = [step["cost_usd"] for step in db.get_steps(run["id"])]
    assert len(costs) == 2 and all((cost >= 2050 / 1_000_000) == charged for cost in costs)


def test_timeouts_reach_the_cost_limit(run, monkeypatch):
    monkeypatch.setattr(guards, "RETRY_SECONDS", 0)
    monkeypatch.setitem(PRICES, "scripted", (0.0, 10.0))  # $0.02 for the longest reply

    def script(turn):
        raise TimedOut

    start(run, script)
    assert db.totals(run["id"])["llm_calls"] == 1 and run["ended"]


def failing(times):
    def script(turn):
        if turn <= times:
            raise Unavailable
        return "hello"

    return script


def test_a_short_outage_is_tried_once_more_and_counted(run, monkeypatch):
    monkeypatch.setattr(guards, "RETRY_SECONDS", 0)
    start(run, failing(1))
    first, second = db.get_steps(run["id"])
    assert first["is_error"] and second["result"] == "hello"
    assert not run["ended"] and db.totals(run["id"])["llm_calls"] == 2


def test_a_longer_outage_ends_the_run_after_two_calls(run, monkeypatch):
    monkeypatch.setattr(guards, "RETRY_SECONDS", 0)
    start(run, failing(9))
    assert run["status"] == "error" and db.totals(run["id"])["llm_calls"] == 2


def test_the_retry_respects_the_call_limit(run, monkeypatch):
    monkeypatch.setattr(guards, "RETRY_SECONDS", 0)
    monkeypatch.setattr(guards, "MAX_LLM_CALLS", 1)
    start(run, failing(1))
    assert db.totals(run["id"])["llm_calls"] == 1 and run["stop_reason"] == "outage"


def test_counting_calls_does_not_read_every_step(client, monkeypatch):
    monkeypatch.setattr(db, "get_steps", lambda run_id: pytest.fail("Read every step."))
    run = db.create_run(
        mode="explain", repo="own/repo", issue_number=1, model="m", prompt_version="v"
    )
    hook = guards.guard_tools(run)
    assert hook("read_file", lambda path: "text", {"path": "a"}) == "text"
    assert hook("read_file", lambda path: "new", {"path": "a"}).startswith("text\n")


class Busy(Exception):
    status_code = 429


def busy(details):
    """Refuses the first call the way Agno passes on a 429 of Google."""

    def script(turn):
        if turn == 1:
            raise Busy from ValueError(details)
        return "hello"

    return script


@pytest.fixture
def naps(monkeypatch):
    found = []
    monkeypatch.setattr(guards.time, "sleep", found.append)
    return found


@pytest.mark.parametrize(
    "details, wait", [("{'retryDelay': '23s'}", 24), ("{}", guards.RETRY_SECONDS)]
)
def test_a_busy_ai_is_asked_once_more_after_the_wait_it_names(run, naps, details, wait):
    start(run, busy(details))
    assert naps == [wait] and not run["ended"]
    assert [bool(step["is_error"]) for step in db.get_steps(run["id"])] == [True, False]


@pytest.mark.parametrize(
    "details", ["{'quotaId': 'RequestsPerDay-FreeTier', 'retryDelay': '5s'}", "'retryDelay': '59s'"]
)
def test_no_retry_that_cannot_help_or_would_be_too_late(run, naps, details):
    run["started"] -= 5
    start(run, busy(details))
    assert naps == [] and run["stop_reason"] == "outage" and "too busy" in run["result"]["message"]
    assert db.totals(run["id"])["llm_calls"] == 1
