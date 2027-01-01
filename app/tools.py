"""The tools the LLM can use. Their descriptions are read by the LLM: treat edits as prompt changes."""

import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Literal

import httpx
from agno.tools.function import Function

from app import db, github
from app.guards import Refused, end_run, without_hidden_characters

# Ends before closing punctuation, so "see https://a.b/c." matches the link alone.
# Also matches forms that browsers accept, such as https:/a.b and http://[::1].
LINK = re.compile(
    r"(?:https?:[/\\]*|[a-z][a-z0-9+.-]{0,20}://|www\.)(?:\[[^\[\]\s]*\]|(?=\S))"
    r"(?:[^\s<>()\[\]\"'`]*[^\s<>()\[\]\"'`.,;:!?*])?",
    re.IGNORECASE,
)
# Text right after a known link that would turn it into a link to another host. That needs an @,
# a % code, or a dot (browsers accept 4 kinds) with a letter after it, as in every real domain.
# A domain has no "(", so only text after the last one counts: get("https://a.b").json() is code.
STRETCHED = re.compile(
    r"[^ \n\t/\\?#]*[@%]"
    r"|(?>(?:[^ \n\t/\\?#]*\()?)"
    r"[^ \n\t/\\?#.\u3002\uff0e\uff61]*[.\u3002\uff0e\uff61][^ \n\t/\\?#]*[^\W_]"
)
HAS_PATH = re.compile(r"[a-z][a-z0-9+.-]*://[^/\\?#]+[/?#]", re.IGNORECASE)  # Its host is final.
# Only "https://" itself, as in "`https://` links fail". Harmless, because nothing follows.
BARE = re.compile(
    r"(?!www\.)(?:https?:[/\\]*|[a-z][a-z0-9+.-]*://)[\"'`)\].,;:!?*]*"
    r"(?: |$)",  # Not a line break or tab: browsers skip those inside a link.
    re.IGNORECASE,
)
MAX_SUMMARY = 800
MAX_RELATED = 3
MAX_CAUSES = 3
MAX_NEXT_STEPS = 5
_OPEN = "<untrusted_content>\n"
READ_TOOLS = ("get_issue", "search_issues", "read_file")
FOUND = re.compile(r"^#(\d+) \[", re.MULTILINE)  # One search result.
LONG_EXCERPT = 600  # Enough to see whether a similar issue is the same problem.
OPEN_FIRST = "Open the most similar search result with get_issue and compare it before you answer."


def untrusted(text: str) -> str:
    # A stranger must not be able to close the mark early.
    text = without_hidden_characters(text)
    text = re.sub("untrusted_content", "untrusted-content", text, flags=re.IGNORECASE)
    return f"{_OPEN}{text}\n</untrusted_content>"


def _is_blank(text: str) -> bool:
    return not without_hidden_characters(text).strip()


def _reads(run: dict) -> list[dict]:
    """Successful read calls. The final answer may only refer to what these returned."""
    steps = db.get_steps(run["id"])
    if run["parent_run_id"]:
        steps = db.get_steps(run["parent_run_id"]) + steps
    # Only kind "tool" really ran. A blocked repeat of a failed call must not count.
    return [
        s for s in steps if s["kind"] == "tool" and not s["is_error"] and s["name"] in READ_TOOLS
    ]


def _check_seen(numbers: list[int], reads: list[dict]) -> None:
    # Compared as text: int() fails on the thousands of digits a stranger could write.
    seen = {n for step in reads for n in re.findall(r"(?<![\w/&])#(\d+)", step["result"])}
    unknown = [f"#{n}" for n in numbers if str(n) not in seen]
    if unknown:
        raise Refused(f"{', '.join(unknown)} never appeared in a tool result. Remove it.")


def _clean_source(source: str, reads: list[dict]) -> str:
    source = source.strip().strip("/")
    if number := re.fullmatch(r"#?([1-9]\d{0,9})", source):
        # Stricter than for related issues: a number that only stands in a text was not read.
        opened = {str(s["args"]["number"]) for s in reads if s["name"] == "get_issue"}
        found = "\n".join(s["result"] for s in reads if s["name"] == "search_issues")
        if number[1] not in opened | set(FOUND.findall(found)):
            raise Refused(f"You have not read #{number[1]}. Remove it.")
        return f"#{number[1]}"
    listings = (_OPEN + github.FOLDER_NOTE, _OPEN + github.MISSING_NOTE)
    files = {
        s["args"]["path"].strip().strip("/")
        for s in reads
        if s["name"] == "read_file" and not s["result"].startswith(listings)
    }
    shown = without_hidden_characters(source)
    if source not in files or (":" in shown and LINK.search(shown)):
        raise Refused(f"{source[:100]} is not an issue or file you have read. Remove it.")
    return shown


def _without_unknown_links(value: Any, reads: list[dict]) -> Any:
    """Remove links that no tool returned, from a text or from every text in a result."""
    known = {link.rstrip("/") for step in reads for link in LINK.findall(step["result"])}

    def check(match: re.Match) -> str:
        if BARE.match(match.string, match.start()):
            return match[0]
        has_host = not match[0].rstrip("/\\").endswith(":")
        if not has_host or match[0].rstrip("/") not in known:
            return "[link removed]"
        if not HAS_PATH.match(match[0]) and STRETCHED.match(match.string, match.end()):
            return "[link removed]"
        return match[0]

    def clean(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: clean(item) for key, item in value.items()}
        if isinstance(value, list):
            return [clean(item) for item in value]
        if not isinstance(value, str):
            return value
        return LINK.sub(check, without_hidden_characters(value))

    return clean(value)


def _without_known(results: str, known: str) -> str:
    """Leave out the issues that the first list already has. Each result has two lines."""
    lines, seen = results.split("\n"), set(FOUND.findall(known))
    pairs = [lines[i : i + 2] for i in range(0, len(lines), 2)]
    new = [line for pair in pairs if not seen & set(FOUND.findall(pair[0])) for line in pair]
    return "\n".join(new)


def make_tools(run: dict, client: httpx.Client) -> list[Function]:
    repo, target, before = run["repo"], run["issue_number"], run["before"]
    title = ""  # Of the target, until the first search has used it.

    def get_issue(number: int) -> str:
        """Read one issue of this repo: title, text, state and date.

        Args:
            number: The issue number.
        """
        nonlocal title
        issue = github.get_issue(client, repo, number, None if number == target else before)
        text = github.describe(issue, github.MAX_OWN_BODY if number == target else github.MAX_BODY)
        if number == target:
            run["closed_as"] = None if before else github.closed_as(issue)
            title = text.partition("\n")[0].partition(": ")[2]
        return untrusted(text)

    def search_issues(query: str) -> str:
        """Search this repo for issues about the same problem. Returns up to 5 results.

        The first search also shows up to 5 results for the title of the issue.

        Args:
            query: Plain words that describe the problem. Search operators are ignored.
        """
        nonlocal title
        by_title, title, similar, by_words = title, "", "", None
        # GitHub ignores upper and lower case.
        same = github.clean_query(query).lower() == github.clean_query(by_title).lower()
        # LLMs search with one or two words. The whole title finds the original more often.
        if github.clean_query(by_title):
            with ThreadPoolExecutor(1) as pool:  # Two different searches run at the same time.
                if not same:
                    by_words = pool.submit(
                        github.search_issues, client, repo, query, target, before
                    )
                try:
                    similar = github.search_issues(
                        client, repo, by_title, target, before, excerpt=LONG_EXCERPT
                    )
                except github.GitHubError:
                    similar = ""  # The search below reports it, if GitHub is really down.
        found = similar if same else ""
        try:
            if by_words:
                found = by_words.result()
            found = found or github.search_issues(client, repo, query, target, before)
        except github.GitHubError as error:
            if not FOUND.search(similar):
                raise
            found = f"This search failed. {error}"
        if FOUND.search(similar):
            found = _without_known(found, similar) or "Nothing else."
            found = f"By the title of this issue:\n{similar}\n\nBy your words:\n{found}"
        hint = f"\n{OPEN_FIRST}" if run["mode"] == "explain" and FOUND.search(found) else ""
        return untrusted(found) + hint

    def read_file(path: str) -> str:
        """Read a text file of this repo, such as README.md or a docs page.

        If the file is missing, you get the names in that folder.

        Args:
            path: Path inside the repo. Leave it empty to list the top folder.
        """
        return untrusted(github.read_file(client, repo, path, before))

    def submit_explanation(
        type: Literal["bug", "feature", "question", "docs"],
        summary: str,
        what_happens: str,
        expected: str | None = None,
        affected_area: str | None = None,
        missing_info: list[str] | None = None,
        duplicate_of: int | None = None,
        related: list[int] | None = None,
        related_reasons: list[str] | None = None,
    ) -> str:
        """Give the final explanation. This ends the run. Do not include advice or fixes.

        Args:
            type: The kind of issue.
            summary: What the issue is about, in simple words. At most 800 characters.
            what_happens: What the reporter sees or asks for.
            expected: What they expected or want. Leave out if not stated.
            affected_area: The part of the project involved. Leave out if unclear.
            missing_info: Details a reader would still need. Leave empty if none.
            duplicate_of: Number of the issue this repeats. Open it with get_issue first.
            related: Up to 3 numbers of other issues on the same topic.
            related_reasons: For each number in related, in the same order: in at most 15 words,
                what both issues have in common.
        """
        if _is_blank(summary) or _is_blank(what_happens):
            raise Refused("summary and what_happens cannot be empty.")
        if len(summary) > MAX_SUMMARY:
            raise Refused(f"summary has {len(summary)} characters. The limit is {MAX_SUMMARY}.")
        reads = _reads(run)
        opened = {s["args"]["number"] for s in reads if s["name"] == "get_issue"}
        if target not in opened:
            raise Refused(f"Read issue #{target} with get_issue first.")
        others = [n for n in dict.fromkeys(related or []) if n not in (target, duplicate_of)]
        if len(others) > MAX_RELATED:
            raise Refused(f"related can hold at most {MAX_RELATED} issues.")
        _check_seen(others, reads)
        if duplicate_of is not None:
            if duplicate_of == target:
                raise Refused("An issue cannot be a duplicate of itself.")
            if duplicate_of not in opened:
                raise Refused("Open the duplicate with get_issue before claiming it.")
        result = {
            "type": type,
            "summary": summary,
            "what_happens": what_happens,
            "expected": expected,
            "affected_area": affected_area,
            "missing_info": [item for item in missing_info or [] if not _is_blank(item)],
            "duplicate_of": duplicate_of,
            "related": others,
        }
        numbers, reasons = related or [], related_reasons or []
        if len(numbers) == len(reasons):  # Else nobody knows which reason belongs to which issue.
            why = dict(zip(numbers, reasons, strict=True))
            if why := {str(n): why[n] for n in others if not _is_blank(why[n])}:
                result["why_related"] = why
        if reason := run.get("closed_as"):
            result["closed_as"] = reason
        end_run(run, "done", result=_without_unknown_links(result, reads))
        return "Saved."

    def submit_suggestion(
        next_steps: list[str],
        confidence: Literal["low", "medium", "high"],
        possible_causes: list[str] | None = None,
        sources: list[str] | None = None,
    ) -> str:
        """Give the final suggestion. This ends the run.

        Args:
            next_steps: 1 to 5 short, practical steps, most useful first.
            confidence: How well the sources support this. Must be low without sources.
            possible_causes: Up to 3 short items. Leave empty if unknown.
            sources: Issues you have read, such as "#12", and file paths you have read.
        """
        causes = possible_causes or []
        if not 1 <= len(next_steps) <= MAX_NEXT_STEPS:
            raise Refused(f"next_steps needs 1 to {MAX_NEXT_STEPS} items.")
        if len(causes) > MAX_CAUSES:
            raise Refused(f"possible_causes can hold at most {MAX_CAUSES} items.")
        if any(_is_blank(item) for item in [*causes, *next_steps]):
            raise Refused("Items cannot be empty.")
        reads = _reads(run)
        checked = list(dict.fromkeys(_clean_source(source, reads) for source in sources or []))
        if not checked and confidence != "low":
            raise Refused("Without sources, confidence must be low.")
        result = {
            "possible_causes": causes,
            "next_steps": next_steps,
            "confidence": confidence,
        }
        # Sources are already checked, and a file name such as docs/www.md is not a link.
        result = _without_unknown_links(result, reads) | {"sources": checked}
        end_run(run, "done", result=result)
        return "Saved."

    def cannot_answer(reason: str) -> str:
        """End the run without an answer.

        Args:
            reason: Why, in one short sentence for the user.
        """
        if _is_blank(reason):
            raise Refused("reason cannot be empty.")
        message = _without_unknown_links(reason, _reads(run))
        end_run(run, "not_answered", result={"message": message})
        return "Saved."

    # The explain agent never gets submit_suggestion: users must ask for suggestions.
    submit = submit_suggestion if run["mode"] == "suggest" else submit_explanation
    tools: list[Callable] = [get_issue, search_issues, read_file, submit, cannot_answer]
    return [Function.from_callable(tool) for tool in tools]
