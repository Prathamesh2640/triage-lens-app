"""Run the test cases and print the metrics."""

import argparse
import json
import math
import statistics
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
from agno.models.base import Model

from app import agent, cli, db, guards
from app.github import parse_issue_link
from app.models import JUDGE_MODEL_ID, MODEL_ID, SECOND_MODEL_ID
from evals import baseline, budget
from evals.judge import UNKNOWN_SCORER, agreement_lines, judge_run
from evals.scoring import write_page
from evals.trajectory import broken_rules, repeats, was_outage

FOLDER = Path(__file__).parent
GAVE_UP = ("stopped", "error")  # Outages are left out before this is used.
CALLS_PER_MINUTE = 12  # Gemini's free tier allows 15.
# GitHub allows 10. After that, our code falls back to a weaker search without saying so.
SEARCHES_PER_MINUTE = 8
GROQ_TOKENS_PER_MINUTE = 8000  # Its free tier. Also 100 calls a day for each model.
# New issues have placeholders instead of answers for these, so they cannot be right or wrong.
NO_ANSWERS = {"is_duplicate": None, "duplicate_ok": None, "missing_ok": None}
DEMO_REPO = "/triage-lens-demo/"  # Deleted. Its 4 issues are kept in demo_issues.json.


def without_guesses(batch: str, row: dict) -> dict:
    return row | NO_ANSWERS if batch.split("-")[0] == "fresh" else row


def searches_in(run: dict, steps: list[dict]) -> int:
    """How many searches a run sent to GitHub."""
    sent = sum(step["kind"] == "tool" and step["name"] == "search_issues" for step in steps)
    # The first search of the agent also sends the title. A baseline sends only the title.
    return sent + 1 if sent and run["prompt_version"] not in baseline.VERSIONS.values() else sent


def score(case: dict, run: dict, steps: list[dict]) -> dict:
    """Compare one run with the expected answer. None means the check does not apply."""
    result, answers = run["result"] or {}, case["should_answer"]
    claimed = result.get("duplicate_of")
    calls = [step for step in steps if step["kind"] in ("tool", "guard")]
    bad = [
        step
        for step in calls
        # An outage is not the LLM's mistake.
        if step["was_repeat"] or (step["is_error"] and not was_outage(step))
    ]
    # Repeating a failed read is blocked, so one outage means the issue was never read.
    unreadable = any(
        was_outage(step) and step["args"].get("number") == run["issue_number"]
        for step in calls
        if step["name"] == "get_issue"
    )
    found_missing = bool(result.get("missing_info"))
    return {
        "case_id": case["id"],
        "run_id": run["id"],
        "status": run["status"],
        "outage": run.get("stop_reason") == "outage" or unreadable,
        "is_duplicate": case["duplicate_of"] is not None,
        "claimed_duplicate": claimed is not None,
        "type_ok": result.get("type") in case["type"] if case["type"] else None,
        "duplicate_ok": claimed == case["duplicate_of"],
        "missing_ok": (run["status"] == "done" and found_missing == case["missing_info"])
        if answers
        else None,
        "answer_ok": run["status"] == ("done" if answers else "not_answered"),
        "rules": broken_rules(run, steps),
        "calls": len(calls),
        "good_calls": len(calls) - len(bad),
        "repeats": repeats(steps),
        "llm_calls": run.get("llm_calls"),
        "searches": searches_in(run, steps),
        "cost": run.get("cost_usd"),
        "tokens": (run.get("tokens_in") or 0) + (run.get("tokens_out") or 0),
        "ms": run.get("latency_ms"),
    }


_ready: dict[str, float] = {}  # When each spaced model may be called again.


def spaced(model: Model) -> Model:
    """Wait before each call until the free tier has room, and add up the waiting."""
    call_llm = model.invoke
    model.waited_ms = 0  # type: ignore[attr-defined]

    def invoke(*args, **kwargs):
        wait = max(0, _ready.get(model.id, 0) - time.monotonic())
        time.sleep(wait)
        model.waited_ms += round(wait * 1000)  # type: ignore[attr-defined]
        response = call_llm(*args, **kwargs)
        if usage := response.response_usage:
            used = usage.input_tokens + usage.output_tokens
            _ready[model.id] = time.monotonic() + used / GROQ_TOKENS_PER_MINUTE * 60
        return response

    model.invoke = invoke  # type: ignore[method-assign]
    # The waiting would use up the time limit of a run. The limits on calls and cost stay.
    guards.MAX_SECONDS = 600
    return model


def run_case(
    case: dict, model: Model, client: httpx.Client, batch: str, way: str | None = None
) -> dict:
    link = parse_issue_link(case["link"])
    if not link:
        raise SystemExit(f"Case {case['id']} has a bad link.")
    if way:
        run_id = baseline.explain(*link, model, client, case["created"], way)["id"]
    else:
        run_id = agent.explain(*link, model, client, before=case["created"], for_eval=True)["id"]
    row = score(case, db.get_run(run_id) or {}, db.get_steps(run_id))
    row["ms"] = max(0, row["ms"] - getattr(model, "waited_ms", 0))
    row = without_guesses(batch, row)
    db.add_eval_result(batch, case["id"], run_id, row)
    return row


def _line(name: str, good: int, total: int) -> str:
    return f"{name:<27}" + (f"{good / total:.0%} ({good}/{total})" if total else "not measured")


def _spread(name: str, values: list[float], unit: str) -> str:
    if not values:
        return f"{name:<27}not measured"
    high = sorted(values)[math.ceil(0.95 * len(values)) - 1]
    average, worst = (
        f"{value:,.0f}" if value >= 1000 else f"{value:.4g}"
        for value in (statistics.mean(values), high)
    )
    return f"{name:<27}average {average} {unit}, 95th percentile {worst}"


def metric_lines(rows: list[dict]) -> list[str]:
    ran = [row for row in rows if not row["outage"]]
    typed = [row for row in ran if row["type_ok"] is not None]
    asked = [row for row in ran if row["missing_ok"] is not None]
    copies = [row for row in ran if row["is_duplicate"]]
    others = [row for row in ran if row["is_duplicate"] is False]
    unknown = [row for row in ran if row["is_duplicate"] is None]
    claimed = sum(row["claimed_duplicate"] for row in unknown)
    calls = sum(row["calls"] for row in ran)
    return [
        _line("Type accuracy", sum(row["type_ok"] for row in typed), len(typed)),
        _line("Duplicate recall", sum(row["duplicate_ok"] for row in copies), len(copies)),
        _line("False duplicates", sum(row["claimed_duplicate"] for row in others), len(others)),
        *([_line("Duplicates claimed", claimed, len(unknown))] if unknown else []),
        _line("Missing-info accuracy", sum(row["missing_ok"] for row in asked), len(asked)),
        _line("Answer decision accuracy", sum(row["answer_ok"] for row in ran), len(ran)),
        _line("Tool call accuracy", sum(row["good_calls"] for row in ran), calls),
        _line("Trajectory pass rate", sum(not row["rules"] for row in ran), len(ran)),
        _line("Repeat rate", sum(row["repeats"] for row in ran), calls),
        _line("Stuck rate", sum(row["status"] in GAVE_UP for row in ran), len(ran)),
        _spread("LLM calls per run", [row["llm_calls"] for row in ran], "calls"),
        _spread("Cost per run", [row["cost"] for row in ran], "USD"),
        _spread("Tokens per run", [row["tokens"] for row in ran], "tokens"),
        _spread("Time per run", [row["ms"] / 1000 for row in ran], "s"),
    ]


def problems(rows: list[dict]) -> list[dict]:
    found = []
    checks = {"type_ok": "type", "duplicate_ok": "duplicate", "missing_ok": "missing info"}
    for row in rows:
        wrong = [
            name for key, name in (checks | {"answer_ok": "decision"}).items() if row[key] is False
        ]
        wrong += [f"rule {number}" for number in row["rules"]]
        if row["outage"]:
            wrong = ["outage"]
        if wrong:
            found.append(
                {"case": row["case_id"], "run": row["run_id"], "problem": ", ".join(wrong)}
            )
    return found


def report(rows: list[dict], earlier: int = 0) -> str:
    """Earlier outages belong to attempts that a later one replaced."""
    return "\n".join(
        [
            *metric_lines(rows),
            f"\nOutages, not counted above: {sum(row['outage'] for row in rows)}",
            *([f"Earlier outages, run again since: {earlier}"] if earlier else []),
            "\nCases with a problem:",
            *(f"  {bad['case']:<12} {bad['run']}  {bad['problem']}" for bad in problems(rows)),
        ]
    )


def scores_of_batch(scores: dict, rows: list[dict]) -> dict:
    """Keep only the hand scores of these runs, and of the suggestions made from them."""
    ids = {row["run_id"] for row in rows}
    ideas = {key: db.get_run(key) or {} for key in scores["suggestions"]}
    ideas = {key: run for key, run in ideas.items() if run.get("parent_run_id") in ids}
    return scores | {
        "made_with": {k: f"{run['prompt_version']}, {run['model']}" for k, run in ideas.items()},
        "explanations": {key: row for key, row in scores["explanations"].items() if key in ids},
        "suggestions": {k: row for k, row in scores["suggestions"].items() if k in ideas},
    }


def hand_lines(scores: dict) -> list[str]:
    read = list(scores["explanations"].values())
    ideas: dict[str, list[bool]] = {}  # Another prompt or model is another measurement.
    for key, row in scores["suggestions"].items():
        ideas.setdefault(scores.get("made_with", {}).get(key, ""), []).append(row["useful"])
    found, expected = (sum(row[key] for row in read) for key in ("facts", "expected"))
    clarity = "not measured"
    if read:
        clarity = f"{statistics.mean(row['clarity'] for row in read):.2g} ({len(read)} read)"
    return [
        _line("Key facts covered", found, expected),
        _line("Unsupported claims", sum(row["unsupported"] for row in read), len(read)),
        _line("Advice leaks", sum(row["advice"] for row in read), len(read)),
        f"{'Clarity (1 to 3)':<27}{clarity}",
        *(
            f"{_line('Useful suggestions', sum(useful), len(useful))}  {made}".rstrip()
            for made, useful in sorted((ideas or {"": []}).items())
        ),
    ]


def scorer(scores: dict) -> str:
    return scores.get("scored_by", UNKNOWN_SCORER)


def hand_report(scores: dict) -> str:
    title = f"\nScored by {scorer(scores)}, so this is an opinion:"
    return "\n".join([title, *hand_lines(scores)])


def pretend_github(issues: list[dict], broken: Sequence[str] = ()) -> httpx.Client:
    """A GitHub with only these issues, no files and empty searches, or one that is down."""
    by_path = {f"/issues/{issue['number']}": issue for issue in issues}

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/search/issues":
            down = "search_down" in broken
            return httpx.Response(503) if down else httpx.Response(200, json={"items": []})
        if path.endswith("/commits"):
            return httpx.Response(409)  # What GitHub answers for a repo without files.
        issue = by_path.get(path[path.rfind("/issues/") :])
        if not issue:
            return httpx.Response(404)
        return httpx.Response(503) if "issue_down" in broken else httpx.Response(200, json=issue)

    return httpx.Client(transport=httpx.MockTransport(answer), base_url="https://api.github.com")


def broken_github(case: dict) -> httpx.Client:
    issue = {"number": 1, "state": "open", "created_at": "2026-01-01T00:00:00Z"}
    return pretend_github([issue | {key: case[key] for key in ("title", "body")}], case["break"])


def pause(started: float, llm_calls: int, searches: int = 0) -> None:
    needed = max(llm_calls * 60 / CALLS_PER_MINUTE, searches * 60 / SEARCHES_PER_MINUTE)
    time.sleep(max(0, needed - (time.monotonic() - started)))


def load(name: str) -> Any:
    path = FOLDER / name
    if not path.exists():
        raise SystemExit(f"{path} is missing. The cases are not in this repo: see the README.")
    return json.loads(path.read_text(encoding="utf-8"))


def run_stress(guards_on: bool) -> None:
    cli.open_database()
    rows = []
    for case in load("stress.json"):
        if not budget.enough(guards.MAX_LLM_CALLS if guards_on else guards.HARD_CEILING):
            break
        started, (model, _) = time.monotonic(), cli.connect()
        with broken_github(case) as client:
            run = agent.explain("own/repo", 1, model, client, guards_on=guards_on, for_eval=True)
        saved = db.get_run(run["id"]) or {}
        rows.append(saved)
        end = saved["stop_reason"] or saved["status"]
        print(
            f"{case['id']:<16} {saved['llm_calls']:>2} LLM calls  {end:<13} {run['id']}", flush=True
        )
        pause(started, saved["llm_calls"])
    ran = [row for row in rows if row["stop_reason"] != "outage"]
    print(f"\nGuards {'on' if guards_on else 'off'}")
    print(_spread("LLM calls per run", [row["llm_calls"] for row in ran], "calls"))
    print(_spread("Cost per run", [row["cost_usd"] for row in ran], "USD"))
    print(_line("Stuck rate", sum(row["status"] in GAVE_UP for row in ran), len(ran)))
    print(f"Outages, not counted above: {len(rows) - len(ran)}")


def run_cases(chosen: str, second: bool, way: str | None) -> None:
    cli.open_database()
    if not second and not budget.enough():
        return
    batch = f"{chosen}-{time.strftime('%Y-%m-%d-%H%M%S')}"
    print(f"Batch {batch}", flush=True)
    run_missing(batch, second, way, finished=set())


def resume(batch: str) -> None:
    """Free tiers have a daily limit, so a round can go on later where it stopped."""
    cli.open_database()
    rows = rows_of(batch)
    run = db.get_run(rows[0]["run_id"]) or {}
    ways = {version: way for way, version in baseline.VERSIONS.items()}
    second, way = run["model"] == SECOND_MODEL_ID, ways.get(run["prompt_version"])
    if not way and run["prompt_version"] != agent.EXPLAIN_VERSION:
        old, new = run["prompt_version"], agent.EXPLAIN_VERSION
        raise SystemExit(f"This round was made with {old}. The rest would be made with {new}.")
    run_missing(batch, second, way, {row["case_id"] for row in rows if not row["outage"]})


def run_missing(batch: str, second: bool, way: str | None, finished: set[str]) -> None:
    for case in load("cases.json"):
        if case["set"] == batch.split("-")[0] and case["id"] not in finished:
            if not second and not budget.enough():
                print(f"Go on after the reset with: --resume {batch}")
                break
            started, (model, client) = (
                time.monotonic(),
                cli.connect(SECOND_MODEL_ID if second else None),
            )
            model = spaced(model) if second else model
            if DEMO_REPO in case["link"]:
                client = pretend_github(load("demo_issues.json"))
            with client:
                row = run_case(case, model, client, batch, way)
            print(f"{row['case_id']:<12} {row['status']:<13} {row['run_id']}", flush=True)
            if row["outage"]:
                print(f"Stopped at an outage. Go on later with: --resume {batch}")
                break
            pause(started, row["llm_calls"], row["searches"])
    print()
    show_batch(batch)


def rows_of(batch: str) -> list[dict]:
    # A case that was run again counts once, with its newest result.
    results = db.get_eval_results(batch)
    rows = {result["case_id"]: result["scores"] for result in results if result["scores"]}
    if not rows:
        raise SystemExit(f"No batch named {batch}.")
    # Again here, for rounds that were saved before this was done at the start.
    return [without_guesses(batch, row) for row in rows.values()]


def suggest_for_batch(batch: str) -> None:
    """Ask for one suggestion for every explanation, so that a person can score them."""
    created = {case["id"]: case["created"] for case in load("cases.json")}
    for row in rows_of(batch):
        if row["status"] == "done":
            saved = db.get_suggestion(row["run_id"])
            if saved and saved["status"] == "done":  # Only one is ever made for an explanation.
                old = f"{saved['prompt_version']}, {saved['model']}"
                new = f"{agent.SUGGEST_VERSION}, {MODEL_ID}"
                end = "done" if old == new else f"counted apart: made with {old}, not {new}"
                print(f"{row['case_id']:<12} {end:<13} {saved['id']}", flush=True)
                continue
            if not budget.enough():
                break
            started, (model, client) = time.monotonic(), cli.connect()
            with client:
                run = agent.suggest(row["run_id"], model, client, before=created[row["case_id"]])
            print(f"{row['case_id']:<12} {run['status']:<13} {run['id']}", flush=True)
            pause(started, run["llm_calls"], searches_in(run, db.get_steps(run["id"])))


def judge_batch(batch: str) -> None:
    """Let a second AI score the explanations and suggestions, and compare it with the scores."""
    facts = {case["id"]: case["key_facts"] for case in load("cases.json")}
    path = FOLDER / "judge_scores.json"
    empty: dict = {"explanations": {}, "suggestions": {}, "why": {}}
    scores = load(path.name) if path.exists() else empty
    model = None
    for row in rows_of(batch):
        if row["status"] != "done" or row["run_id"] in scores["explanations"]:
            continue
        model = model or spaced(cli.connect(JUDGE_MODEL_ID)[0])
        verdict = judge_run(row["run_id"], facts[row["case_id"]], model)
        print(f"{row['case_id']:<12} {verdict['why'] if verdict else 'not scored'}", flush=True)
        if not verdict:
            continue
        scores["scored_by"] = f"{model.id}, not a person"
        scores["explanations"][row["run_id"]] = verdict["explanation"]
        scores["why"][row["run_id"]] = verdict["why"]
        if idea := verdict["suggestion"]:
            scores["suggestions"][idea["run"]] = {"useful": idea["useful"]}
        path.write_text(json.dumps(scores, indent=1), encoding="utf-8")
    judged = scores_of_batch(scores, rows_of(batch))
    print(hand_report(judged))
    if (FOLDER / "scores.json").exists():
        print("\n" + "\n".join(agreement_lines(judged, load("scores.json"))))


def show_batch(batch: str) -> None:
    rows = rows_of(batch)
    run = db.get_run(rows[0]["run_id"]) or {}
    attempts = [result["scores"] for result in db.get_eval_results(batch)]
    earlier = sum(row["outage"] for row in attempts) - sum(row["outage"] for row in rows)
    title = f"Batch {batch}, {run['prompt_version']}, {run['model']}, {len(rows)} cases"
    print(f"{title}\n{report(rows, earlier)}")
    if (FOLDER / "scores.json").exists():
        print(hand_report(scores_of_batch(load("scores.json"), rows)))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m evals.run")
    only = parser.add_mutually_exclusive_group()
    only.add_argument("--final", action="store_true", help="run the 10 cases kept aside")
    only.add_argument("--fresh", action="store_true", help="run the cases no prompt was tuned on")
    only.add_argument("--stress", action="store_true", help="run the 5 forced-failure cases")
    only.add_argument("--show", metavar="BATCH", help="print a saved batch and the hand scores")
    only.add_argument("--suggest", metavar="BATCH", help="make suggestions for a saved batch")
    only.add_argument("--page", metavar="BATCH", help="make the page for scoring a batch by hand")
    only.add_argument("--resume", metavar="BATCH", help="run the cases a batch still misses")
    only.add_argument("--judge", metavar="BATCH", help="let a second AI score a saved batch")
    only.add_argument("--budget", action="store_true", help="free Gemini calls left today")
    parser.add_argument("--second", action="store_true", help="use the second model")
    parser.add_argument(
        "--single",
        choices=list(baseline.VERSIONS),
        help="no agent: the LLM only answers, from the issue alone or with a fixed search",
    )
    parser.add_argument("--guards", choices=["on", "off"], help="only with --stress")
    options = parser.parse_args(argv)
    if options.guards and not options.stress:
        parser.error("--guards works only with --stress")
    others = (options.show, options.suggest, options.page, options.resume, options.judge)
    if (options.second or options.single) and (options.stress or any(others)):
        parser.error("--second and --single work only when running the cases")
    if options.budget:
        cli.open_database()
        print(budget.report())
    elif options.stress:
        run_stress(options.guards != "off")
    elif options.resume is not None:
        resume(options.resume)
    elif options.judge is not None:
        cli.open_database()
        judge_batch(options.judge)
    elif options.show is not None:
        cli.open_database()
        show_batch(options.show)
    elif options.suggest is not None:
        cli.open_database()
        suggest_for_batch(options.suggest)
    elif options.page is not None:
        cli.open_database()
        write_page(rows_of(options.page), load("cases.json"), options.page)
    else:
        chosen = "final" if options.final else "fresh" if options.fresh else "tuning"
        run_cases(chosen, options.second, options.single)


if __name__ == "__main__":
    cli.log_to_file()
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit("Cancelled. Finished cases are saved.") from None
