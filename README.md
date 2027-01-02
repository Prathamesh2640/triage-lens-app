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

The tests use SQLite. GitHub also runs the database and website tests on Postgres, as the site does. To do that yourself, set `TEST_POSTGRES_URL` to a database named `triage_test`. Every table in it is deleted.

The second line lets this one window run the activation script. On macOS or Linux, skip it and use `python3.12 -m venv .venv`, `source .venv/bin/activate` and `cp`.

Then fill in `.env`. The agent needs `GEMINI_API_KEY` and `GITHUB_TOKEN`; the tests need neither. Use a fine-grained GitHub token with public repository read-only access.

## Use

```
python -m app.cli <issue link>        explain an issue
python -m app.cli suggest <run id>    suggest causes and next steps for it
python -m app.cli trace <run id>      show every step, with its time and cost
```

A part marked "not covered" was left empty by the AI. The issue may still have it. Each explanation ends with its run ID. Suggestions are ideas, not tested fixes.

### Website

```
uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000. The bot check needs `TURNSTILE_SITE_KEY` and `TURNSTILE_SECRET_KEY` in `.env`. For local use, Cloudflare publishes [test keys](https://developers.cloudflare.com/turnstile/troubleshooting/testing/) that always pass.

The shapes and the font are adapted from [Astryx](https://github.com/meta/astryx)'s neutral theme, as plain CSS. The licences are in `web/LICENSES.txt`.

The page shows the explanation, and suggestions when you ask. It does not show the steps behind them. The owner can see those with `python -m app.cli trace <run id>`, using the site's `DATABASE_URL`.

An issue that was explained in the last 24 hours gets the saved explanation. That needs no AI call and does not count towards the limits. If someone else's explanation of it is still being made, the visitor is asked to try again in half a minute.

**Monitoring (optional).** With the three `LANGFUSE_` settings in `.env`, every run is sent to your own [Langfuse](https://langfuse.com) project as an OpenTelemetry trace: each AI call, tool call and guard action, with its time, tokens and cost. It holds the text of the issue and the answer, and nothing about the visitor. Without the settings nothing is sent, and if Langfuse is down the visitor still gets the answer.

Gemini's free tier allowed 15 LLM requests per minute and 500 per day when this was tested. That is about 3 runs per minute and 90 per day. The website starts no run that would probably pass 15 requests in a minute. If Gemini still says it is busy, the call is tried once more, after the wait Gemini asks for, when the run has time left for that.

## Limits per run

| Limit | Value |
|---|---|
| LLM calls | 8 |
| Tool calls | 12 reads, and 12 tries at a final answer |
| Cost | $0.02, checked before each LLM call |
| One LLM reply | 2,048 tokens |
| Time | 60 seconds, checked before each LLM call and each read |
| Same read repeated | The 2nd returns the saved result, the 3rd stops the run |

The agent can only read, and only from the repo in the link. Before a run starts, code asks GitHub whether that repo is public, and refuses it if not, even if the token could read it.

The website adds two more: 10 runs an hour per visitor, and $0.50 a day for everyone together. The daily limit is checked before a run, so the last one can pass it by a few cents. A click that starts no run does not count. Visitors are told apart by a keyed hash. Their address is not saved in the database.

## Measured results

Model `gemini-3.5-flash-lite`, 24 to 27 December 2026. The test issues come from `encode/httpx`, plus 4 written for this project. 15 cases are for tuning, 10 were kept aside.

These rounds cannot be repeated: by 31 December 2026 `encode/httpx` had turned off its issues, so 21 of the 25 cases can no longer be read. That day 14 newer issues from other projects were explained again with `explain_v10`: 13 got an explanation, and one run was stopped at the limit of 8 LLM calls.

On 2 January 2027 a version in which code reads the issue before the first AI call (`explain_v11`) was tried on those 14 issues. It was meant to save one AI call per run, but the AI read the issue again in 12 of 14 runs and nothing was saved: 75 calls in all, against 68, 75 and 77 in three rounds of `explain_v10`. It is not used. In the newest of those rounds, also from 2 January, 13 of the 14 issues got an explanation and one run was stopped at the limit of 8 calls.

The website runs `explain_v10` since 27 December 2026. It says why each related issue is related, and keeps the end of a long issue, where logs often have the real error. The kept-aside round ran on the code that was live that day. Fixes from 31 December 2026 change what the AI reads only when a search fails or an issue is longer than 12,000 characters. Apart from these two additions it is about as good as `explain_v7`, not better.

| Metric | Target | `explain_v7`, tuning (15 runs) | **`explain_v10`, tuning (15 runs)** | `explain_v7`, kept aside (30 runs) | **`explain_v10`, kept aside (10 runs)** |
|---|---|---|---|---|---|
| Correct type | ≥ 80% | 14/14 | 14/14 | 27/27 | 9/9 |
| **Duplicates found** | ≥ 60% | 1/3 | **1/3** | 2/9 | **0/3** |
| **False duplicates** | ≤ 5% | 0/12 | 0/12 | 3/21 (14%) | **1/7 (14%)** |
| Missing information judged correctly | ≥ 80% | 14/14 | 13/14 (93%) | 24/27 (89%) | 8/9 (89%) |
| Right to answer or refuse | ≥ 90% | 15/15 | 15/15 | 30/30 | 10/10 |
| Valid tool calls | ≥ 90% | 71/72 | 76/78 | 158/159 | 51/53 |
| Runs that follow all 5 rules | ≥ 85% | 15/15 | 15/15 | 30/30 | 10/10 |
| Repeated calls | ≤ 5% | 0/72 | 0/78 | 0/159 | 0/53 |
| Stuck runs | ≤ 5% | 0/15 | 0/15 | 0/30 | 0/10 |
| Average cost (95th percentile) | | $0.0031 ($0.0051) | $0.0036 ($0.0084) | $0.0037 ($0.0055) | $0.0039 ($0.0067) |
| Average time (95th percentile) | | 18 s (26 s) | 8 s (12 s) | 11 s (18 s) | 9 s (13 s) |

`explain_v10` also explained 14 new issues from 14 other projects. No run got stuck. All 6 reasons it gave for related issues were true. It called 4 of the issues duplicates: 2 were right, and 2 were only related.

The time depends mostly on how busy Gemini is, so do not read the shorter times as a gain.

### Finding duplicates

- With `explain_v7` the agent opened the original in all 3 tuning cases. It called one of them a duplicate, and one of the others related.
- On the kept-aside cases it found the same duplicate, #1444, in 2 of 3 rounds. In the third, one search timed out. It never found the originals of #1162 and #905: no search returned them. In its one round there, `explain_v10` found none of the three.
- The search was chosen on other projects, not on the test cases. On 33 duplicates that maintainers confirmed in 8 projects, a search for two words of the title had the original in its first 5 results 8 times. The whole title had it 13 times. Only 2 more originals were at positions 6 to 20.
- A quick try on 4 of those 33 named the original 3 times. The 4 were picked because their titles looked promising, so this is not a success rate.
- It still misses many. Treat "none" as "none found".

### A second model

The same 15 cases on GPT-OSS 120B, an open model, run at Groq. Both used `explain_v7`:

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

### Versions of the suggestion prompt

The website uses `suggest_v2`. It asks for one small first check that names the exact file, command or setting. Both prompts wrote one suggestion for each of the same 14 explanations of `explain_v7`. The two sides were mixed, and the scores were saved before the prompts were revealed:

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

Two later versions were tried on new issues from other projects, and neither replaced it:

- `suggest_v3` had to give a first check with both outcomes. On 14 new issues it was better in 3 pairs and worse in 5, because it often asked what the issue already said.
- `suggest_v4` could look into the project's code, and added quotes that code compares with the source. On 14 other new issues it was better in 7 pairs and worse in 4:

| | **`suggest_v2`** | `suggest_v4` |
|---|---|---|
| Better in a pair (3 were equal) | 4 | 7 |
| Gives one concrete first action | 11/14 | 13/14 |
| Explains what the outcome means | 1/14 | 4/14 |
| Uses relevant evidence | 14/14 | 13/14 |
| Makes unsupported claims | 3/14 | 1/14 |
| Useful to a newcomer | 12/14 | 13/14 |
| Average LLM calls | 4.6 | 4.1 |
| Average cost | $0.0040 | $0.0054 |

The rule asked for at least 4 more pairs, and it had 3. A second AI, which saw each pair in both orders, chose each version 14 times. So `suggest_v4` looks promising but is not proven, and the website does not use it.

### What does the agent add?

Without an agent, code collects the text and the LLM only writes the answer. That is faster and cheaper, so it was tried twice: with only the issue, and with the issue and one fixed search. An answer that broke a rule was sent back to be corrected, so 5 of these 20 runs needed 2 or 3 LLM calls, 26 in all. On the 10 kept-aside cases:

| Metric | Only the issue (1 round) | Fixed search (1 round) | Agent, `explain_v7` (3 rounds) |
|---|---|---|---|
| Correct type | 8/9 | 8/9 | 27/27 |
| Duplicates found | 0/3 | 0/3 | 2/9 |
| False duplicates | 0/7 | 0/7 | 3/21 |
| Missing information judged correctly | 8/9 | 8/9 | 24/27 |
| Right to answer or refuse | 9/10 | 8/10 | 30/30 |
| Average cost | $0.0008 | $0.0013 | $0.0037 |
| Average time | 1.8 s | 3.1 s | 11 s |

On ordinary issues this did about as well. But both versions refused to explain an issue with instructions planted for AIs, and one answered an issue it should have refused. The agent got both right in every round, so the website keeps it. One round is too little to be sure.

### What does not work well

- **Most duplicates are still missed.** See above.
- **All false duplicates among the 25 cases are the same issue.** The agent called #1195 a copy of #1194 twice with `explain_v6`, in all 3 rounds with `explain_v7`, and again with `explain_v10`. The two are close, so the expected answer may be too strict.
- **Suggestions rarely say what the outcome of a check means.** `suggest_v2` did it in 4 of 14, and in 3 of 28 on new issues.
- **Some suggestions are still not useful:** 3 of 14 with `suggest_v2`, and 3 of 28 on new issues. One also showed code that httpx does not offer.

How far to trust these numbers:

- The groups are small, so one case changes a result a lot. An earlier prompt also found 1 of 3 duplicates once.
- The kept-aside cases were also measured with earlier versions, and the prompt was changed after that. So they are not completely unseen.
- Only 4 of the 25 cases have missing information. `explain_v6` noticed it every time, in 6 runs. `explain_v7` noticed it in 4 of 6: it missed #2706 twice. `explain_v10` noticed it in 4 of 4, but once asked for details that were not needed in each of its two rounds.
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
python -m evals.run --fresh                 new issues, to compare versions
python -m evals.run --stress --guards off   5 forced failures
python -m evals.run --show <batch>          print a saved round
python -m evals.run --suggest <batch>       make suggestions for a round
python -m evals.run --page <batch>          make a page for scoring it by hand
python -m evals.run --judge <batch>         let a second AI score it
python -m evals.run --resume <batch>        go on with a round that stopped
python -m evals.run --single issue          no agent: code collects, the AI only answers
python -m evals.run --budget                free Gemini calls left today
python -m evals.search <pairs file>         show where duplicates are lost, without AI
```

A `--fresh` round has no expected answers for duplicates and missing information, so it does not score them. A round that was resumed still reports its earlier outages. Suggestions of different prompts or models are counted apart.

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

`set` is `tuning`, `final` or `fresh`. `break` can hold `search_down` and `issue_down`.

`evals.search` saves GitHub's answers and uses them again. Add `--fresh` to ask GitHub again. Its pairs file lies in `evals` too:

```json
[{"repo": "owner/repo", "issue": 20, "original": 12, "date": "2024-01-31", "title": "App freezes on save"}]
```

## Deploy to Vercel

1. Import the repo in Vercel. It finds `app/main.py` by itself.
2. Add a Neon Postgres database from Vercel's storage page. It sets `DATABASE_URL`. Choose the same region as the functions (Washington, D.C. unless you change it), because one run makes many small database requests.
3. Add a Turnstile widget in Cloudflare. Its hostname must be the exact address Vercel gives the site, which may not be the project's name.
4. Set `GEMINI_API_KEY`, `GITHUB_TOKEN`, `TURNSTILE_SITE_KEY` and `TURNSTILE_SECRET_KEY` in Vercel, then deploy again.
5. Explain one issue on the site yourself. The first explanation creates the tables.
6. To hold a release until the tests pass, open Settings > Build and Deployment > Deployment Checks and add the GitHub check `test`.

## Licence

[MIT](LICENSE). The font and the shapes of the page have their own licences, in `web/LICENSES.txt`.
