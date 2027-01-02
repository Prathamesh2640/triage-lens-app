"""Terminal commands."""

import json
import logging
import os
import sys

import httpx
from agno.models.base import Model
from dotenv import load_dotenv

from app import agent, db
from app.github import GitHubError, is_public, make_client, parse_issue_link
from app.guards import without_hidden_characters
from app.models import build_groq_model, build_model

USAGE = """Usage:
  python -m app.cli <issue link>
  python -m app.cli suggest <run id>
  python -m app.cli trace <run id>"""
STOP_MESSAGES = {
    "loop": "The agent kept repeating the same step, so it was stopped.",
    "max_calls": "The agent reached its limit of steps, so it was stopped.",
    "cost": "The agent reached its cost limit, so it was stopped.",
    "no_result": "The agent finished without giving an answer.",
}


def open_database() -> None:
    load_dotenv()
    db.connect(os.getenv("DATABASE_URL") or "sqlite:///local.db")


def settings(*names: str) -> list[str]:
    """The values of these settings in .env. Stops if one is missing, and names only its name."""
    load_dotenv()
    values = {name: os.getenv(name, "") for name in names}
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise SystemExit(f"Missing in .env: {', '.join(missing)}")
    return list(values.values())


def connect(other: str | None = None) -> tuple[Model, httpx.Client]:
    """Open the database, the LLM and GitHub, using the settings in .env.

    Evals can name another model, which then runs at Groq.
    """
    key, token = settings("GROQ_API_KEY" if other else "GEMINI_API_KEY", "GITHUB_TOKEN")
    open_database()
    model = build_groq_model(other, key) if other else build_model(key)
    return model, make_client(token)


def show(text: str = "") -> None:
    print(without_hidden_characters(text))


def _short(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= 160 else text[:160] + "..."


def _show_list(title: str, items: list[str], empty: str) -> None:
    show(f"{title}: {empty}" if not items else f"{title}:")
    for item in items:
        show(f"  - {item}")


def _show_explanation(run: dict) -> None:
    result = run["result"]
    link = f"https://github.com/{run['repo']}/issues/"
    show(result["summary"])
    show()
    show(f"Type: {result['type']}")
    show(f"What happens: {result['what_happens']}")
    show(f"Expected: {result['expected'] or 'not covered'}")
    show(f"Affected area: {result['affected_area'] or 'not covered'}")
    _show_list("Missing information", result["missing_info"], "none noticed")
    if result["duplicate_of"]:
        show(f"Possible duplicate of: {link}{result['duplicate_of']}")
    why = result.get("why_related", {})
    related = [
        link + str(n) + (f" ({why[str(n)]})" if str(n) in why else "") for n in result["related"]
    ]
    _show_list("Related issues", related, "none found")


def _show_suggestion(run: dict) -> None:
    result = run["result"]
    link = f"https://github.com/{run['repo']}/issues/"
    show("These are ideas, not tested fixes.\n")
    _show_list("Possible causes", result["possible_causes"], "unknown")
    _show_list("Next steps", result["next_steps"], "none")
    show(f"Confidence: {result['confidence']}")
    sources = [link + s[1:] if s.startswith("#") else s for s in result["sources"]]
    _show_list("Sources", sources, "none, this is a general idea")


def show_run(run: dict) -> None:
    if run["status"] == "done" and run["mode"] == "suggest":
        _show_suggestion(run)
    elif run["status"] == "done":
        _show_explanation(run)
    elif run["status"] == "stopped":
        show(STOP_MESSAGES[run["stop_reason"]])
    else:
        show(run["result"]["message"])
    show(f"\nRun ID: {run['id']}")


def show_trace(run_id: str) -> None:
    run = db.get_run(run_id)
    if not run:
        raise SystemExit(f"No run with ID {run_id}.")
    show(f"{run['mode']} {run['repo']}#{run['issue_number']} with {run['model']}")
    reason = f" ({run['stop_reason']})" if run["stop_reason"] else ""
    show(f"Status: {run['status']}{reason}\n")
    for step in db.get_steps(run_id):
        mark = " [REPEAT]" if step["was_repeat"] else " [FAILED]" if step["is_error"] else ""
        cost = f"{step['ms']} ms  ${step['cost_usd']:.6f}"
        show(f"{step['position']:>2}. {step['kind']:<5} {_short(step['name']):<18} {cost}{mark}")
        show(f"      in:  {_short(json.dumps(step['args'], ensure_ascii=False))}")
        show(f"      out: {_short(step['result'])}")
    run |= db.totals(run_id)  # A run that crashed never saved its own totals.
    tokens = f"{run['tokens_in']} tokens in, {run['tokens_out']} out"
    seconds = (run["latency_ms"] or 0) / 1000
    show(
        f"\nTotal: {run['llm_calls']} LLM calls, {tokens}, {seconds:.1f} s, ${run['cost_usd']:.6f}"
    )


def check_public(client: httpx.Client, repo: str) -> None:
    """What is saved here can be read on the website, if both use one database."""
    try:
        public = is_public(client, repo)
    except GitHubError as error:
        raise SystemExit(str(error)) from error
    if not public:
        raise SystemExit("Only issues of public repos can be explained.")


def main(argv: list[str]) -> None:
    match argv:
        case ["suggest", run_id]:
            model, client = connect()
            try:
                check_public(client, agent.finished_explanation(run_id)["repo"])
                show_run(agent.suggest(run_id, model, client))
            except agent.CannotSuggest as error:
                raise SystemExit(str(error)) from error
        case ["trace", run_id]:
            open_database()
            show_trace(run_id)
        case [link]:
            issue = parse_issue_link(link)
            if not issue:
                raise SystemExit(
                    f"Use a link like https://github.com/owner/repo/issues/123\n\n{USAGE}"
                )
            model, client = connect()
            check_public(client, issue[0])
            show_run(agent.explain(*issue, model, client))
        case _:
            raise SystemExit(USAGE)


def clean_log(record: logging.LogRecord) -> bool:
    """A filter that keeps text from strangers from faking log lines or controlling a terminal."""
    record.msg, record.args = " ".join(without_hidden_characters(record.getMessage()).split()), ()
    if record.exc_info:  # An error can quote strangers too. The mark shows which lines are ours.
        lines = logging.Formatter().formatException(record.exc_info).splitlines()
        record.exc_text = "\n".join("  | " + without_hidden_characters(line) for line in lines)
    return True


def filter_logs() -> None:
    """Clean every log line, those of Agno too, which has its own way of printing."""
    for handler in logging.getLogger().handlers:
        handler.addFilter(clean_log)
    agno_log = logging.getLogger("agno")
    agno_log.handlers.clear()
    agno_log.propagate = True


def log_to_file() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    # Full errors go to a file, so the terminal shows only short messages.
    logging.basicConfig(filename="local.log", encoding="utf-8", format="%(asctime)s %(message)s")
    filter_logs()


if __name__ == "__main__":
    log_to_file()
    try:
        main(sys.argv[1:])
    except KeyboardInterrupt:
        raise SystemExit("Cancelled.") from None
