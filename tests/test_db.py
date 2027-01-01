import os
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import REPO

from app import db

POSTGRES = os.getenv("TEST_POSTGRES_URL", "")


def new_run(**changes):
    fields = {
        "mode": "explain",
        "repo": REPO,
        "issue_number": 1,
        "model": "m",
        "prompt_version": "v",
    }
    return db.create_run(**fields | changes)


def test_steps_keep_their_order_and_stay_in_their_run(run):
    other = new_run()
    db.add_step(run["id"], kind="llm", name="a")
    db.add_step(other["id"], kind="llm", name="x")
    db.add_step(run["id"], kind="tool", name="b", args={"q": 1})
    steps = db.get_steps(run["id"])
    assert [(s["position"], s["name"]) for s in steps] == [(1, "a"), (2, "b")]
    assert steps[1]["args"] == {"q": 1}


def test_run_ids_are_hard_to_guess(run):
    assert len(run["id"]) >= 16 and run["id"] != new_run()["id"]


def test_finished_run_has_totals_from_its_steps(run):
    db.add_step(run["id"], kind="llm", name="m", tokens_in=10, tokens_out=2, cost_usd=0.5)
    db.add_step(run["id"], kind="tool", name="t")
    db.add_step(run["id"], kind="llm", name="m", tokens_in=5, tokens_out=1, cost_usd=0.25)
    run.update(status="stopped", stop_reason="loop")
    db.finish_run(run)
    saved = db.get_run(run["id"])
    assert (saved["status"], saved["stop_reason"]) == ("stopped", "loop")
    assert (saved["llm_calls"], saved["tokens_in"], saved["tokens_out"]) == (2, 15, 3)
    assert saved["cost_usd"] == 0.75
    assert saved["latency_ms"] >= 0


def test_unknown_run():
    assert db.get_run("nope") is None


def test_repeats_are_counted_per_run(run):
    db.add_step(run["id"], kind="tool", name="s", fingerprint="f", result="first")
    db.add_step(run["id"], kind="guard", name="s", fingerprint="f", result="again")
    assert db.count_calls(run["id"], "f") == 2
    assert db.first_result(run["id"], "f") == "first"
    assert db.count_calls(new_run()["id"], "f") == 0


def test_a_hosted_database_link_gets_its_driver(monkeypatch):
    links = []
    monkeypatch.setattr(
        db.sa, "create_engine", lambda url, **set_: links.append((url, set_)) or 1 / 0
    )
    for start in ("postgres", "postgresql"):
        with pytest.raises(ZeroDivisionError):
            db.connect(f"{start}://user@host/name")
    assert [link for link, _ in links] == ["postgresql+psycopg://user@host/name"] * 2
    # Statements prepared on one connection are missing on the next one behind a shared address.
    assert links[0][1]["connect_args"] == {"prepare_threshold": None}


def test_steps_hold_nothing_that_postgres_refuses(run):
    odd = {"n": float("nan"), "list": [float("inf")], "text": "ok"}
    db.add_step(run["id"], kind="tool", name="get\0_file", args=odd, result="a\0b\ud83d")
    [step] = db.get_steps(run["id"])
    assert (step["name"], step["result"]) == ("get_file", "ab?")
    assert step["args"] == {"n": "NaN", "list": ["Infinity"], "text": "ok"}


def test_a_failed_first_connection_is_tried_again(monkeypatch, tmp_path):
    monkeypatch.delattr(db, "engine")
    with monkeypatch.context() as broken:
        broken.setattr(db.metadata, "create_all", lambda engine: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            db.connect(f"sqlite:///{tmp_path}/new.db")
    assert not hasattr(db, "engine")  # The site takes an engine as a sign that all is ready.


def test_clicks_at_the_same_moment_never_pass_the_limit():
    with ThreadPoolExecutor(8) as pool:
        keys = list(pool.map(lambda _: db.add_visit("v", 1000.0, 3, 3600), range(8)))
    allowed = [key for key in keys if key]
    assert len(allowed) <= 3 and db.visits_since(0) == len(allowed)


@pytest.mark.skipif(not POSTGRES, reason="Only on Postgres")
def test_servers_that_start_together_create_the_tables_once():
    db.metadata.drop_all(db.engine)
    with ThreadPoolExecutor(6) as pool:
        list(pool.map(db.connect, [POSTGRES] * 6))
    assert db.get_run(new_run()["id"])


@pytest.mark.skipif(not POSTGRES, reason="Only on Postgres")
def test_a_connection_that_the_host_closed_is_replaced(run):
    other = db.sa.create_engine(db.engine.url)
    with other.connect() as connection:
        connection.execute(
            db.sa.text(
                "select pg_terminate_backend(pid) from pg_stat_activity "
                "where datname = current_database() and pid <> pg_backend_pid()"
            )
        )
    other.dispose()
    assert db.get_run(run["id"])["id"] == run["id"]


def test_an_existing_database_gets_the_new_indexes():
    names = {"ix_runs_created_at", "runs_of_issue", "one_suggestion_per_explanation"}
    url = db.engine.url.render_as_string(hide_password=False)
    with db.engine.begin() as connection:
        for name in names:
            connection.execute(db.sa.text(f"drop index {name}"))
    for _ in range(2):  # The second start finds them there.
        db.engine.dispose()
        db.connect(url)
    table = "pg_indexes" if POSTGRES else "sqlite_master"
    column = "indexname" if POSTGRES else "name"
    with db.engine.connect() as connection:
        found = set(connection.execute(db.sa.text(f"select {column} from {table}")).scalars())
    assert names <= found


def test_only_one_of_many_clicks_at_the_same_moment_starts():
    since = time.time() - 150
    with ThreadPoolExecutor(8) as pool:
        started = list(pool.map(lambda _: new_run(unless_running_since=since), range(8)))
    [first] = [run for run in started if run]
    assert db.get_run(first["id"])["status"] == "running"
    assert new_run(unless_running_since=since, repo=REPO.upper()) is None
    for other in ({"issue_number": 2}, {"prompt_version": "w"}, {"repo": "other/repo"}):
        assert new_run(unless_running_since=since, **other)
    assert new_run(unless_running_since=time.time() + 1)  # The first one is stuck by then.


def test_a_running_eval_does_not_block_a_visitor():
    db.add_eval_result("unscored", "c", new_run()["id"], {})
    assert new_run(unless_running_since=0)
