"""Compare two suggestion prompts on the same explanations, without knowing which is which.

python -m evals.compare make <batch>         on each branch: suggestions in a copy of the database
python -m evals.compare page <batch> suggest_v1 suggest_v2    makes evals/compare.html
python -m evals.compare result               after scoring: which prompt was better
"""

import argparse
import json
import os
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from app import agent, cli, db
from app.models import MODEL_ID
from evals import budget
from evals.run import DEMO_REPO, load, pause, pretend_github, rows_of, searches_in

FOLDER = Path(__file__).parent
QUESTIONS = {
    "concrete": "Gives one concrete first action",
    "outcome": "Explains what the outcome means",
    "evidence": "Uses relevant evidence",
    "unsupported": "Makes unsupported claims",
    "useful": "Useful to a newcomer",
}
BAD_LUCK = ("outage", "time", "cancelled", "crash")  # Says nothing about the prompt.


def _open(file: Path) -> None:
    # Through the settings, because every new connection to the LLM opens the database again.
    os.environ["DATABASE_URL"] = f"sqlite:///{file.as_posix()}"
    cli.open_database()


def _copy(version: str) -> Path:
    return budget.database().with_name(f"compare-{version}.db")


def _first_try(parent_run_id: str) -> dict | None:
    """Only the first try counts. Trying again would help the prompt that fails more often."""
    suggestions = (db.runs.c.parent_run_id == parent_run_id) & (db.runs.c.mode == "suggest")
    query = db.runs.select().where(suggestions).order_by(db.runs.c.created_at)
    with db.engine.connect() as connection:
        tries = [dict(row) for row in connection.execute(query).mappings()]
    ended = [run for run in tries if run["status"] != "running"]
    return next((run for run in ended if run["stop_reason"] not in BAD_LUCK), None)


def make(batch: str) -> None:
    cli.open_database()
    rows_of(batch)
    main, copy = budget.database(), _copy(agent.SUGGEST_VERSION)
    if not copy.exists():
        with closing(sqlite3.connect(main)) as old, closing(sqlite3.connect(copy)) as new:
            old.backup(new)
            # Both prompts start fresh, on the same day.
            suggestions = "(select id from runs where mode = 'suggest')"
            new.execute(f"delete from steps where run_id in {suggestions}")
            new.execute("delete from runs where mode = 'suggest'")
            new.commit()
    _open(copy)
    print(f"{agent.SUGGEST_VERSION} in {copy.name}", flush=True)
    cases = {case["id"]: case for case in load("cases.json")}
    waiting = [row for row in rows_of(batch) if row["status"] == "done"]
    for row in waiting:
        run, case = _first_try(row["run_id"]), cases[row["case_id"]]
        if not run:
            if not budget.enough():
                break
            started, (model, client) = time.monotonic(), cli.connect()
            if DEMO_REPO in case["link"]:
                client = pretend_github(load("demo_issues.json"))
            with client:
                run = agent.suggest(row["run_id"], model, client, before=case["created"])
            if run["stop_reason"] in BAD_LUCK:
                print(f"Stopped at an outage in {row['case_id']}. Run the same command later.")
                break
            pause(started, run["llm_calls"], searches_in(run, db.get_steps(run["id"])))
        print(f"{row['case_id']:<12} {run['status']:<13} {run['id']}", flush=True)
    ready = sum(_first_try(row["run_id"]) is not None for row in waiting)
    print(f"{ready} of {len(waiting)} are ready.")


def _side(batch: str, version: str) -> dict[str, dict]:
    """The explanations of a batch, each with the first suggestion made by this prompt."""
    file = _copy(version)
    if not file.exists():
        raise SystemExit(f"{file.name} is missing. Make it first, on the branch with {version}.")
    _open(file)
    side = {}
    for row in rows_of(batch):
        if row["status"] == "done":
            parent, idea = db.get_run(row["run_id"]) or {}, _first_try(row["run_id"])
            if idea and (idea["prompt_version"], idea["model"]) != (version, MODEL_ID):
                made = f"{idea['prompt_version']}, {idea['model']}"
                raise SystemExit(f"{file.name} holds a suggestion made with {made}.")
            text = agent.issue_text(parent).split("\n", 1)[1].rpartition("\n")[0]
            side[row["case_id"]] = {"parent": parent, "issue": text, "idea": idea}
    return side


def page(batch: str, first: str, second: str) -> None:
    if (FOLDER / "compare_scores.json").exists():
        raise SystemExit("Move compare_scores.json away first. Its scores fit only the old page.")
    cli.open_database()
    one, two = _side(batch, first), _side(batch, second)
    if gap := sorted(one.keys() ^ two.keys()):
        raise SystemExit(f"Only one side has an explanation of: {', '.join(gap)}.")
    links = {case["id"]: case["link"] for case in load("cases.json")}
    data, pairs, missing = [], {}, []
    for case in one:
        parents = [{k: side[case]["parent"][k] for k in ("id", "result")} for side in (one, two)]
        if parents[0] != parents[1]:
            raise SystemExit(f"{case} does not have the same explanation on both sides.")
        ideas = {first: one[case]["idea"], second: two[case]["idea"]}
        if not all(ideas.values()):
            missing.append(case)
            continue
        a, b = (first, second) if secrets.choice([True, False]) else (second, first)
        pairs[case] = {"A": a, "B": b}
        # A refusal is shown too: giving no suggestion is also a result.
        shown = {side: ideas[name] for side, name in pairs[case].items()}
        answers = {
            k: run["result"] if run["status"] == "done" else None for k, run in shown.items()
        }
        issue = {"case": case, "link": links[case], "issue": one[case]["issue"]}
        data.append(issue | {"summary": parents[0]["result"]["summary"]} | answers)
    key = {"id": secrets.token_urlsafe(8), "batch": batch, "model": MODEL_ID, "pairs": pairs}
    (FOLDER / "compare_key.json").write_text(json.dumps(key, indent=1), encoding="utf-8")
    # "<" is escaped, so text from strangers cannot end the script.
    text = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    html = (FOLDER / "compare_template.htm").read_text(encoding="utf-8")
    html = html.replace("__QUESTIONS__", json.dumps(QUESTIONS)).replace("__ID__", key["id"])
    (FOLDER / "compare.html").write_text(html.replace("__DATA__", text), encoding="utf-8")
    print(f"evals/compare.html has {len(data)} pairs. Do not open compare_key.json before scoring.")
    if missing:
        print(f"Not compared: {', '.join(missing)}. A suggestion is still missing there.")


def result() -> None:
    key, scores = load("compare_key.json"), load("compare_scores.json")
    if scores["id"] != key["id"]:
        raise SystemExit("compare_scores.json was made with another page.")
    pairs, scored = key["pairs"], scores["pairs"]
    names = sorted({name for sides in pairs.values() for name in sides.values()})
    who = f" by {scores['scored_by']}" if "scored_by" in scores else ""
    print(f"Scored{who} {len(scored)} pairs of {len(pairs)}, {key['model']}")
    print(f"{'':<34}{names[0]:>12}{names[1]:>12}")
    for question, title in QUESTIONS.items():
        yes = dict.fromkeys(names, 0)
        for case, marks in scored.items():
            for side, name in pairs[case].items():
                yes[name] += bool(marks[side][question])
        print(f"{title:<34}" + "".join(f"{f'{yes[name]}/{len(scored)}':>12}" for name in names))
    better = [pairs[case].get(marks["better"], marks["better"]) for case, marks in scored.items()]
    for name in names:
        print(f"{name} is better: {better.count(name)}")
    print(f"Both equal: {better.count('equal')}\nNeither useful: {better.count('neither')}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m evals.compare")
    steps = parser.add_subparsers(dest="step", required=True)
    steps.add_parser("make", help="suggestions in a copy of the database").add_argument("batch")
    both = steps.add_parser("page", help="the page for scoring")
    for name in ("batch", "first", "second"):
        both.add_argument(name)
    steps.add_parser("result", help="which prompt was better")
    options = parser.parse_args(argv)
    if options.step == "make":
        make(options.batch)
    elif options.step == "page":
        page(options.batch, options.first, options.second)
    else:
        result()


if __name__ == "__main__":
    cli.log_to_file()
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit("Cancelled. Finished suggestions are saved.") from None
