"""The 5 rules for how a good explain run behaves. A correct answer can still break them."""

import json

from app.guards import FINAL_TOOLS, NO_TOOL


def was_outage(step: dict) -> bool:
    """GitHub was down or refused us. Those messages, and no others, start with GitHub."""
    return step["is_error"] and step["result"].startswith("GitHub")


def repeats(steps: list[dict]) -> int:
    """Calls made again unchanged. A refused final answer may be sent again, so those are left out."""
    calls = [s for s in steps if s["kind"] in ("tool", "guard") and s["name"] not in FINAL_TOOLS]
    marks = [step.get("fingerprint") or json.dumps([step["name"], step["args"]]) for step in calls]
    return len(marks) - len(set(marks))


def broken_rules(run: dict, steps: list[dict]) -> list[int]:
    """Return the numbers of the broken rules. The README lists all five."""
    calls = [step for step in steps if step["kind"] in ("tool", "guard")]
    done = [step for step in calls if step["kind"] == "tool" and not step["is_error"]]
    finals = [step for step in done if step["name"] in FINAL_TOOLS]
    target, result = run["issue_number"], run["result"] or {}
    broken = []

    # A call to a tool that does not exist reads nothing, and is saved before the others.
    first = next((step for step in calls if step.get("result") != NO_TOOL), None)
    if not first or first["name"] != "get_issue" or first["args"].get("number") != target:
        broken.append(1)
    explained = any(step["name"] == "submit_explanation" for step in finals)
    # A search that failed because GitHub was down is not the agent's fault.
    searches = [step for step in calls if step["name"] == "search_issues"]
    if explained and not any(not step["is_error"] or was_outage(step) for step in searches):
        broken.append(2)
    opened = [step["args"].get("number") for step in done if step["name"] == "get_issue"]
    if result.get("duplicate_of") and result["duplicate_of"] not in opened:
        broken.append(3)
    if repeats(steps):
        broken.append(4)
    if len(finals) != 1:
        broken.append(5)
    return broken
