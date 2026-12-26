"""How much of the free daily limit is left, counted from the databases on this PC."""

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import REPO
from test_eval_tools import CASE, folder  # noqa: F401

from app import db
from app.models import MODEL_ID
from evals import budget
from evals import run as evals


def calls(count, model=MODEL_ID, failed=0):
    run = db.create_run(mode="explain", repo=REPO, issue_number=1, model=model, prompt_version="t")
    for i in range(count):
        db.add_step(run["id"], kind="llm", name=model, is_error=i < failed)
    db.add_step(run["id"], kind="tool", name="get_issue")
    return run


def test_the_day_starts_at_midnight_in_california():
    winter = datetime(2026, 12, 26, 7, 59, tzinfo=UTC)
    assert budget.day_start(winter) == datetime(2026, 12, 25, 8, tzinfo=UTC)
    assert budget.day_start(winter.replace(hour=8)) == datetime(2026, 12, 26, 8, tzinfo=UTC)
    summer = datetime(2026, 7, 1, 7, 30, tzinfo=UTC)
    assert budget.day_start(summer) == datetime(2026, 7, 1, 7, tzinfo=UTC)


def test_only_gemini_calls_of_today_count_and_failed_ones_too(monkeypatch):
    calls(3, failed=1)
    calls(5, model="openai/gpt-oss-120b")
    assert budget.used() == 3
    later = datetime.now(UTC).replace(year=datetime.now(UTC).year + 1)
    assert budget.used(later) == 0


def test_copies_of_the_database_add_only_their_own_calls():
    here = Path(db.engine.url.database)
    calls(3)
    shutil.copy(here, here.with_name("compare-x.db"))
    calls(2)
    assert budget.used() == 5
    db.connect(f"sqlite:///{here.with_name('compare-x.db').as_posix()}")
    calls(4)
    assert budget.used() == 9


def test_a_shared_database_is_refused(monkeypatch):
    class Postgres:
        class dialect:
            name = "postgresql"

    monkeypatch.setattr(db, "engine", Postgres)
    with pytest.raises(SystemExit, match="local database"):
        budget.used()


def test_the_report_keeps_room_for_the_site(capsys, monkeypatch):
    monkeypatch.setattr(budget, "DAILY_CALLS", 50)
    calls(10)
    text = budget.report()
    left = 50 - 10 - budget.KEEP_FOR_SITE
    assert f"Left for experiments       {left}" in text
    assert f"enough for {left // 8} runs" in text and "live site" in text


def test_a_round_stops_before_the_limit_and_can_go_on(folder, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setattr(budget, "DAILY_CALLS", budget.KEEP_FOR_SITE + 10)
    evals.main([])
    batch = capsys.readouterr().out.split()[1]
    calls(3)
    evals.main(["--suggest", batch])
    out = capsys.readouterr().out
    assert "Stopped" in out and "7 of the free calls" in out
    [row] = evals.rows_of(batch)
    assert db.get_suggestion(row["run_id"]) is None


def test_a_round_is_not_opened_without_room_for_it(folder, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setattr(budget, "DAILY_CALLS", budget.KEEP_FOR_SITE + 7)
    evals.main([])
    out = capsys.readouterr().out
    assert "7 of the free calls" in out and "Batch" not in out


@pytest.mark.parametrize("command", [[], ["--stress"]])
def test_the_database_is_open_before_calls_are_counted(folder, monkeypatch, command):  # noqa: F811
    (folder / "stress.json").write_text(json.dumps([{"id": "s1"}]), encoding="utf-8")
    monkeypatch.setattr(budget, "DAILY_CALLS", 0)
    engine = db.engine
    monkeypatch.delattr(db, "engine")
    monkeypatch.setattr(
        evals.cli, "open_database", lambda: monkeypatch.setattr(db, "engine", engine, raising=False)
    )
    evals.main(command)


def test_a_round_can_stop_halfway(folder, monkeypatch, capsys):  # noqa: F811
    (folder / "cases.json").write_text(json.dumps([CASE, CASE | {"id": "c2"}]), encoding="utf-8")
    room = iter([True, True, False])
    monkeypatch.setattr(budget, "enough", lambda: next(room))
    evals.main([])
    out = capsys.readouterr().out
    batch = out.split()[1]
    assert f"--resume {batch}" in out and len(evals.rows_of(batch)) == 1


@pytest.mark.parametrize(("guards", "calls"), [("on", 8), ("off", 25)])
def test_forced_failures_need_room_as_well(folder, monkeypatch, guards, calls):  # noqa: F811
    asked = []
    monkeypatch.setattr(budget, "enough", lambda needed: asked.append(needed))
    (folder / "stress.json").write_text(json.dumps([{"id": "s1"}]), encoding="utf-8")
    monkeypatch.setattr(evals, "run_case", lambda *a, **k: pytest.fail("A run was started."))
    evals.main(["--stress", "--guards", guards])
    assert asked == [calls]


def test_the_second_model_has_its_own_limit(folder, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setattr(budget, "DAILY_CALLS", 0)
    evals.main(["--second"])
    assert "Stopped" not in capsys.readouterr().out


def test_the_budget_can_be_shown(folder, capsys):  # noqa: F811
    evals.main(["--budget"])
    assert "Left for experiments" in capsys.readouterr().out
