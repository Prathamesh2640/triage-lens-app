"""Checks that the pinned Agno still offers what the app depends on. No key or internet needed."""

from importlib.metadata import version
from pathlib import Path

from agno.agent import Agent
from agno.db.sqlite import SqliteDb
from agno.tools import tool


def test_agno_is_the_tested_version():
    assert version("agno") == "3.3.5"


def test_agent_accepts_the_options_we_need():
    @tool
    def submit() -> str:
        """Submit."""
        return "ok"

    def hook(function_name, function_call, arguments):
        return function_call(**arguments)

    agent = Agent(tools=[submit], tool_hooks=[hook], telemetry=False)
    assert agent.telemetry is False
    assert agent.tool_hooks == [hook]


def test_agno_database_is_available_for_later(tmp_path):
    # Not used in version 1. Fails if greenlet is missing.
    db = SqliteDb(db_file=str(tmp_path / "test.db"))
    with db.db_engine.connect() as connection:
        assert connection.exec_driver_sql("select 1").scalar() == 1


def test_vercel_installs_the_packages_from_requirements_txt():
    """Vercel prefers pyproject.toml, which lists no packages here. Then the site cannot start."""
    root = Path(__file__).parent.parent
    hidden = root / ".vercelignore"
    assert hidden.exists() and "pyproject.toml" in hidden.read_text(encoding="utf-8").split()


def test_the_website_installs_no_package_that_only_the_evals_use():
    root = Path(__file__).parent.parent
    live, all_of_it = (
        (root / name).read_text(encoding="utf-8")
        for name in ("requirements.txt", "requirements-dev.txt")
    )
    assert "openai==" not in live and "openai==" in all_of_it
