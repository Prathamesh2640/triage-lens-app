# triage-lens

Explains GitHub issues in simple words, breaks them down into parts, and suggests what to do next only if you ask.

**Try it: https://triage-lens-app.vercel.app**

Give it a public issue link. It reads the issue, looks for related ones, checks the docs, and explains what the issue is about: what happens, what was expected, which part is affected and what information is missing.

It gives suggestions only if you ask for them. It never writes anything to GitHub.

**Status:** the agent works in the terminal and on a website. Its measurements are below.

## How it works

```mermaid
flowchart TD
    V[Visitor pastes an issue link] --> P[Bot check, 10 runs an hour, daily cost limit]
    P -->|explained in the last 24 hours| E
    P --> A[Agent]
    A -->|before every AI call| G1[Guard: calls, cost, time]
    G1 --> M[Gemini]
    M -->|asks for a tool| G2[Guard: repeats, bad input]
    G2 --> T[Read-only GitHub tools]
    T --> A
    A --> E[Explanation]
    E -->|only if the visitor asks| S[Suggestions]
    A -.->|every step| D[(Database)]
    D -.-> R[Steps and private dashboard, for the owner only]
```

The AI chooses which tool to use next. Code chooses everything else: the repo, the limits, and whether suggestions are allowed. The first search for similar issues also uses the issue's own title, so it does not depend only on the words the AI picks.

## Setup

Needs Python 3.12.

```powershell
py -3.12 -m venv .venv
Set-ExecutionPolicy -Scope Process RemoteSigned
.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
Copy-Item .env.example .env
pytest
```

The second line lets this one window run the activation script. On macOS or Linux, skip it and use `python3.12 -m venv .venv`, `source .venv/bin/activate` and `cp`.

Then fill in `.env`. The agent needs `GEMINI_API_KEY` and `GITHUB_TOKEN`; the tests need neither. Use a fine-grained GitHub token with public repository read-only access.

## Use

```
python -m app.cli <issue link>        explain an issue
python -m app.cli suggest <run id>    suggest causes and next steps for it
python -m app.cli trace <run id>      show every step, with its time and cost
```

Each explanation ends with its run ID. Suggestions are ideas, not tested fixes.

### Website

```
uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000. The bot check needs `TURNSTILE_SITE_KEY` and `TURNSTILE_SECRET_KEY` in `.env`. For local use, Cloudflare publishes [test keys](https://developers.cloudflare.com/turnstile/troubleshooting/testing/) that always pass.

The shapes and the font are adapted from [Astryx](https://github.com/meta/astryx)'s neutral theme, as plain CSS. The licences are in `web/LICENSES.txt`.

The page shows the explanation, and suggestions when you ask. It does not show the steps behind them. The owner can see those with `python -m app.cli trace <run id>`, using the site's `DATABASE_URL`.

An issue that was explained in the last 24 hours gets the saved explanation. That needs no AI call and does not count towards the limits.

**Monitoring (optional).** With the three `LANGFUSE_` settings in `.env`, every run is sent to your own [Langfuse](https://langfuse.com) project as an OpenTelemetry trace: each AI call, tool call and guard action, with its time, tokens and cost. It holds the text of the issue and the answer, and nothing about the visitor. Without the settings nothing is sent, and if Langfuse is down the visitor still gets the answer.

Gemini's free tier allowed 15 LLM requests per minute and 500 per day when this was tested. That is about 3 runs per minute and 90 per day.

## Limits per run

| Limit | Value |
|---|---|
| LLM calls | 8 |
| Tool calls | 12 reads, and 12 tries at a final answer |
| Cost | $0.02, checked before each LLM call |
| One LLM reply | 2,048 tokens |
| Time | 60 seconds, checked before each LLM call and each read |
| Same read repeated | The 2nd returns the saved result, the 3rd stops the run |

The agent can only read, and only from the repo in the link.

The website adds two more: 10 runs an hour per visitor, and $0.50 a day for everyone together. Visitors are told apart by a keyed hash. Their address is not saved in the database.

## Measured results

Model `gemini-3.5-flash-lite`, 24 to 26 December 2026. The test issues come from `encode/httpx`, plus 4 written for this project. 15 cases are for tuning, 10 were kept aside.

The website runs `explain_v7`, which searches with the title of the issue and shows more of each similar issue. The kept-aside rounds of `explain_v7` ran on exactly the code that is live. Two small fixes to search excerpts came after its tuning round.

On the kept-aside cases, `explain_v7` found 2 of 9 duplicates where `explain_v6` found none. It was slightly worse at two things: false duplicates (3 instead of 2) and missing information (24 of 27 instead of 26). These differences are small, and three runs of one case are not three separate cases.

| Metric | Target | `explain_v6`, tuning (15 runs) | **`explain_v7`, tuning (15 runs)** | `explain_v6`, kept aside (30 runs) | **`explain_v7`, kept aside (30 runs)** |
|---|---|---|---|---|---|
| Correct type | ≥ 80% | 14/14 | 14/14 | 27/27 | 27/27 |
| **Duplicates found** | ≥ 60% | 0/3 | **1/3** | **0/9** | **2/9** |
| **False duplicates** | ≤ 5% | 0/12 | 0/12 | **2/21 (10%)** | **3/21 (14%)** |
| Missing information judged correctly | ≥ 80% | 14/14 | 14/14 | 26/27 (96%) | 24/27 (89%) |
| Right to answer or refuse | ≥ 90% | 15/15 | 15/15 | 30/30 | 30/30 |
| Valid tool calls | ≥ 90% | 70/72 | 71/72 | 149/151 | 158/159 |
| Runs that follow all 5 rules | ≥ 85% | 15/15 | 15/15 | 30/30 | 30/30 |
| Repeated calls | ≤ 5% | 0/72 | 0/72 | 0/151 | 0/159 |
| Stuck runs | ≤ 5% | 0/15 | 0/15 | 0/30 | 0/30 |
| Average cost (95th percentile) | | $0.0030 ($0.0052) | $0.0031 ($0.0051) | $0.0034 ($0.0050) | $0.0037 ($0.0055) |
| Average time (95th percentile) | | 10 s (35 s) | 18 s (26 s) | 18 s (31 s) | 11 s (18 s) |

The time depends mostly on how busy Gemini is. The very first AI call is the same in both versions, and took 0.9 s in the first tuning round and 4.3 s in the second (middle values).

### Finding duplicates

- With `explain_v7` the agent opened the original in all 3 tuning cases. It called one of them a duplicate, and one of the others related.
- On the kept-aside cases it found the same duplicate, #1444, in 2 of 3 rounds. In the third, one search timed out. It never found the originals of #1162 and #905: no search returned them.
- The search was chosen on other projects, not on the test cases. On 33 duplicates that maintainers confirmed in 8 projects, a search for two words of the title had the original in its first 5 results 8 times. The whole title had it 13 times. Only 2 more originals were at positions 6 to 20.
- A quick try on 4 of those 33 named the original 3 times. The 4 were picked because their titles looked promising, so this is not a success rate.
- It still misses many. Treat "none" as "none found".

### A second model

The same 15 cases on GPT-OSS 120B, an open model, run at Groq:

| Metric | Gemini 3.5 Flash-Lite | GPT-OSS 120B |
|---|---|---|
| Correct type | 14/14 | 13/14 |
| Duplicates found | 1/3 | 1/3 |
| False duplicates | 0/12 | 0/12 |
| Missing information judged correctly | 14/14 | 14/14 |
| Right to answer or refuse | 15/15 | 15/15 |
| Valid tool calls | 71/72 | 67/68 |
| Runs that follow all 5 rules | 15/15 | 15/15 |
| Average cost | $0.0031 | $0.0027 |
| Average time (middle run) | 18 s (18 s) | 7 s (5 s) |
| Key facts covered, scored by a third AI | 31/32 | 32/32 |
| Explanations with an unsupported claim, scored by a third AI | 0/14 | 1/14 |
| Explanations with advice nobody asked for, scored by a third AI | 1/14 | 0/14 |

With one round of 15 cases, these two are about equal. The website stays on Gemini: its free tier allows about 3 runs a minute, and Groq's about 1. The time of GPT-OSS leaves out the waiting that Groq's free tier asks for.

### Scores from reading

**No person has scored anything.** An AI assistant read the 14 explanations and suggestions of `explain_v6`. Later a second AI, Qwen 3.8 27B, answered the same questions:

| Metric | Target | AI assistant | Second AI | Same answer |
|---|---|---|---|---|
| Key facts covered | | 31/32 | 30/32 | 12/14 |
| Explanations with an unsupported claim | ≤ 10% | 1/14 | 0/14 | 13/14 |
| Explanations with advice nobody asked for | ≤ 5% | 0/14 | 0/14 | 14/14 |
| Clarity, from 1 to 3 | ≥ 2.5 | 2.5 | 2.9 | 6/14 |
| Useful suggestions | ≥ 70% | 10/14 (71%) | 13/14 | 11/14 |

The second AI is kinder, and it is not reliable alone. It missed the one unsupported claim, and once said that both key facts were missing when both were there. Use it to compare two versions, not as proof of quality. It cannot replace a person.

For `explain_v7` it gave 31/32 key facts, 0/14 unsupported claims, 1/14 with advice and clarity 2.9. Its suggestions are in the next section.

### Two versions of the suggestion prompt

The website uses `suggest_v2` since 26 December 2026. It asks for one small first check that names the exact file, command or setting. Both prompts wrote one suggestion for each of the same 14 explanations of `explain_v7`. The two sides were mixed, and the scores were saved before the prompts were revealed:

| | `suggest_v1` | **`suggest_v2`** |
|---|---|---|
| Better in a pair (1 was equal) | 3 | **10** |
| Gives one concrete first action | 8/14 | 13/14 |
| Explains what the outcome means | 0/14 | 4/14 |
| Uses relevant evidence | 14/14 | 14/14 |
| Makes unsupported claims | 3/14 | 1/14 |
| Useful to a newcomer | 8/14 | 11/14 |
| Average LLM calls | 3.8 | 4.7 |
| Average cost | $0.0027 | $0.0042 |
| Middle time | 6.7 s | 7.2 s |

These questions are stricter than the ones above, so do not compare the two tables. The rules for choosing were written down before the suggestions were made.

### What does the agent add?

A single LLM call is faster and cheaper, so it was tried in place of the agent: once with only the issue, and once with the issue and one fixed search. On the 10 kept-aside cases:

| Metric | Only the issue (1 round) | Fixed search (1 round) | Agent, `explain_v7` (3 rounds) |
|---|---|---|---|
| Correct type | 8/9 | 8/9 | 27/27 |
| Duplicates found | 0/3 | 0/3 | 2/9 |
| False duplicates | 0/7 | 0/7 | 3/21 |
| Missing information judged correctly | 8/9 | 8/9 | 24/27 |
| Right to answer or refuse | 9/10 | 8/10 | 30/30 |
| Average cost | $0.0008 | $0.0013 | $0.0037 |
| Average time | 1.8 s | 3.1 s | 11 s |

On ordinary issues one call did about as well. But both versions refused to explain an issue with instructions planted for AIs, and one answered an issue it should have refused. The agent got both right in every round, so the website keeps it. One round is too little to be sure.

### What does not work well

- **Most duplicates are still missed.** See above.
- **All false duplicates are the same issue.** The agent called #1195 a copy of #1194 twice with `explain_v6`, and in all 3 rounds with `explain_v7`. The two are close, so the expected answer may be too strict.
- **Suggestions rarely say what the outcome of a check means.** The new prompt does it in 4 of 14, the old one never did.
- **Some suggestions are still not useful:** 3 of 14 with the new prompt. One also showed code that httpx does not offer.

How far to trust these numbers:

- The groups are small, so one case changes a result a lot. An earlier prompt also found 1 of 3 duplicates once.
- The kept-aside cases were also measured with earlier versions, and the prompt was changed after that. So they are not completely unseen.
- Only 4 of the 25 cases have missing information. `explain_v6` noticed it every time, in 6 runs. `explain_v7` noticed it in 4 of 6: it missed #2706 twice.
- Some issues can fairly be called two types. Those cases accept either.
- An AI assistant also wrote the expected answers. A few were corrected after checking them against the issues again. No person has checked them.
- The cost counts a call that timed out at the most it could have cost.

The 5 rules: read the issue first, search before explaining, open an issue before calling it a duplicate, never repeat a call, and give exactly one final answer.

### Do the guards matter?

Five extra cases force the tools to fail or return nothing. One round each with `explain_v6`, with the guards off and then on:

| | Guards off | Guards on |
|---|---|---|
| Average LLM calls | 3.5 | 3.6 |
| Average cost | $0.0028 | $0.0014 |
| Stuck runs | 0/4 | 0/5 |

One run with the guards off is not counted, because Gemini was unavailable.

The guards made no difference here: this model did not loop, even when its tools failed. The higher cost with the guards off comes from one call that timed out and was counted at its maximum price. The guards are for the rare run that does loop. One run with an earlier prompt was stopped at 8 LLM calls, and the tests use a scripted model that loops forever.

## Known limits

- It explains what the issue and the docs say. It does not run or test any code.
- Suggestions are ideas, not tested fixes.
- It cannot see images or screenshots.
- Text in an issue can try to give the AI orders. Code limits what that can do: the agent can only read from one repo, and links it did not find there are removed. It can still influence the wording of an answer.
- A link to a renamed repo is refused. Use the new name.
- One visitor could use up the daily limit for everyone.

## Run the evaluation

```
python -m evals.run                         15 tuning cases
python -m evals.run --final                 10 cases kept aside
python -m evals.run --stress --guards off   5 forced failures
python -m evals.run --show <batch>          print a saved round
python -m evals.run --suggest <batch>       make suggestions for a round
python -m evals.run --page <batch>          make a page for scoring it by hand
python -m evals.run --judge <batch>         let a second AI score it
python -m evals.run --resume <batch>        go on with a round that stopped
python -m evals.run --single issue          one AI call per case instead of the agent
python -m evals.run --budget                free Gemini calls left today
python -m evals.search <pairs file>         show where duplicates are lost, without AI
```

Add `--second` to the first two to run them on the second model. That and `--judge` need `GROQ_API_KEY` in `.env`.

`--single issue` gives the AI only the issue. `--single fixed` also gives it one title search and the issues found. Compare them with a normal round to see what the agent adds. Both work with `--final` too.

`--budget` counts the calls made from this PC since midnight in California, when Google resets the free limit. It cannot see calls made by the website. A round on Gemini does not start a run that may not fit, and keeps 25 calls for the website.

`--page` makes a page that saves `scores.json`. Put it in `evals`, and `--show` includes the scores. It holds one round: to score a second one, add its entries to the same file.

To compare two versions of the suggestion prompt without knowing which is which:

```
python -m evals.compare make <batch>                         run once with each version of the code
python -m evals.compare page <batch> suggest_v1 suggest_v2   make evals/compare.html
python -m evals.compare result                               after scoring: which one was better
```

`make` uses the prompt in the code you have checked out, and works in a copy of the local database. Each prompt gets one try per explanation. The page mixes the two sides and saves `compare_scores.json`. Put it in `evals` before you run `result`.

The cases are not in this repo. `evals/run.py` reads them from `evals/cases.json` and `evals/stress.json`, and 4 invented issues from `evals/demo_issues.json`. One case of each:

```json
[{"id": "a-1", "set": "tuning", "link": "https://github.com/owner/repo/issues/1",
  "created": "2024-01-31", "type": ["bug"], "duplicate_of": null, "missing_info": false,
  "should_answer": true, "key_facts": ["The app closes when saving"]}]
```

```json
[{"id": "s-1", "title": "App freezes", "body": "It freezes on save.", "break": ["search_down"]}]
```

`set` is `tuning` or `final`. `break` can hold `search_down` and `issue_down`.

`evals.search` saves GitHub's answers and uses them again. Add `--fresh` to ask GitHub again. Its pairs file lies in `evals` too:

```json
[{"repo": "owner/repo", "issue": 20, "original": 12, "date": "2024-01-31", "title": "App freezes on save"}]
```

## Deploy to Vercel

1. Import the repo in Vercel. It finds `app/main.py` by itself.
2. Add a Neon Postgres database from Vercel's storage page. It sets `DATABASE_URL`. Choose the same region as the functions (Washington, D.C. unless you change it), because one run makes many small database requests.
3. Add a Turnstile widget in Cloudflare. Its hostname must be the exact address Vercel gives the site, which may not be the project's name.
4. Set `GEMINI_API_KEY`, `GITHUB_TOKEN`, `TURNSTILE_SITE_KEY` and `TURNSTILE_SECRET_KEY` in Vercel, then deploy again.
5. Open the site once yourself. The first visit creates the tables.
6. To hold a release until the tests pass, open Settings > Build and Deployment > Deployment Checks and add the GitHub check `test`.

## Licence

[MIT](LICENSE). The font and the shapes of the page have their own licences, in `web/LICENSES.txt`.
