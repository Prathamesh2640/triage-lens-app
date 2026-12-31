"""Fakes shared by the tests: a pretend GitHub that records every request."""

import base64
import os

import httpx
import pytest
import sqlalchemy as sa

from app import cli, db
from app.models import scripted_model

REPO = "own/repo"


def issue_json(number, title="Crash on login", body="It crashes.", repo=REPO, **extra):
    return {
        "number": number,
        "title": title,
        "body": body,
        "state": "closed",
        "state_reason": "SECRET-REASON",
        "created_at": "2024-01-02T03:04:05Z",
        "labels": [{"name": "SECRET-LABEL"}],
        "comments": 99,
        "repository_url": f"https://api.github.com/repos/{repo}",
        **extra,
    }


def file_json(text):
    return {
        "type": "file",
        "encoding": "base64",
        "content": base64.b64encode(text.encode()).decode(),
    }


class FakeGitHub:
    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.issues = {1: issue_json(1), 2: issue_json(2, title="Login fails")}
        self.files = {
            "README.md": file_json("Read me"),
            "docs": [{"name": "guide.md", "type": "file"}],
        }
        self.files[""] = [{"name": "README.md", "type": "file"}, {"name": "docs", "type": "dir"}]
        self.found = [self.issues[1], self.issues[2]]
        self.search_status = {}  # search type -> status code
        self.down = False
        self.repo = {"private": False}  # What GitHub says about every repo.

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            raise httpx.ConnectError("no network, token=SECRET-TOKEN")
        path = request.url.path
        if path == "/search/issues":
            kind = request.url.params.get("search_type", "normal")
            status = self.search_status.get(kind, 200)
            return httpx.Response(status, json={"items": self.found})
        if path.startswith("/repos/") and path.count("/") == 3:
            return httpx.Response(200 if self.repo else 404, json=self.repo)
        prefix = f"/repos/{REPO}/"
        if path.startswith(prefix + "issues/"):
            found = self.issues.get(int(path.rsplit("/", 1)[1]))
        else:
            found = self.files.get(path.removeprefix(prefix + "contents").strip("/"))
        return httpx.Response(200, json=found) if found else httpx.Response(404, json={})

    @property
    def paths(self):
        return [request.url.path for request in self.requests]


@pytest.fixture
def github():
    return FakeGitHub()


@pytest.fixture
def client(github):
    transport = httpx.MockTransport(github.handle)
    with httpx.Client(transport=transport, base_url="https://api.github.com") as fake:
        yield fake


@pytest.fixture(autouse=True)
def database(tmp_path):
    if url := os.getenv("TEST_POSTGRES_URL"):  # Set by CI. The site itself runs on Postgres.
        assert url.endswith("/triage_test"), "Every table of this database is deleted."
        db.connect(url)
        db.metadata.drop_all(db.engine)
        db.connect(url)
        yield
        db.engine.dispose()
        return
    db.connect(f"sqlite:///{tmp_path / 'test.db'}")
    # Test data may be lost in a power cut, so do not wait for the disk. Much faster.
    sa.event.listen(db.engine, "connect", lambda raw, _: raw.execute("PRAGMA synchronous=OFF"))
    db.engine.dispose()
    yield


@pytest.fixture(autouse=True)
def no_tracing(monkeypatch):
    """Tests never send anything. An empty value also stops .env from filling it in."""
    for name in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL"):
        monkeypatch.setenv(name, "")


@pytest.fixture
def run():
    return db.create_run(
        mode="explain", repo=REPO, issue_number=1, model="scripted", prompt_version="t"
    )


def explanation(**changes):
    """A final tool call with valid arguments."""
    arguments = {
        "type": "bug",
        "summary": "Login crashes.",
        "what_happens": "The app closes.",
        "expected": "Login works.",
        "affected_area": "Login",
        "missing_info": ["App version"],
        "duplicate_of": None,
        "related": [],
    }
    return ("submit_explanation", arguments | changes)


@pytest.fixture
def terminal(monkeypatch, client):
    """Run a terminal command with a scripted model instead of the real one."""

    def start(*argv, replies=()):
        model = scripted_model(lambda turn: replies[turn - 1] if turn <= len(replies) else "bye")
        monkeypatch.setattr(cli, "connect", lambda: (model, client))
        cli.main(list(argv))
        return model

    return start
