"""All GitHub calls. GET only: nothing here can change anything on GitHub."""

import base64
import logging
import re
from urllib.parse import quote, unquote

import httpx

log = logging.getLogger(__name__)

MAX_BODY = 6000
MAX_OWN_BODY = 12_000  # The issue that is explained gets more room.
MAX_END = 3000  # Of that, for the end: logs often have the real error in their last lines.
MAX_FILE = 8000
MAX_RESULTS = 5
MAX_NAMES = 100
FOLDER_NOTE = "This is a folder. Names inside:"
MISSING_NOTE = "This file does not exist. Names in"
# Not "completed": GitHub says that about every issue closed before it had reasons.
CLOSED_AS = ("not_planned", "duplicate")
ISSUE_LINK = re.compile(
    r"(?i:(?:https?://)?(?:www\.)?github\.com)/([\w-]+/[\w.-]+)/issues/([1-9]\d{0,8})/?(?:[?#].*)?"
)
LINK_START = re.compile(r"https?:|[a-z][a-z0-9+.-]{0,20}://|www\.", re.IGNORECASE)
# Bug report forms start with these, and would fill the whole excerpt.
TEMPLATE = re.compile(r"(?s:<!--.*?(?:-->|\Z))|^[ \t]*(?:[-*] \[[ xX]\]|#{1,6} ).*$", re.MULTILINE)


class GitHubError(Exception):
    """Its text is short and safe to show to the LLM and the user."""


def _refuse_writes(request: httpx.Request) -> None:
    if request.method != "GET":
        raise RuntimeError("Only GET requests are allowed.")


def make_client(token: str) -> httpx.Client:
    return httpx.Client(
        base_url="https://api.github.com",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "issue-explainer",
        },
        timeout=10,
        event_hooks={"request": [_refuse_writes]},
    )


def parse_issue_link(link: str) -> tuple[str, int] | None:
    match = ISSUE_LINK.fullmatch(link.strip())
    if not match or match[1].endswith(("/.", "/..")):
        return None
    return match[1], int(match[2])


def _get(client: httpx.Client, path: str, params: dict | None = None) -> httpx.Response:
    try:
        response = client.get(path, params=params)
    except httpx.HTTPError as error:
        log.warning("GitHub request failed: %s", type(error).__name__)
        raise GitHubError("GitHub is unavailable. Do not retry this call.") from error
    if response.is_redirect:
        # Not followed: a transferred issue would lead to another repo.
        raise GitHubError("This has moved to another place on GitHub. Do not retry this call.")
    return response


def _check(response: httpx.Response) -> None:
    if response.is_success:
        return
    log.warning("GitHub answered %s for %s", response.status_code, response.url.path)
    if response.status_code == 401:
        raise GitHubError("GitHub refused the token. Do not retry this call.")
    used_up = response.headers.get("x-ratelimit-remaining") == "0"
    if response.status_code == 403 and not used_up and "rate limit" not in response.text.lower():
        raise GitHubError("GitHub refused access. Do not retry this call.")
    if response.status_code in (403, 429):
        raise GitHubError("GitHub's request limit was reached. Do not retry this call.")
    raise GitHubError("GitHub is unavailable. Do not retry this call.")


def _shorten(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    text = text[:limit]
    # Half a link can lead to another site: example.com becomes example.co. Only the last word is
    # searched: a pattern for the whole text took seconds on a text made for that.
    word = "" if text[-1:].isspace() else text.split()[-1]
    half = LINK_START.search(word)
    return text[: len(text) - len(word) + half.start()] if half else text


def _cut(text: str, limit: int) -> str:
    # The LLM must know, or it reports the cut part as missing information.
    note = "\n[Cut here. The original is longer.]"
    return text if len(text) <= limit else _shorten(text, limit) + note


def _cut_middle(text: str, limit: int) -> str:
    """Keep the start and the end. The end starts after a line break or space, never in a link."""
    if len(text) <= limit:
        return text
    tail = text[-MAX_END:]
    end = tail.partition("\n")[2]
    if len(end) < MAX_END // 2:  # One very long line, which would be lost.
        end = "".join(tail.split(None, 1)[1:])
    note = "\n[A part is left out here. The original is longer.]\n"
    return _shorten(text, limit - MAX_END) + note + end


def get_issue(client: httpx.Client, repo: str, number: int, before: str | None = None) -> dict:
    """Evals pass before (YYYY-MM-DD) to hide issues that did not exist yet."""
    response = _get(client, f"/repos/{repo}/issues/{number}")
    if response.status_code in (404, 410):
        raise GitHubError(f"Issue #{number} does not exist in this repo.")
    _check(response)
    issue = response.json()
    if before and issue["created_at"][:10] >= before:
        raise GitHubError(f"Issue #{number} does not exist in this repo.")
    return issue


def is_public(client: httpx.Client, repo: str) -> bool:
    response = _get(client, f"/repos/{repo}")
    if response.status_code == 404:
        return False
    _check(response)
    return response.json().get("private") is False


def closed_as(issue: dict) -> str | None:
    """Why it was closed, for the page. Never for the LLM: it gives away the answer in evals."""
    reason = issue.get("state_reason")
    return reason if issue["state"] == "closed" and reason in CLOSED_AS else None


def describe(issue: dict, limit: int = MAX_BODY) -> str:
    """What the LLM reads."""
    # Labels, comments and the closing reason are left out: they give away the answer in evals.
    kind = "Pull request" if "pull_request" in issue else "Issue"
    text = issue["body"] or "(no description)"
    body = _cut(text, limit) if limit == MAX_BODY else _cut_middle(text, limit)
    return (
        f"{kind} #{issue['number']}: {issue['title']}\n"
        f"State: {issue['state']}\nCreated: {issue['created_at'][:10]}\n\n{body}"
    )


def clean_query(query: str) -> str:
    """Drop search syntax such as repo: and OR, so only our code picks the repo."""
    # Cut first: cutting later could turn NOTICE into NOT.
    plain = re.sub(r'[:()"]|\b(?:AND|OR|NOT)\b', " ", query[:200])
    return " ".join(plain.split())


def find_issues(
    client: httpx.Client, repo: str, query: str, exclude: int, before: str | None = None
) -> tuple[list[dict], bool]:
    """Up to 20 issues of this repo in GitHub's order, and whether GitHub finished the search."""
    words = clean_query(query)
    if not words:
        raise GitHubError("Search needs plain words.")
    older = f"created:<{before} " if before else ""
    params = {"q": f"repo:{repo} is:issue {older}{words}", "per_page": 20}
    response = _get(client, "/search/issues", {**params, "search_type": "hybrid"})
    if not response.is_success:
        response = _get(client, "/search/issues", params)
    _check(response)
    answer = response.json()
    home = f"/repos/{repo}".lower()
    found = [
        item
        for item in answer["items"]
        # The repo is checked again here, in case search syntax ever slips through.
        if item["number"] != exclude
        and item["repository_url"].lower().endswith(home)
        and not (before and item["created_at"][:10] >= before)
    ]
    return found, not answer.get("incomplete_results")


def search_issues(
    client: httpx.Client,
    repo: str,
    query: str,
    exclude: int,
    before: str | None = None,
    excerpt: int = 200,
) -> str:
    found, finished = find_issues(client, repo, query, exclude, before)
    if not finished and not found:
        raise GitHubError("GitHub's search did not finish. Do not retry this call.")
    lines = []
    for item in found[:MAX_RESULTS]:
        body = _shorten(item["body"] or "", MAX_BODY)  # First, so a huge body costs no time.
        text = _shorten(" ".join(TEMPLATE.sub(" ", body).split()), excerpt)
        lines.append(f"#{item['number']} [{item['state']}] {item['title']}\n  {text}")
    return "\n".join(lines) or "No issues found."


def safe_path(path: str) -> str:
    """Return a URL-safe path inside the repo, or refuse one that tries to leave it."""
    parts = [part for part in path.strip().split("/") if part]
    if any(part in (".", "..") for part in parts) or "\\" in path:
        raise GitHubError("This path is not allowed. Use a path inside the repo.")
    return "/".join(quote(part, safe="") for part in parts)


def _names(folder: list[dict]) -> str:
    names = [item["name"] + ("/" if item["type"] == "dir" else "") for item in folder]
    more = ["[Cut here. The folder has more.]"] if len(names) > MAX_NAMES else []
    return "\n".join(names[:MAX_NAMES] + more)


def _version_before(client: httpx.Client, repo: str, day: str) -> dict:
    params = {"until": f"{day}T00:00:00Z", "per_page": 1}
    response = _get(client, f"/repos/{repo}/commits", params)
    if response.status_code != 409:  # An empty repo.
        _check(response)
    if response.status_code == 409 or not response.json():
        raise GitHubError("This file does not exist.")
    return {"ref": response.json()[0]["sha"]}


def read_file(client: httpx.Client, repo: str, path: str, before: str | None = None) -> str:
    """Evals pass before (YYYY-MM-DD): the docs of today may already contain the fix."""
    safe = safe_path(path)
    base = f"/repos/{repo}/contents"
    version = _version_before(client, repo, before) if before else None
    response = _get(client, f"{base}/{safe}", version)
    note = ""
    if response.status_code == 404:
        for folder in dict.fromkeys([safe.rpartition("/")[0], ""]):
            response = _get(client, f"{base}/{folder}", version)
            if response.status_code != 404:
                note = f"{MISSING_NOTE} /{unquote(folder)}:\n"
                break
        else:
            raise GitHubError("This file does not exist.")
    _check(response)
    content = response.json()
    if isinstance(content, list):
        return (note or f"{FOLDER_NOTE}\n") + _names(content)
    if note:  # The path went through a file, such as README.md/foo.
        raise GitHubError("This file does not exist.")
    if content.get("encoding") != "base64":
        raise GitHubError("This is not a text file, or it is too large.")
    text = base64.b64decode(content["content"]).decode("utf-8", errors="replace")
    if "\0" in text:
        raise GitHubError("This is not a text file, or it is too large.")
    return _cut(text, MAX_FILE)
