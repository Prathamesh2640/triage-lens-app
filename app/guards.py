"""Limits that hold whatever the LLM does: checks before LLM calls and around tool calls."""

import json
import logging
import re
import time
import unicodedata
from collections.abc import Callable

from agno.exceptions import RetryableModelProviderError, StopAgentRun
from agno.models.base import Model
from pydantic import ValidationError

from app import db
from app.github import GitHubError
from app.models import cost_of, highest_cost, tokens_out

log = logging.getLogger(__name__)

HARD_CEILING = 25  # LLM calls. Applies even when guards are off.
MAX_SECONDS = 60
# The time limit is checked before an LLM call, so a healthy run can pass it by one LLM call
# (30 seconds) and its tool calls. Only after that is a run surely dead.
STUCK_SECONDS = 150
RETRY_SECONDS = 3  # Wait before the one retry when the LLM provider is briefly down.
# Gemini says in a 429 how long to wait, as in 'retryDelay': '23s'.
RETRY_DELAY = re.compile(r"retryDelay\W+(\d+)")
MAX_LLM_CALLS = 8
# One LLM reply can ask for many tools. Reads and tries at a final answer are counted apart, so
# many reads never block the answer.
MAX_TOOL_CALLS = 12
MAX_COST_USD = 0.02
MAX_SAME_CALL = 2  # The next identical call stops the run.
REPEAT_NOTE = "You already did this. Use the result or try something different."
STOP_NOTE = "Stopped: the same call was made again and again."
NO_TOOL = "This tool does not exist."
FINAL_TOOLS = ("submit_explanation", "submit_suggestion", "cannot_answer")
# Characters that show nothing but are not in the Unicode categories Cc and Cf.
BLANKS = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2065\u2800\u3164\ufe00-\ufe0f\uffa0\ufff0-\ufff8"
    "\U000e0000-\U000e0fff]"
)


class Refused(Exception):
    """A final answer that breaks a rule. Its text tells the LLM what to correct."""


class RunEnded(Exception):
    """Raised before an LLM call. Agno then ends the run without calling the LLM."""


def without_hidden_characters(text: str) -> str:
    """Drop control and invisible characters. They can rewrite a terminal or hide a link."""
    text = BLANKS.sub("", text)
    return "".join(
        c for c in text if c in "\n\t" or unicodedata.category(c) not in ("Cc", "Cf", "Cs")
    )


def end_run(
    run: dict, status: str, stop_reason: str | None = None, result: dict | None = None
) -> None:
    if not run["ended"]:
        run.update(ended=True, status=status, stop_reason=stop_reason, result=result)


def _is_late(run: dict, wait: float = 0) -> bool:
    return time.monotonic() + wait - run["started"] > MAX_SECONDS


def _limit_reached(run: dict) -> str | None:
    """The stop_reason of the first limit that forbids another LLM call."""
    if _is_late(run):
        return "time"
    used = db.totals(run["id"])
    if run["guards_on"] and used["cost_usd"] >= MAX_COST_USD:
        return "cost"
    if used["llm_calls"] >= (MAX_LLM_CALLS if run["guards_on"] else HARD_CEILING):
        return "max_calls"
    return None


def _end_at_limit(run: dict, reason: str) -> None:
    if reason == "time":
        message = f"This took longer than {MAX_SECONDS} seconds. Try again later."
        end_run(run, "error", reason, {"message": message})
    else:
        end_run(run, "stopped", reason)


def check_limits(run: dict) -> None:
    if run["ended"]:
        raise RunEnded("The run has already ended.")
    if reason := run.get("over") or _limit_reached(run):
        _end_at_limit(run, reason)
        raise RunEnded(f"A limit was reached: {reason}.")


def _is_outage(error: Exception) -> bool:
    code = getattr(error, "status_code", None) or 0
    return code == 429 or code >= 500  # Agno reports timeouts and lost connections as 502.


def _retry_wait(error: Exception) -> float | None:
    """Seconds to wait before asking once more, or None if that would not help."""
    if not _is_outage(error):
        return None
    if getattr(error, "status_code", None) != 429:
        return RETRY_SECONDS
    details = str(error.__cause__)  # Agno keeps only the short text, and Google's error below it.
    if "PerDay" in details:  # Used up until tomorrow.
        return None
    delay = RETRY_DELAY.search(details)
    return max(RETRY_SECONDS, int(delay[1]) + 1 if delay else 0)


def guard_model(model: Model, run: dict, tool_names: set[str] | None = None) -> Model:
    """Replace model.invoke, the one function Agno uses for every LLM call (retries too)."""
    call_llm = model.invoke

    def guarded_invoke(*args, may_retry=True, **kwargs):
        check_limits(run)
        messages = kwargs["messages"]
        step = {"kind": "llm", "name": model.id, "args": {"messages": len(messages)}}
        unknown = highest_cost(model.id, sum(len(str(m.content or "")) for m in messages))
        start = time.monotonic()
        try:
            response = call_llm(*args, **kwargs)
        except Exception as error:
            log.exception("LLM call failed")
            message = "The AI is not available right now. Please try again later."
            code = getattr(error, "status_code", None)
            if code == 429:
                message = "The AI is too busy right now. Please try again later."
            ms = round((time.monotonic() - start) * 1000)
            malformed = isinstance(error, RetryableModelProviderError)
            # Timeouts arrive as 502, or 504 from Google itself. Google may charge for them all, but
            # we never see the counts.
            cost = unknown if malformed or code in (502, 504) else 0.0
            db.add_step(run["id"], **step, result=message, is_error=True, ms=ms, cost_usd=cost)
            if malformed:  # Agno asks once more, through this same guard.
                run["bad_reply"] = True
                raise
            wait = _retry_wait(error) if may_retry else None
            # No visitor should wait for a retry that the time limit would then forbid.
            if wait is not None and not _is_late(run, wait):
                time.sleep(wait)
                if not _limit_reached(run):
                    return guarded_invoke(*args, may_retry=False, **kwargs)
            reason = "outage" if _is_outage(error) else "crash"
            end_run(run, "error", reason, {"message": message})
            raise RunEnded(message) from error
        run["bad_reply"] = False
        usage = response.response_usage
        if usage is None:
            log.warning("The LLM sent no token counts, so its highest cost is saved")
        calls = [call["function"] for call in response.tool_calls or []]
        db.add_step(
            run["id"],
            **step,
            result="\n".join(filter(None, [response.content, json.dumps(calls) if calls else ""])),
            tokens_in=usage.input_tokens if usage else 0,
            tokens_out=tokens_out(model.id, usage) if usage else 0,
            cost_usd=cost_of(model.id, usage) if usage else unknown,
            ms=round((time.monotonic() - start) * 1000),
        )
        run["answering"] = any(call["name"] in FINAL_TOOLS for call in calls)
        # Agno never runs the tool hook for a tool that does not exist, so it is recorded here.
        for call in calls:
            if tool_names and call["name"] not in tool_names:
                name, args = call["name"] or "(no name)", {"arguments": call["arguments"]}
                db.add_step(
                    run["id"], kind="tool", name=name, args=args, result=NO_TOOL, is_error=True
                )
        return response

    model.invoke = guarded_invoke  # type: ignore[method-assign]
    return model


def fingerprint(name: str, arguments: dict) -> str:
    def clean(key, value):
        if not isinstance(value, str):
            return value
        value = " ".join(value.split())
        # Only searches ignore case. README.md and readme.md are different files.
        return value.lower() if key == "query" else value

    cleaned = {key: clean(key, value) for key, value in arguments.items()}
    return name + json.dumps(cleaned, sort_keys=True)


def _whole_number(value):
    """LLMs sometimes send 2 as "2", "2.0" or 2.0. Save one form, so later comparisons work."""
    try:
        number, text = float(value), str(value).strip()
        if not number.is_integer():
            return value
        return int(text) if text.isdecimal() else int(number)
    except (TypeError, ValueError, OverflowError):
        return value


def _tool_limit_reached(run: dict, is_final: bool) -> str | None:
    """The limits before each LLM call cannot see many tool calls inside one reply."""
    if _is_late(run) and not is_final:  # A finished answer is kept, even if a little late.
        return "time"
    used = db.count_tool_calls(run["id"], FINAL_TOOLS, is_final)
    return "max_calls" if used >= (MAX_TOOL_CALLS if run["guards_on"] else HARD_CEILING) else None


def _short(error: ValidationError) -> str:
    problems = [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors()[:5]]
    return "Wrong arguments. " + "; ".join(problems)


def guard_tools(run: dict) -> Callable:
    """Build the hook that Agno calls around every tool."""

    def stop(reason: str, note: str, is_final: bool) -> str:
        # The same LLM reply may hold a finished answer after this read. Let it be judged first.
        # If it is refused, check_limits ends the run before the next LLM call.
        if run.get("answering") and not is_final:
            run["over"] = reason
            return note
        _end_at_limit(run, reason)
        raise StopAgentRun(note)

    def tool_hook(function_name, function_call, arguments):
        # Agno still starts the other tool calls of an LLM reply after one of them ended the run.
        if run["ended"]:
            raise StopAgentRun("The run has ended.")
        is_final = function_name in FINAL_TOOLS
        if "number" in arguments:
            arguments = arguments | {"number": _whole_number(arguments["number"])}
        mark = fingerprint(function_name, arguments)
        step = {"name": function_name, "args": arguments, "fingerprint": mark}
        if reason := _tool_limit_reached(run, is_final):
            note = "No more calls are allowed."
            db.add_step(run["id"], **step, kind="guard", result=note, is_error=True)
            return stop(reason, note, is_final)
        # A refused answer may be right after the LLM did what the refusal asked, so it is
        # checked again. An accepted one ends the run, and the limits above still apply.
        may_repeat = is_final or not run["guards_on"]
        seen = 0 if may_repeat else db.count_calls(run["id"], mark)
        if seen:
            last = seen >= MAX_SAME_CALL
            note = STOP_NOTE if last else f"{db.first_result(run['id'], mark)}\n{REPEAT_NOTE}"
            db.add_step(run["id"], **step, kind="guard", result=note, was_repeat=True)
            return stop("loop", note, is_final) if last else note
        start, is_error = time.monotonic(), True
        try:
            result = function_call(**arguments)
            is_error = False
        except (GitHubError, Refused) as error:
            result = str(error)
        except ValidationError as error:
            result = _short(error)
        except Exception:
            log.exception("Tool %s failed", function_name)
            result = "This tool failed. Do not retry this call."
        ms = round((time.monotonic() - start) * 1000)
        db.add_step(run["id"], **step, kind="tool", result=result, is_error=is_error, ms=ms)
        if run["ended"]:  # set by a final tool whose arguments were accepted
            raise StopAgentRun("Finished.")
        return result

    def safe_hook(function_name, function_call, arguments):
        try:
            return tool_hook(function_name, function_call, arguments)
        except StopAgentRun:
            raise
        except Exception as error:  # Agno would show the LLM our error and carry on.
            log.exception("A step could not be saved")
            run["ended"] = False  # An accepted answer without its step does not count either.
            end_run(run, "error", "crash", {"message": "Something went wrong. Try again later."})
            raise StopAgentRun("The run has ended.") from error

    return safe_hook
