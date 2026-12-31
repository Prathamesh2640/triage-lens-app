"""Baselines for the agent: code decides what is read, and the LLM only writes the answer.

An answer that breaks a rule is sent back, so a run can need more than one LLM call.

issue: the LLM sees the issue alone. It cannot know of a duplicate that the issue does not name.
fixed: the LLM also sees a search for the title, with every result in full.
"""

import httpx
from agno.exceptions import StopAgentRun
from agno.models.base import Model

from app import agent, db, github
from app.guards import FINAL_TOOLS, guard_tools
from app.tools import FOUND, LONG_EXCERPT, make_tools, untrusted

VERSIONS = {"issue": "single_issue_v1", "fixed": "single_fixed_v2"}


def _prompt(way: str) -> str:
    """The agent's own prompt, with only the steps about using tools left out or changed."""
    start, _, rest = agent.EXPLAIN_PROMPT.partition("1. Read the issue with get_issue.\n")
    compare, _, rest = rest.partition("4. Use read_file only")
    compare = compare[compare.index("Ask: would") :]
    rest = rest[rest.index("5. Check what") :]
    steps = "1. Read the issue you are given.\n"
    if way == "fixed":
        steps += "2. Compare it with the similar issues you are given.\n   " + compare
    last = 3 if way == "fixed" else 2
    rest = rest.replace("5. Check", f"{last}. Check", 1).replace(
        "6. Finish", f"{last + 1}. Finish", 1
    )
    return start + steps + rest


def explain(
    repo: str, number: int, model: Model, client: httpx.Client, before: str | None, way: str
) -> dict:
    """Like agent.explain, with the same tools, checks and guards."""
    run = db.create_run(
        mode="explain",
        repo=repo,
        issue_number=number,
        model=model.id,
        prompt_version=VERSIONS[way],
    )
    run["before"] = before
    tools, call = {tool.name: tool for tool in make_tools(run, client)}, guard_tools(run)

    def read(other: int) -> str:
        return call("get_issue", tools["get_issue"].entrypoint, {"number": other})

    def search(query: str) -> str:
        # The agent's tool would send the title twice: once by itself, once as the LLM's words.
        found = github.search_issues(client, repo, query, number, before, excerpt=LONG_EXCERPT)
        return untrusted(found)

    texts = []
    try:
        issue = read(number)
        texts.append(f"Issue #{number}:\n{issue}")
        if way == "fixed" and issue.startswith(untrusted("").split("\n")[0]):  # Not an error.
            title = issue.split("\n")[1].partition(": ")[2]
            found = call("search_issues", search, {"query": title})
            texts.append(f"Search results:\n{found}")
            # All of them: a duplicate that was shown but not opened would be refused.
            for other in dict.fromkeys(FOUND.findall(found)):
                texts.append(f"Similar issue #{other}:\n{read(int(other))}")
    except StopAgentRun:
        pass  # A limit ended the run. run_agent saves that, and calls no LLM.
    finals = [tool for name, tool in tools.items() if name in FINAL_TOOLS]
    message = "\n\n".join([*texts, f"Explain issue #{number}."])
    return agent.run_agent(run, model, client, _prompt(way), message, finals)
