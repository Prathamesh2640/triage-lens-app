"""How many free Gemini calls are left today, counted from the databases on this PC. No AI."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from app import db
from app.guards import MAX_LLM_CALLS
from app.models import MODEL_ID

DAILY_CALLS = 500  # What Google allowed on 24 December 2026. It can change without notice.
KEEP_FOR_SITE = 25  # About five explanations. The live site uses the same key.
CALLS = """
    select distinct runs.id || ':' || steps.position from steps join runs on runs.id = steps.run_id
    where steps.kind = 'llm' and runs.model = ? and runs.created_at >= ?"""


def day_start(now: datetime) -> datetime:
    """Google counts from midnight in California."""
    there = now.astimezone(ZoneInfo("America/Los_Angeles"))
    return there.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)


def database() -> Path:
    if db.engine.dialect.name != "sqlite":
        raise SystemExit("This works only with a local database, never with the one of the site.")
    return Path(str(db.engine.url.database)).resolve()


def used(now: datetime | None = None) -> int:
    """Every try counts, failed ones too. A copied database repeats the runs of the first."""
    since = day_start(now or datetime.now(UTC)).timestamp()
    calls: set[str] = set()
    for file in database().parent.glob("*.db"):
        with closing(sqlite3.connect(f"{file.as_uri()}?mode=ro", uri=True)) as connection:
            if connection.execute("select 1 from sqlite_master where name = 'steps'").fetchone():
                calls |= {row[0] for row in connection.execute(CALLS, (MODEL_ID, since))}
    return len(calls)


def left() -> int:
    return max(0, DAILY_CALLS - KEEP_FOR_SITE - used())


def enough(calls: int = MAX_LLM_CALLS) -> bool:
    """Whether one more run fits, even if it needs every call it may make."""
    room = left()
    if room < calls:
        print(
            f"Stopped: {room} of the free calls are left for today, and one run may need {calls}."
        )
    return room >= calls


def report() -> str:
    start, room = day_start(datetime.now(UTC)), left()
    return "\n".join(
        [
            f"Gemini calls since {start.astimezone():%d %B %H:%M}, on this PC's clock",
            f"Allowed a day              {DAILY_CALLS} (a setting, Google does not report it)",
            f"Made from this PC          {used()}",
            f"Kept for the site          {KEEP_FOR_SITE}",
            f"Left for experiments       {room}",
            f"This is enough for {room // MAX_LLM_CALLS} runs, if each needs all {MAX_LLM_CALLS} calls.",
            "Calls made by the live site are not counted: they are in its own database.",
        ]
    )
