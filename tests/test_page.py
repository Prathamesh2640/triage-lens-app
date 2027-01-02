"""The functions of the page that build links and text to copy, run in Node as a browser would."""

import json
import os
import re
import shutil
import subprocess

import pytest

from app import main

RUN = {
    "id": "abcdefgh12345678",
    "repo": "own/repo",
    "issue_number": 1,
    "title": "Crash on login",
    "made_at": 1798266600,
    "closed": True,
    "titles": {"2": "Login fails", "3": "Old crash"},
    "result": {
        "type": "bug",
        "summary": "Login crashes.",
        "what_happens": "The app closes.",
        "expected": None,
        "affected_area": "Login",
        "missing_info": ["App version", "Browser"],
        "duplicate_of": 3,
        "related": [2, 4],
    },
}
IDEA = {
    "id": "x",
    "repo": "own/repo",
    "status": "done",
    "titles": {"2": "Login fails"},
    "result": {
        "possible_causes": ["A bug"],
        "next_steps": ["Try it"],
        "confidence": "medium",
        "sources": ["#2", "docs/log in.md"],
    },
}
GITHUB = "https://github.com/own/repo"


def in_node(script: str):
    node = shutil.which("node")
    if not node:
        assert not os.getenv("CI"), "Without Node nothing below would be tested."
        pytest.skip("Node is not installed")
    done = subprocess.run(
        [node, "-"], check=False, input=script.encode(), capture_output=True, timeout=30
    )
    assert not done.returncode, done.stderr.decode()
    return json.loads(done.stdout)


def part_of_page(first: str, end: str) -> str:
    text = (main.WEB / "index.html").read_text(encoding="utf-8")
    start = text.index(first)
    return text[start : text.index(end, start)]


def page(expression: str, **values):
    """The value of an expression that uses the page's own functions."""
    script = part_of_page("// Links are built only from", "function suggestion(")
    names = "".join(f"const {name} = {json.dumps(value)};\n" for name, value in values.items())
    return in_node(f"{script}{names}process.stdout.write(JSON.stringify({expression}))")


@pytest.mark.parametrize(
    ("path", "link"),
    [
        ("README.md", f"{GITHUB}/blob/HEAD/README.md"),
        ("docs/log in.md", f"{GITHUB}/blob/HEAD/docs/log%20in.md"),
        ("a#b?c%/ü.md", f"{GITHUB}/blob/HEAD/a%23b%3Fc%25/%C3%BC.md"),
        ("../../other/repo", None),
        ("docs/./x.md", None),
        ("docs\\..\\x.md", None),
        ("", None),
        ("https://evil.example/x", f"{GITHUB}/blob/HEAD/https%3A/evil.example/x"),
    ],
)
def test_a_file_link_never_leaves_the_repo(path, link):
    assert page("fileUrl(run, path)", run=RUN, path=path) == link


def test_a_name_shows_the_title_when_github_gave_one():
    assert page("[2, 4, '2'].map(n => named(run, n))", run=RUN) == [
        "#2 — Login fails",
        "#4",
        "#2 — Login fails",
    ]
    # An answer that was still open in the browser during a release has no titles.
    assert page("named({repo: 'own/repo'}, 2)") == "#2"


def test_the_copied_text_has_every_part():
    text = page("markdown(run, null, 'https://site.example/#abc')", run=RUN)
    assert text.startswith("# Crash on login\n")
    for part in (
        f"[own/repo #1]({GITHUB}/issues/1)",
        "Login crashes.",
        "The app closes.",
        "## What was expected\n\nNot covered in this explanation. Check the original issue.",
        "- App version\n- Browser",
        f"[#3 — Old crash]({GITHUB}/issues/3)",
        f"- [#2 — Login fails]({GITHUB}/issues/2)\n- [#4]({GITHUB}/issues/4)",
        "https://site.example/#abc",
        "Written by AI on December 26, 2026. ",
    ):
        assert part in text, part
    assert "Suggestions" not in text and "null" not in text and "undefined" not in text


def test_suggestions_are_copied_only_when_they_were_asked_for():
    text = page("markdown(run, idea, 'https://site.example/#abc')", run=RUN, idea=IDEA)
    assert "## Suggestions" in text and "- A bug" in text and "- Try it" in text
    assert "Fairly sure" in text and f"[#2 — Login fails]({GITHUB}/issues/2)" in text
    assert f"[docs/log in.md]({GITHUB}/blob/HEAD/docs/log%20in.md)" in text


def test_copied_text_cannot_bring_its_own_links_or_pictures():
    bad = "x ![a](https://evil.example/a.png) <img src=y> [b][c]\n# Big\n`List<int>[0]`"
    run = RUN | {"title": bad, "titles": {"2": bad}, "result": RUN["result"] | {"summary": bad}}
    text = page("markdown(run, null, 'https://site.example/#abc')", run=run)
    outside = re.sub(r"(?<!\\)`[^`]*`", "", text)  # Nothing works inside code.
    assert "evil.example" not in outside and "\n# Big" not in text
    assert not re.search(r"(?<!\\)<img", outside)
    assert text.count("`List<int>[0]`") >= 2  # Code stays as it is.


@pytest.mark.parametrize(
    ("title", "copied"),
    [
        (r"\[x\](https://evil.example)", r"`\[x\](https://evil.example)`"),
        (r"\<img src=y>", r"\\\<img src=y>"),
        # Not code for a reader of Markdown, so nothing in it may be left as it is.
        (r"\`[x](https://evil.example)`", r"\\\``[x](https://evil.example)`\`"),
        ("``a` [x](https://evil.example) `", r"\`\`a\` `[x](https://evil.example)` \`"),
        ("`a` b` [x](https://evil.example)", r"`a` b\` `[x](https://evil.example)`"),
        # GitHub makes links of these without any [ ], and @name also calls that person.
        ("See https://evil.example/a, ok", "See `https://evil.example/a,` ok"),
        ("WWW.evil.example a@evil.example", "`WWW.evil.example` `a@evil.example`"),
        ("Ask @octocat about @types/node", "Ask `@octocat` about `@types/node`"),
        ("`a`https://evil.example`b`", "`a` `https://evil.example` `b`"),
        ("a @ b and https:// alone", "a @ b and https:// alone"),
        ("Use `a[0]` and &lt;b>", r"Use `a[0]` and \&lt;b>"),
    ],
)
def test_text_cannot_undo_the_escaping(title, copied):
    text = page("markdown(run, null, 'https://site.example/#abc')", run=RUN | {"title": title})
    assert text.split("\n")[0] == f"# {copied}"


SHOWN = "(el = (tag, options, ...inside) => inside.flat().filter(x => x !== null).join(' '), "


def test_related_issues_show_why():
    run = RUN | {"result": RUN["result"] | {"why_related": {"2": "Both <i>fail</i>."}}}
    text = page("markdown(run, null, 'https://site.example/#abc')", run=run)
    assert f"- [#2 — Login fails]({GITHUB}/issues/2): Both \\<i>fail\\</i>." in text
    assert f"- [#4]({GITHUB}/issues/4)\n" in text
    shown = page(SHOWN + "related(run))", run=run)
    assert "#2 — Login fails Both <i>fail</i>." in shown and "#4" in shown


def test_a_part_the_ai_left_empty_is_not_called_a_gap_in_the_issue():
    """An empty part only says that the AI gave nothing. The issue may well have it."""
    empty = RUN["result"] | {"affected_area": None, "missing_info": []}
    text = page("markdown(run, null, 'https://site.example/#abc')", run=RUN | {"result": empty})
    assert text.count("Not covered in this explanation. Check the original issue.") == 2
    assert "No missing details were noticed" in text
    whole = (main.WEB / "index.html").read_text(encoding="utf-8")
    for claim in ("The issue does not say", "Not clear from the issue", "Nothing important"):
        assert claim not in whole


@pytest.mark.parametrize("late", ["{id: 'a', mode: 'explain'}", "Promise.reject(Error('gone'))"])
def test_a_late_answer_does_not_replace_the_explanation_opened_after_it(late):
    script = """
let opens = 0;
const waiting = {}, shown = [], box = {}, location = {hash: "#" + "a".repeat(16)};
const $ = () => box, show = run => shown.push(run.id);
const call = path => new Promise(done => { waiting[path.at(-1)] = done; });
"""
    script += part_of_page("async function open()", "\nopen();")
    script += f"""
const first = open();
location.hash = "#" + "b".repeat(16);
const second = open();
waiting.b({{id: "b", mode: "explain"}});
second.then(() => waiting.a({late})).then(() => first)
  .then(() => process.stdout.write(JSON.stringify([shown, box.textContent])));
"""
    assert in_node(script) == [["b"], ""]


@pytest.mark.parametrize("ends", ["done({id: 'a'})", "fail(Error('busy'))"])
@pytest.mark.parametrize("moved", [True, False])
def test_an_answer_does_not_replace_an_explanation_opened_while_waiting(ends, moved):
    script = """
const shown = [], boxes = {}, form = {querySelector: () => ({focus() {}})};
const document = {forms: [form]}, location = {hash: ""}, history = {replaceState() {}};
const $ = id => boxes[id] ??= {value: "link", kids: [], replaceChildren(...kids) { this.kids = kids; }};
const el = (tag, props) => ({tag, ...props, remove() {}}), show = run => shown.push(run.id);
let done, fail;
const call = (path, body) => body ? new Promise((a, b) => { done = a; fail = b; })
  : Promise.resolve({id: "b", mode: "explain"});
"""
    script += part_of_page("async function busy(", "// Links are built only from")
    script += part_of_page("let opens = 0;", "\nopen();")
    script += f"""
form.onsubmit({{preventDefault() {{}}}});
const visit = () => {{ location.hash = "#" + "b".repeat(16); $("result").kids = ["b"]; return open(); }};
({str(moved).lower()} ? visit() : Promise.resolve()).then(() => {ends})
  .then(() => new Promise(next => setTimeout(next)))
  .then(() => process.stdout.write(JSON.stringify([shown, $("result").kids, $("status").kids])));
"""
    shown, result, status = in_node(script)
    if moved:  # The other one stays, and the visitor can still open what they asked for.
        assert shown == ["b"] and result == ["b"]
        assert not ends.startswith("done") or status[0]["href"] == "#a"
    else:
        assert shown == (["a"] if ends.startswith("done") else [])


def test_a_failed_submission_keeps_an_explanation_that_loaded_meanwhile():
    script = """
const boxes = {}, form = {querySelector: () => ({focus() {}})}, history = {replaceState() {}};
const document = {forms: [form]}, location = {hash: "#" + "a".repeat(16)};
const $ = id => boxes[id] ??= {value: "link", kids: [], replaceChildren(...kids) { this.kids = kids; }};
const el = () => {
  const node = {remove() { $("result").kids = $("result").kids.filter(kid => kid !== node); }};
  return node;
};
const show = run => $("result").replaceChildren(run.id);
let load, fail;
const call = (path, body) => new Promise((a, b) => { if (body) fail = b; else load = a; });
const later = () => new Promise(next => setTimeout(next));
"""
    script += part_of_page("async function busy(", "// Links are built only from")
    script += part_of_page("let opens = 0;", "\nopen();")
    script += """
const seen = [], submit = () => form.onsubmit({preventDefault() {}});
const first = open();
submit();
load({id: "a", mode: "explain"});
first.then(() => { fail(Error("busy")); return later(); })
  .then(() => { seen.push($("result").kids); submit(); seen.push($("result").kids.length); fail(Error("busy")); return later(); })
  .then(() => process.stdout.write(JSON.stringify([...seen, $("result").kids])));
"""
    assert in_node(script) == [["a"], 1, []]  # The grey lines of a failed one go away again.
