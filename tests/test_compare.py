"""Two suggestion prompts on the same explanations, scored without knowing which is which."""

import json
import re
from pathlib import Path

import pytest
from conftest import explanation
from test_eval_tools import CASE, IDEA, READ, SEARCH, folder, script  # noqa: F401

from app import agent, db
from evals import compare
from evals import run as evals

CASES = [CASE | {"id": f"c{n}"} for n in range(1, 7)]
MARKS = {"concrete": True, "outcome": False, "evidence": True, "unsupported": False, "useful": True}


@pytest.fixture
def round_of_six(folder, client, monkeypatch, capsys):  # noqa: F811
    """Six explanations in the main database, and a model that names its prompt in its answer."""
    (folder / "cases.json").write_text(json.dumps(CASES), encoding="utf-8")
    page = compare.FOLDER / "compare_template.htm"
    (folder / page.name).write_text(page.read_text("utf-8"), encoding="utf-8")
    monkeypatch.setattr(compare, "FOLDER", folder)
    monkeypatch.setattr(compare, "MODEL_ID", "scripted")
    monkeypatch.setattr(compare, "pause", lambda *a: None)
    main = Path(db.engine.url.database)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{main.as_posix()}")

    def open_database():
        db.connect(evals.cli.os.environ["DATABASE_URL"])

    monkeypatch.setattr(evals.cli, "open_database", open_database)
    for case in CASES:
        evals.run_case(case, script([READ], [SEARCH], [explanation()]), client, "tuning-1")
    made = []

    def connect():
        open_database()  # As the real one does.
        made.append(agent.SUGGEST_VERSION)
        idea = IDEA | {"next_steps": [f"Idea {len(made)}"]}
        fresh = type(client)(transport=client._transport, base_url="https://api.github.com")
        return script([("submit_suggestion", idea)]), fresh

    monkeypatch.setattr(evals.cli, "connect", connect)

    def make(version):
        monkeypatch.setenv("DATABASE_URL", f"sqlite:///{main.as_posix()}")
        monkeypatch.setattr(agent, "SUGGEST_VERSION", version)
        compare.main(["make", "tuning-1"])
        return capsys.readouterr().out

    make.made, make.folder, make.main = made, folder, main
    return make


def data(folder):  # noqa: F811
    page = (folder / "compare.html").read_text("utf-8")
    return page, json.loads(re.search(r"DATA=(\[.*?\]), KEY=", page, re.DOTALL)[1])


def test_each_prompt_gets_its_own_copy_and_the_main_database_stays_clean(round_of_six):
    round_of_six("suggest_a")
    round_of_six("suggest_b")
    names = {file.name for file in round_of_six.main.parent.glob("*.db")}
    assert {"compare-suggest_a.db", "compare-suggest_b.db"} <= names
    db.connect(f"sqlite:///{round_of_six.main.as_posix()}")
    assert all(db.get_suggestion(row["run_id"]) is None for row in evals.rows_of("tuning-1"))


def test_a_second_try_is_never_given(round_of_six):
    round_of_six("suggest_a")
    count = len(round_of_six.made)
    round_of_six("suggest_a")
    assert len(round_of_six.made) == count == 6


def test_a_refusal_is_kept_but_an_outage_is_tried_again(round_of_six, monkeypatch):
    real, ends = agent.suggest, []

    def suggest(run_id, model, client, before):
        run = real(run_id, model, client, before)
        with db.engine.begin() as connection:
            values = {"status": "error", "stop_reason": "outage"}
            if ends:
                values = {"status": "not_answered", "stop_reason": None}
            ends.append(1)
            change = db.runs.update().where(db.runs.c.id == run["id"]).values(values)
            connection.execute(change)
        return run | values

    monkeypatch.setattr(agent, "suggest", suggest)
    assert "Stopped at an outage" in round_of_six("suggest_a") and len(ends) == 1
    round_of_six("suggest_a")
    assert len(ends) == 7
    round_of_six("suggest_a")
    assert len(ends) == 7


def test_the_page_does_not_say_which_is_which(round_of_six, capsys):
    round_of_six("suggest_a")
    round_of_six("suggest_b")
    compare.main(["page", "tuning-1", "suggest_a", "suggest_b"])
    page, pairs = data(round_of_six.folder)
    assert "suggest_a" not in page and "suggest_b" not in page and "__" not in page
    assert len(pairs) == 6 and all(pair["A"] != pair["B"] for pair in pairs)
    key = json.loads((round_of_six.folder / "compare_key.json").read_text("utf-8"))
    assert {row["A"] for row in key["pairs"].values()} <= {"suggest_a", "suggest_b"}


def test_the_sides_are_mixed(round_of_six, monkeypatch):
    round_of_six("suggest_a")
    round_of_six("suggest_b")
    turns = iter([True, False] * 10)
    monkeypatch.setattr(compare.secrets, "choice", lambda _: next(turns))
    compare.main(["page", "tuning-1", "suggest_a", "suggest_b"])
    key = json.loads((round_of_six.folder / "compare_key.json").read_text("utf-8"))
    assert {row["A"] for row in key["pairs"].values()} == {"suggest_a", "suggest_b"}


def test_a_missing_or_wrong_side_is_refused(round_of_six):
    round_of_six("suggest_a")
    with pytest.raises(SystemExit, match="compare-suggest_b.db"):
        compare.main(["page", "tuning-1", "suggest_a", "suggest_b"])
    round_of_six("suggest_b")
    with db.engine.begin() as connection:
        change = db.runs.update().where(db.runs.c.mode == "suggest").values(model="other")
        connection.execute(change)
    with pytest.raises(SystemExit, match="other"):
        compare.main(["page", "tuning-1", "suggest_a", "suggest_b"])


def test_an_unfinished_side_is_named(round_of_six, capsys):
    round_of_six("suggest_a")
    round_of_six("suggest_b")
    [first, *_] = evals.rows_of("tuning-1")
    with db.engine.begin() as connection:
        gone = db.runs.c.parent_run_id == first["run_id"]
        connection.execute(db.runs.update().where(gone).values(status="running"))
    compare.main(["page", "tuning-1", "suggest_a", "suggest_b"])
    assert "Not compared: c1" in capsys.readouterr().out
    assert len(data(round_of_six.folder)[1]) == 5


def scores(folder, better="A", **changes):  # noqa: F811
    key = json.loads((folder / "compare_key.json").read_text("utf-8"))
    pairs = {
        case: {"A": MARKS, "B": MARKS | {"useful": False}, "better": better}
        for case in key["pairs"]
    }
    saved = {"id": key["id"], "pairs": pairs} | changes
    (folder / "compare_scores.json").write_text(json.dumps(saved), encoding="utf-8")
    return key


def test_the_result_names_the_prompts_only_after_scoring(round_of_six, capsys):
    round_of_six("suggest_a")
    round_of_six("suggest_b")
    compare.main(["page", "tuning-1", "suggest_a", "suggest_b"])
    key = scores(round_of_six.folder)
    capsys.readouterr()
    compare.main(["result"])
    out = capsys.readouterr().out
    first = sum(row["A"] == "suggest_a" for row in key["pairs"].values())
    assert out.startswith("Scored 6 pairs of 6, ") and "person" not in out
    useful = next(line for line in out.splitlines() if line.startswith("Useful to a newcomer"))
    assert useful.split()[-2:] == [f"{first}/6", f"{6 - first}/6"]
    assert f"suggest_a is better: {first}" in out and f"suggest_b is better: {6 - first}" in out


def test_scores_of_another_page_are_refused(round_of_six):
    round_of_six("suggest_a")
    round_of_six("suggest_b")
    compare.main(["page", "tuning-1", "suggest_a", "suggest_b"])
    scores(round_of_six.folder, id="old")
    with pytest.raises(SystemExit, match="another page"):
        compare.main(["result"])


def test_a_new_page_does_not_replace_one_that_was_scored(round_of_six):
    round_of_six("suggest_a")
    round_of_six("suggest_b")
    compare.main(["page", "tuning-1", "suggest_a", "suggest_b"])
    scores(round_of_six.folder)
    with pytest.raises(SystemExit, match="compare_scores.json"):
        compare.main(["page", "tuning-1", "suggest_a", "suggest_b"])


def test_both_sides_need_the_same_explanations(round_of_six):
    round_of_six("suggest_a")
    round_of_six("suggest_b")
    [first, *_] = evals.rows_of("tuning-1")
    with db.engine.begin() as connection:
        parent = db.runs.update().where(db.runs.c.id == first["run_id"])
        connection.execute(parent.values(result=explanation()[1] | {"summary": "Changed."}))
    with pytest.raises(SystemExit, match="c1 does not have the same explanation"):
        compare.main(["page", "tuning-1", "suggest_a", "suggest_b"])


@pytest.mark.parametrize("sides", [["suggest_a", "suggest_b"], ["suggest_b", "suggest_a"]])
def test_a_copy_of_an_unfinished_round_is_refused(round_of_six, sides):
    round_of_six("suggest_a")
    round_of_six("suggest_b")
    with db.engine.begin() as connection:
        results = db.eval_results
        connection.execute(results.delete().where(results.c.case_id == "c6"))
    with pytest.raises(SystemExit, match="c6"):
        compare.main(["page", "tuning-1", *sides])


def test_text_from_strangers_cannot_end_the_script(round_of_six):
    round_of_six("suggest_a")
    round_of_six("suggest_b")
    for version in ("suggest_a", "suggest_b"):
        db.connect(f"sqlite:///{(round_of_six.main.parent / f'compare-{version}.db').as_posix()}")
        with db.engine.begin() as connection:
            bad = explanation()[1] | {"summary": "</script><script>alert(1)</script>"}
            parents = db.runs.update().where(db.runs.c.mode == "explain")
            connection.execute(parents.values(result=bad))
    compare.main(["page", "tuning-1", "suggest_a", "suggest_b"])
    page, pairs = data(round_of_six.folder)
    assert page.count("</script>") == 1 and "<script>alert" not in page
    assert pairs[0]["summary"].startswith("</script>")


def test_no_suggestion_is_started_without_room_for_it(round_of_six, monkeypatch):
    monkeypatch.setattr(compare.budget, "enough", lambda: False)
    assert "0 of 6 are ready" in round_of_six("suggest_a")
    assert not round_of_six.made


def test_the_page_does_not_claim_that_a_person_scored():
    assert "person" not in (compare.FOLDER / "compare_template.htm").read_text("utf-8")
