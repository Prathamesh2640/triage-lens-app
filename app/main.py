"""The website: one page and a small JSON API."""

import hashlib
import hmac
import ipaddress
import logging
import os
import re
import secrets
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Literal

import httpx
from agno.models.base import Model
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi import Path as UrlPath
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from app import agent, cli, db
from app.github import GitHubError, is_public, make_client, parse_issue_link
from app.guards import FINAL_TOOLS, MAX_COST_USD, STUCK_SECONDS
from app.models import build_model
from app.tools import READ_TOOLS

log = logging.getLogger(__name__)

WEB = Path(__file__).parent.parent / "web"
BOT_CHECK = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
RUNS_PER_HOUR = 10
DAILY_COST_USD = 0.50
LLM_CALLS_PER_MINUTE = 15  # Gemini's free tier, for the whole site.
USUAL_LLM_CALLS = 5  # What one more run needs, measured with explain_v10.
REUSE_SECONDS = 86400  # After a day the issue may have changed, so it is explained again.
NOT_SET_UP = "The site is not available right now. Please try again later."
NOT_FINISHED = "This one could not be finished. Please try again, or try another issue."
NOT_OPENED = (
    "This issue could not be opened. Check the link and make sure the issue is public, "
    "or try again later."
)

# The AI can repeat an error text that was meant for it. Visitors came for the issue, not for this.
INSIDE = re.compile(
    r"\b(?:tools?|tokens?|agent|LLM|prompt|(?:request|rate) limit|retry this call|"
    + "|".join(READ_TOOLS + FINAL_TOOLS)
    + r")\b",
    re.IGNORECASE,
)


def start_logging() -> None:
    logging.basicConfig(format="%(asctime)s %(message)s")
    cli.filter_logs()


def ready() -> None:
    """Connect on the first API request. The tables are created then, if they are missing."""
    if hasattr(db, "engine"):
        return
    if os.getenv("VERCEL") and not os.getenv("DATABASE_URL"):  # It cannot save to a local file.
        log.error("DATABASE_URL is missing")
        raise HTTPException(503, NOT_SET_UP)
    cli.open_database()


# Without the automatic API pages: visitors need only our own page.
app = FastAPI(
    dependencies=[Depends(start_logging)], docs_url=None, redoc_url=None, openapi_url=None
)
NEEDS_DATABASE = [Depends(ready)]  # Every /api route. The page and its fonts work without it.


RunId = Annotated[str, UrlPath(pattern=r"^[\w-]+$")]


class Click(BaseModel):
    token: str = Field(max_length=2048)


class NewRun(Click):
    link: str = Field(max_length=300)


def check_human(token: str) -> None:
    secret = os.getenv("TURNSTILE_SECRET_KEY")
    try:
        if not secret:
            raise ValueError("TURNSTILE_SECRET_KEY is missing")
        fields = {"secret": secret, "response": token}
        reply = httpx.post(BOT_CHECK, data=fields, timeout=10)
        if reply.is_server_error:
            reply.raise_for_status()
        answer = reply.json()  # A wrong key arrives as 400, with the reason inside.
        if not isinstance(answer, dict):
            raise TypeError("The answer is not an object")
    except (httpx.HTTPError, TypeError, ValueError) as error:
        log.exception("The bot check failed to run")
        raise HTTPException(
            503, "We cannot check that you are a person right now. Please try again later."
        ) from error
    if answer.get("success") is not True:
        reasons = answer.get("error-codes") or []
        log.error("The bot check said no: %s", reasons)
        if "invalid-input-secret" in reasons:
            raise HTTPException(503, NOT_SET_UP)
        raise HTTPException(403, "We could not confirm that you are a person. Please try again.")


def visitor_of(request: Request) -> str:
    """A keyed hash, so the address itself is never saved."""
    # Vercel sets this header itself, so visitors cannot invent an address.
    address = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    address = address or (request.client.host if request.client else "")
    try:
        if ipaddress.ip_address(address).version == 6:  # One home owns a whole /64 network.
            address = str(ipaddress.ip_network(f"{address}/64", strict=False))
    except ValueError:
        pass  # Not an address: use the text as it is.
    key = os.environ["TURNSTILE_SECRET_KEY"].encode()
    return hmac.new(key, address.encode(), hashlib.sha256).hexdigest()


@contextmanager
def counted(request: Request) -> Iterator[Callable[[], None]]:
    """Count this click as a run, unless the function it gives is never called.

    Whatever went wrong before the start cost nothing. After it the AI may have been paid.
    """
    visit = check_budget(request)
    started: list[bool] = []
    try:
        yield lambda: started.append(True)
    finally:
        if not started:
            db.drop_visit(visit)


def check_budget(request: Request) -> int:
    """Return the ID of the visit it saved."""
    now = time.time()
    if db.cost_since(now - 86400) + MAX_COST_USD > DAILY_COST_USD:
        raise HTTPException(429, "The site has reached its daily limit. Try again tomorrow.")
    visit = db.add_visit(visitor_of(request), now, RUNS_PER_HOUR, 3600)
    if visit is None:
        raise HTTPException(
            429,
            f"You can ask {RUNS_PER_HOUR} times an hour, suggestions included. Try again later.",
        )
    # A run that just started has not saved its cost yet, so its limit is counted as spent.
    started = db.visits_since(now - STUCK_SECONDS)
    if db.cost_since(now - 86400) + started * MAX_COST_USD > DAILY_COST_USD:
        db.drop_visit(visit)
        raise HTTPException(429, "The site is busy. Try again in a few minutes.")
    # Else Gemini would refuse this run, and those already going, halfway. Runs that just started
    # have not saved their calls yet, so each visit, this one too, counts as a usual run.
    calls = db.llm_calls_since(now - 60) + USUAL_LLM_CALLS
    if max(calls, db.visits_since(now - 60) * USUAL_LLM_CALLS) > LLM_CALLS_PER_MINUTE:
        db.drop_visit(visit)
        raise HTTPException(429, "The site is busy. Try again in a minute.")
    return visit


def connect() -> tuple[Model, httpx.Client]:
    """A new pair for each run, because the guards of a run are attached to its model."""
    keys = os.getenv("GEMINI_API_KEY"), os.getenv("GITHUB_TOKEN")
    if not all(keys):
        log.error("GEMINI_API_KEY or GITHUB_TOKEN is missing")
        raise HTTPException(503, NOT_SET_UP)
    return build_model(str(keys[0])), make_client(str(keys[1]))


def check_public(client: httpx.Client, repo: str) -> None:
    """The token should not reach private repos, but anyone could read what it finds there."""
    try:
        public = is_public(client, repo)
    except GitHubError:  # Already logged.
        public = False
    if not public:
        raise HTTPException(404, NOT_OPENED)


def _message(run: dict) -> str | None:
    """Why there is no answer, without a word about how the product works inside."""
    if run["status"] == "done":
        return None
    if run["stop_reason"] in cli.STOP_MESSAGES:
        return NOT_FINISHED
    if (run["mode"], run["status"]) == ("explain", "not_answered"):
        opened = [s for s in db.get_steps(run["id"]) if s["name"] == "get_issue"]
        if all(step["is_error"] for step in opened):  # Then the AI only repeats an error text.
            return NOT_OPENED
    message = (run["result"] or {}).get("message")
    if run["status"] == "not_answered" and INSIDE.search(message or ""):
        return NOT_FINISHED
    return message


def view(run_id: str) -> dict:
    """What a visitor may see. The steps stay with the owner: python -m app.cli trace <run id>."""
    run = db.get_run(run_id)
    if not run or db.is_from_eval(run):
        raise HTTPException(
            404, "This explanation was not found. Paste the issue link to get a new one."
        )
    if run["status"] == "running":
        db.give_up_stuck(run_id, STUCK_SECONDS)
        run = db.get_run(run_id) or run
    kept = {key: run[key] for key in ("id", "mode", "repo", "issue_number", "status")}
    result = run["result"] if run["status"] == "done" else None
    steps = db.get_steps(run_id) if result else []
    known = agent.titles(steps)
    if result and run["mode"] == "explain":
        # GitHub's own line, after our mark and the title. The text below it is a stranger's.
        kept["closed"] = agent.issue_text(run, steps).split("\n")[2] == "State: closed"
        named = [*result["related"], result["duplicate_of"]]
    else:
        named = [source.removeprefix("#") for source in (result or {}).get("sources", [])]
        if result:  # A suggestion may name what the explanation before it had read.
            known = agent.titles(db.get_steps(run["parent_run_id"])) | known
    if run["mode"] == "explain":
        kept |= {"title": known.get(str(run["issue_number"])), "made_at": run["created_at"]}
    kept["titles"] = {str(n): known[str(n)] for n in named if str(n) in known}
    return kept | {"result": result, "message": _message(run)}


@app.post("/api/runs", dependencies=NEEDS_DATABASE)
def start_run(click: NewRun, request: Request) -> dict:
    issue = parse_issue_link(click.link)
    if not issue:
        raise HTTPException(
            400,
            "This is not a link to a GitHub issue. "
            "It should look like https://github.com/owner/repo/issues/123",
        )
    check_human(click.token)
    saved = db.get_explanation(*issue, agent.EXPLAIN_VERSION, time.time() - REUSE_SECONDS)
    if saved:
        return view(saved["id"])
    with counted(request) as on_start:
        model, client = connect()
        with client:
            check_public(client, issue[0])
            try:
                run = agent.explain(*issue, model, client, on_start=on_start, only_one=True)
            except agent.AlreadyExplaining as error:
                raise HTTPException(409, str(error)) from error
    return view(run["id"])


@app.post("/api/runs/{run_id}/suggestion", dependencies=NEEDS_DATABASE)
def start_suggestion(run_id: RunId, click: Click, request: Request) -> dict:
    check_human(click.token)
    try:
        parent = agent.finished_explanation(run_id)
        if db.is_from_eval(parent):
            raise agent.CannotSuggest("No finished explanation was found.")
        saved = db.get_suggestion(run_id)
        if saved and saved["status"] == "done":
            return view(saved["id"])
        with counted(request) as on_start:
            model, client = connect()
            with client:
                check_public(client, parent["repo"])
                run = agent.suggest(run_id, model, client, on_start=on_start)
    except agent.CannotSuggest as error:
        raise HTTPException(409, str(error)) from error
    return view(run["id"])


@app.get("/api/runs/{run_id}", dependencies=NEEDS_DATABASE)
def read_run(run_id: RunId) -> dict:
    return view(run_id)


@app.get("/figtree-{weight}.woff2")
def font(weight: Literal["400", "600"]) -> FileResponse:
    keep = {"Cache-Control": "public, max-age=604800"}
    return FileResponse(WEB / f"figtree-{weight}.woff2", media_type="font/woff2", headers=keep)


@app.get("/")
def page() -> HTMLResponse:
    if not os.getenv("TURNSTILE_SITE_KEY"):
        load_dotenv()  # On a PC, the page may be asked for before anything else has read .env.
    if not os.getenv("TURNSTILE_SITE_KEY"):
        log.error("TURNSTILE_SITE_KEY is missing")
    nonce = secrets.token_urlsafe(16)
    text = (WEB / "index.html").read_text(encoding="utf-8").replace("__NONCE__", nonce)
    text = text.replace("__SITE_KEY__", os.getenv("TURNSTILE_SITE_KEY", ""))
    cloudflare = "https://challenges.cloudflare.com"
    rules = (
        f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
        f"connect-src 'self' {cloudflare}; frame-src {cloudflare}; img-src data:; font-src 'self'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )
    headers = {"Content-Security-Policy": rules, "X-Content-Type-Options": "nosniff"}
    return HTMLResponse(text, headers=headers | {"Referrer-Policy": "no-referrer"})
