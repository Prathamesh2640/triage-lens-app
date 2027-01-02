"""The runs and steps tables, and every query on them."""

import json
import re
import secrets
import time
from collections.abc import Sequence

import sqlalchemy as sa

metadata = sa.MetaData()

runs = sa.Table(
    "runs",
    metadata,
    sa.Column("id", sa.String, primary_key=True),
    sa.Column("mode", sa.String, nullable=False),
    sa.Column("parent_run_id", sa.String),
    sa.Column("repo", sa.String, nullable=False),
    sa.Column("issue_number", sa.Integer, nullable=False),
    sa.Column("model", sa.String, nullable=False),
    sa.Column("prompt_version", sa.String, nullable=False),
    sa.Column("guards_on", sa.Boolean, nullable=False),
    sa.Column("status", sa.String, nullable=False),
    sa.Column("stop_reason", sa.String),
    sa.Column("result", sa.JSON),
    sa.Column("llm_calls", sa.Integer),
    sa.Column("tokens_in", sa.Integer),
    sa.Column("tokens_out", sa.Integer),
    sa.Column("cost_usd", sa.Float),
    sa.Column("latency_ms", sa.Integer),
    sa.Column("created_at", sa.Float, nullable=False, index=True),
)

steps = sa.Table(
    "steps",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("run_id", sa.String, sa.ForeignKey("runs.id"), nullable=False, index=True),
    sa.Column("position", sa.Integer, nullable=False),
    sa.Column("kind", sa.String, nullable=False),
    sa.Column("name", sa.String, nullable=False),
    sa.Column("args", sa.JSON),
    sa.Column("fingerprint", sa.String),
    sa.Column("result", sa.Text),
    sa.Column("was_repeat", sa.Boolean, nullable=False, default=False),
    sa.Column("is_error", sa.Boolean, nullable=False, default=False),
    sa.Column("tokens_in", sa.Integer, nullable=False, default=0),
    sa.Column("tokens_out", sa.Integer, nullable=False, default=0),
    sa.Column("cost_usd", sa.Float, nullable=False, default=0),
    sa.Column("ms", sa.Integer, nullable=False, default=0),
)

eval_results = sa.Table(
    "eval_results",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("batch_id", sa.String, nullable=False, index=True),
    sa.Column("case_id", sa.String, nullable=False),
    sa.Column("run_id", sa.String, sa.ForeignKey("runs.id"), nullable=False),
    sa.Column("scores", sa.JSON, nullable=False),
    sa.Column("created_at", sa.Float, nullable=False),
)

# Only for the limit of runs per hour. Holds a keyed hash, never an address.
visits = sa.Table(
    "visits",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("visitor", sa.String, nullable=False, index=True),
    sa.Column("created_at", sa.Float, nullable=False),
)

# Lets the database itself refuse a second suggestion, even for two clicks at the same moment.
_active = runs.c.status.in_(["running", "done"]) & (runs.c.mode == "suggest")
sa.Index(
    "one_suggestion_per_explanation",
    runs.c.parent_run_id,
    unique=True,
    sqlite_where=_active,
    postgresql_where=_active,
)

sa.Index("runs_of_issue", sa.func.lower(runs.c.repo), runs.c.issue_number)

engine: sa.Engine  # Set by connect().


def connect(url: str) -> None:
    global engine
    # Hosts hand out links without the driver, which SQLAlchemy needs to be told.
    url = re.sub(r"^postgres(ql)?://", "postgresql+psycopg://", url)
    postgres = url.startswith("postgresql")
    # Hosts share connections, so a statement prepared on one is missing on the next.
    options = {"connect_args": {"prepare_threshold": None}} if postgres else {}
    new = sa.create_engine(url, pool_pre_ping=True, **options)  # A hosted database may have slept.
    with new.begin() as connection:
        if postgres:  # Servers that start at the same moment create the tables one by one.
            connection.execute(sa.select(sa.func.pg_advisory_xact_lock(1)))
        metadata.create_all(connection)
        for index in runs.indexes:  # create_all skips new indexes of a table that already exists.
            # Not checkfirst: on SQLite it cannot see an index on lower(repo).
            connection.execute(sa.schema.CreateIndex(index, if_not_exists=True))
    engine = new  # Last, because the website takes it as a sign that the tables exist.


def _of_issue(
    mode: str, repo: str, number: int, prompt_version: str, since: float
) -> list[sa.ColumnElement[bool]]:
    """Runs of an issue that started after since. Those of evals are left out."""
    return [
        sa.func.lower(runs.c.repo) == repo.lower(),  # GitHub ignores upper and lower case here.
        runs.c.issue_number == number,
        runs.c.mode == mode,
        runs.c.prompt_version == prompt_version,
        runs.c.created_at > since,
        # An eval may use another model, hide newer issues or switch the guards off.
        runs.c.id.not_in(sa.select(eval_results.c.run_id)),
    ]


def create_run(
    *,
    mode: str,
    repo: str,
    issue_number: int,
    model: str,
    prompt_version: str,
    guards_on: bool = True,
    parent_run_id: str | None = None,
    unless_running_since: float | None = None,
) -> dict:
    """Give unless_running_since to get {} if such a run of this issue started after it."""
    row = {
        "id": secrets.token_urlsafe(12),
        "mode": mode,
        "parent_run_id": parent_run_id,
        "repo": repo,
        "issue_number": issue_number,
        "model": model,
        "prompt_version": prompt_version,
        "guards_on": guards_on,
        "status": "running",
        "created_at": time.time(),
    }
    new = runs.insert().values(row)
    if unless_running_since is not None:
        # Checked and saved in one statement, so that of two clicks at one moment only one starts.
        values = [sa.literal(value, runs.c[key].type) for key, value in row.items()]
        same = _of_issue(mode, repo, issue_number, prompt_version, unless_running_since)
        free = ~sa.exists().where(*same, runs.c.status == "running")
        new = runs.insert().from_select(list(row), sa.select(*values).where(free))
    with engine.begin() as connection:
        if unless_running_since is not None and connection.dialect.name == "postgresql":
            # Postgres does not show one statement what another has not committed yet.
            connection.execute(sa.select(sa.func.pg_advisory_xact_lock(2)))
        # Not rowcount: it is unknown for this on Postgres.
        if not connection.execute(new.returning(runs.c.id)).first():
            return {}
    live = {"stop_reason": None, "result": None, "ended": False, "before": None}
    return row | live | {"started": time.monotonic()}


def totals(run_id: str) -> dict:
    query = sa.select(
        sa.func.count().filter(steps.c.kind == "llm").label("llm_calls"),
        sa.func.coalesce(sa.func.sum(steps.c.tokens_in), 0).label("tokens_in"),
        sa.func.coalesce(sa.func.sum(steps.c.tokens_out), 0).label("tokens_out"),
        sa.func.coalesce(sa.func.sum(steps.c.cost_usd), 0.0).label("cost_usd"),
    ).where(steps.c.run_id == run_id)
    with engine.connect() as connection:
        return dict(connection.execute(query).mappings().one())


def finish_run(run: dict) -> None:
    values = totals(run["id"]) | {key: run[key] for key in ("status", "stop_reason", "result")}
    values["latency_ms"] = round((time.monotonic() - run["started"]) * 1000)
    with engine.begin() as connection:
        # A run already given up as stuck must not come back to life.
        open_run = (runs.c.id == run["id"]) & (runs.c.status == "running")
        connection.execute(runs.update().where(open_run).values(values))


def get_run(run_id: str) -> dict | None:
    with engine.connect() as connection:
        row = connection.execute(runs.select().where(runs.c.id == run_id)).mappings().first()
    return dict(row) if row else None


def get_explanation(repo: str, number: int, prompt_version: str, since: float) -> dict | None:
    """The newest finished explanation of an issue made since then."""
    same = _of_issue("explain", repo, number, prompt_version, since)
    query = runs.select().where(*same, runs.c.status == "done")
    with engine.connect() as connection:
        newest = query.order_by(runs.c.created_at.desc())
        row = connection.execute(newest).mappings().first()
    return dict(row) if row else None


def is_from_eval(run: dict) -> bool:
    """Whether an eval made this run, or the explanation that this suggestion belongs to."""
    ids = [run["id"], run["parent_run_id"]]
    query = sa.select(eval_results.c.id).where(eval_results.c.run_id.in_(ids)).limit(1)
    with engine.connect() as connection:
        return connection.execute(query).first() is not None


def get_suggestion(parent_run_id: str) -> dict | None:
    """The running or finished suggestion for an explanation."""
    with engine.connect() as connection:
        query = runs.select().where(runs.c.parent_run_id == parent_run_id, _active)
        row = connection.execute(query).mappings().first()
    return dict(row) if row else None


def give_up_stuck(run_id: str, max_seconds: int) -> None:
    """End this run, or the suggestion for it, if the server was stopped in the middle."""
    stuck = (
        ((runs.c.id == run_id) | ((runs.c.parent_run_id == run_id) & (runs.c.mode == "suggest")))
        & (runs.c.status == "running")
        & (runs.c.created_at < time.time() - max_seconds)
    )
    message = "This took too long. Try again."
    values = {"status": "error", "stop_reason": "time", "result": {"message": message}}
    with engine.begin() as connection:
        connection.execute(runs.update().where(stuck).values(values))


def add_step(run_id: str, **fields) -> None:
    last = sa.select(sa.func.coalesce(sa.func.max(steps.c.position), 0) + 1)
    position = last.where(steps.c.run_id == run_id).scalar_subquery()
    for key in ("name", "result"):  # Postgres refuses NUL, and nothing can print half a character.
        text = (fields.get(key) or "").replace("\0", "")
        fields[key] = text.encode("utf-8", "replace").decode()
    if "args" in fields:  # Postgres refuses NaN and Infinity in JSON.
        fields["args"] = json.loads(json.dumps(fields["args"]), parse_constant=str)
    with engine.begin() as connection:
        connection.execute(steps.insert().values(run_id=run_id, position=position, **fields))


def get_steps(run_id: str) -> list[dict]:
    query = steps.select().where(steps.c.run_id == run_id).order_by(steps.c.position)
    with engine.connect() as connection:
        return [dict(row) for row in connection.execute(query).mappings()]


def _count_steps(run_id: str, *conditions: sa.ColumnElement[bool]) -> int:
    query = sa.select(sa.func.count()).where(steps.c.run_id == run_id, *conditions)
    with engine.connect() as connection:
        return connection.execute(query).scalar_one()


def count_tool_calls(run_id: str, final_tools: Sequence[str], is_final: bool) -> int:
    """Tool calls that gave a final answer, or all the others. Blocked ones count too."""
    final = steps.c.name.in_(final_tools)
    return _count_steps(run_id, steps.c.kind != "llm", final if is_final else ~final)


def count_calls(run_id: str, fingerprint: str) -> int:
    return _count_steps(run_id, steps.c.fingerprint == fingerprint)


def first_result(run_id: str, fingerprint: str) -> str:
    query = sa.select(steps.c.result).where(
        steps.c.run_id == run_id, steps.c.fingerprint == fingerprint
    )
    with engine.connect() as connection:
        return connection.execute(query.order_by(steps.c.position).limit(1)).scalar_one()


def cost_since(moment: float) -> float:
    """What all runs since then cost, unfinished ones too."""
    query = sa.select(sa.func.coalesce(sa.func.sum(steps.c.cost_usd), 0.0))
    with engine.connect() as connection:
        return connection.execute(query.join(runs).where(runs.c.created_at > moment)).scalar_one()


def llm_calls_since(moment: float) -> int:
    """LLM calls of the runs that started since then, failed calls too."""
    # ponytail: a step has no time of its own, so late calls of an older run are missed. Runs take
    # about 10 seconds, and a 429 is tried once more. Give steps a created_at if that is too rough.
    query = sa.select(sa.func.count()).select_from(steps.join(runs))
    query = query.where(runs.c.created_at > moment, steps.c.kind == "llm")
    with engine.connect() as connection:
        return connection.execute(query).scalar_one()


def add_visit(visitor: str, now: float, most: int, seconds: int) -> int | None:
    """Count one run of this visitor and return its ID, or None if that is more than allowed."""
    with engine.begin() as connection:
        connection.execute(visits.delete().where(visits.c.created_at <= now - seconds))
        row = {"visitor": visitor, "created_at": now}
        key = connection.execute(visits.insert().values(row).returning(visits.c.id)).scalar_one()
    # Saved before counting, so that clicks at the same moment all see each other.
    count = sa.select(sa.func.count()).where(visits.c.visitor == visitor)
    with engine.begin() as connection:
        allowed = connection.execute(count).scalar_one() <= most
    if not allowed:
        drop_visit(key)
    return key if allowed else None


def drop_visit(key: int) -> None:
    with engine.begin() as connection:
        connection.execute(visits.delete().where(visits.c.id == key))


def visits_since(moment: float) -> int:
    query = sa.select(sa.func.count()).where(visits.c.created_at > moment)
    with engine.connect() as connection:
        return connection.execute(query).scalar_one()


def add_eval_result(batch_id: str, case_id: str, run_id: str, scores: dict) -> None:
    row = {"batch_id": batch_id, "case_id": case_id, "run_id": run_id, "scores": scores}
    with engine.begin() as connection:
        connection.execute(eval_results.insert().values(**row, created_at=time.time()))


def get_eval_results(batch_id: str) -> list[dict]:
    query = eval_results.select().where(eval_results.c.batch_id == batch_id)
    with engine.connect() as connection:
        return [
            dict(row) for row in connection.execute(query.order_by(eval_results.c.id)).mappings()
        ]
