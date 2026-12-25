"""A local page on which a person scores explanations and suggestions."""

import json
from pathlib import Path

from app import db

FOLDER = Path(__file__).parent


def write_page(rows: list[dict], cases: list[dict], batch: str) -> None:
    by_id = {case["id"]: case for case in cases}
    data = []
    for row in rows:
        run, case = db.get_run(row["run_id"]) or {}, by_id[row["case_id"]]
        if row["status"] != "done":
            continue
        idea = db.get_suggestion(run["id"])
        data.append(
            {
                "case": case["id"],
                "link": case["link"],
                "run": run["id"],
                "facts": case["key_facts"],
                "e": run["result"],
                "s": {"run": idea["id"], **idea["result"]}
                if idea and idea["status"] == "done"
                else None,
            }
        )
    # "<" is escaped, so text from strangers cannot end the script.
    text = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    page = (FOLDER / "scoring_template.htm").read_text(encoding="utf-8")
    page = page.replace("__BATCH__", batch).replace("__DATA__", text)
    (FOLDER / "scoring.html").write_text(page, encoding="utf-8")
    ideas = sum(item["s"] is not None for item in data)
    print(f"evals/scoring.html has {len(data)} explanations and {ideas} suggestions.")
