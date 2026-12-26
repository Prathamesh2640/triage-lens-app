"""Where confirmed duplicates are lost in GitHub's search. Uses no AI.

python -m evals.search duplicate_pairs.json
python -m evals.search duplicate_pairs.json --fresh   ask GitHub again for every pair
"""

import argparse
import hashlib
import inspect
import json
import time
from collections import Counter
from pathlib import Path

import httpx

from app import cli, github

FOLDER = Path(__file__).parent
PLACES = ("shown", "6 to 20", "not returned", "empty", "unknown")
WAIT = 7.5  # Seconds. GitHub allows 10 of these searches a minute, and the website needs some.


def question(pair: dict) -> str:
    """Names a search by what is asked and by the code that asks it. If either changes, an old
    answer no longer fits. Holds no issue text."""
    asked = [str(pair[key]) for key in ("repo", "issue", "original", "date", "title")]
    code = [inspect.getsource(part) for part in (github.find_issues, github.clean_query)]
    return hashlib.sha256(json.dumps(asked + code).encode()).hexdigest()[:16]


def look(client: httpx.Client, pair: dict) -> dict:
    """Search the title of a duplicate, and note where its original stands. Keeps no issue text."""
    sent: list[httpx.Request] = []
    hooks = client.event_hooks
    client.event_hooks = {**hooks, "request": [*hooks["request"], sent.append]}
    row = {key: pair[key] for key in ("repo", "issue", "original")}
    row |= {"question": question(pair), "day": time.strftime("%Y-%m-%d")}
    try:
        found, finished = github.find_issues(
            client, pair["repo"], pair["title"], int(pair["issue"]), pair["date"]
        )
    except github.GitHubError as error:
        return row | {"rank": None, "found": None, "error": str(error), "requests": len(sent)}
    finally:
        client.event_hooks = hooks
    numbers = list(dict.fromkeys(item["number"] for item in found))
    original = int(pair["original"])
    rank = numbers.index(original) + 1 if original in numbers else None
    error = None if finished or rank else "partial answer"
    return row | {"rank": rank, "found": len(numbers), "error": error, "requests": len(sent)}


def place(row: dict) -> str:
    if row["error"]:
        return "unknown"
    if row["rank"]:
        return "shown" if row["rank"] <= github.MAX_RESULTS else "6 to 20"
    return "not returned" if row["found"] else "empty"


def measure(
    client: httpx.Client, pairs: list[dict], saved: Path, wait: float, fresh: bool = False
) -> list[dict]:
    """Search each pair once and save every answer, so a stopped round can go on later."""
    old = json.loads(saved.read_text(encoding="utf-8")) if saved.exists() and not fresh else []
    asked = {question(pair) for pair in pairs}
    rows = [row for row in old if not row["error"] and row.get("question") in asked]
    done = {row["question"] for row in rows}
    for pair in pairs:
        if question(pair) in done:
            continue
        rows.append(look(client, pair))
        saved.write_text(json.dumps(rows, indent=1), encoding="utf-8")
        if rows[-1]["error"]:  # Asking on would only use up more of the limit.
            break
        time.sleep(wait)
    return rows


def report(rows: list[dict]) -> str:
    counts, projects = Counter(map(place, rows)), {row["repo"] for row in rows}
    lost = {name: {r["repo"] for r in rows if place(r) == name} for name in PLACES}
    requests = sum(row["requests"] for row in rows)
    days = sorted({row["day"] for row in rows})
    return "\n".join(
        [
            f"{len(rows)} pairs from {len(projects)} projects, {requests} GitHub requests",
            f"Searched on {' to '.join(dict.fromkeys([days[0], days[-1]]))}",
            *(f"  {name:<13}{counts[name]:>3}  in {len(lost[name])} projects" for name in PLACES),
        ]
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m evals.search")
    parser.add_argument("pairs", help="a file in evals, such as duplicate_pairs.json")
    parser.add_argument("--fresh", action="store_true", help="do not use saved answers")
    options = parser.parse_args(argv)
    path = FOLDER / options.pairs
    pairs = json.loads(path.read_text(encoding="utf-8"))
    saved = path.with_name(f"places_{path.name}")
    with github.make_client(*cli.settings("GITHUB_TOKEN")) as client:
        print(report(measure(client, pairs, saved, WAIT, options.fresh)))


if __name__ == "__main__":
    cli.log_to_file()
    main()
