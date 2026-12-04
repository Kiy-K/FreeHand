# The minimal-harness pilot

One question: does a one-line capability hint help a frontier model find the web search and the task list that
Freehand already makes reachable, without making ordinary repository work more expensive?

It exists because the evidence is mixed. Freehand scores higher than a conventional harness at lower cost, but in
most of the settings measured the difference was not individually significant, and a harness that fits one model
does not fit the next. The hint this pilot tests is the smallest change that could move a model toward a capability
it already has.

## The two variants

- A, stock: an ordinary Freehand home, `pilot/homes/A/config.json`. Nothing else.
- B, hint: the same home plus one skill file, `pilot/homes/B/skills/capabilities/SKILL.md`, whose description
  names web search over the MCP server `context` and `TODO.md` at the repository root.

That file is the only difference in a pair. The system prompt, the tool set (bash is the whole toolset), the context
block, the model and every other setting are identical, and `tests/test_pilot.py` checks the two homes differ by
that one file and nothing else. Shipping behaviour is untouched: a user who does not put that skill in their home
sees no change at all.

## Pinned settings

In `pilot/cases.json` under `settings`: model `gpt-6.2-sol`, reasoning effort `high`, a cap of
2 dollars per run and 50 dollars for the whole pilot, base revision `cf09267`. The runner injects them as
session overrides, because `max_cost_usd` is not one of the keys a home config may set. Change them in one place.
That total is counted over the runs of one run root, so a rerun into a new stamp starts the count again.

## Running it

```bash
# Build every fixture, home and baseline, then stop before any model call.
uv run python pilot/run.py --cases 01 05 09 --variants A B --dry

# All 24 runs into pilot/runs/<stamp>/. Needs a credential: uv run freehand login first.
uv run python pilot/run.py

# Score them: the table, the decision and a row per case for the Notion database.
uv run python pilot/score.py pilot/runs/<stamp>

# Take the fixture worktrees back out of git's list.
uv run python pilot/run.py --clean all
```

The runner refuses to start without a credential, stops the pilot when the total cap is reached, alternates which
variant goes first so a pair does not always meet a warm machine, and resumes a stamp it was interrupted in.
A fixture and a home live outside the repository (under `PILOT_WORK`, default `/tmp/freehand-pilot`), so no
credential can be committed and no run directory can be mistaken for source. A fixture is one revision unpacked out
of this repository, not a branch: `git log` in it shows a single commit, so neither the fix nor this file's own
rubric is reachable from inside it.

## What a case is graded on

Each case in `pilot/cases.json` carries its own checks, and `score.py` implements exactly these kinds:

| kind | means |
| --- | --- |
| `pytest` | the case's grader test, run in the fixture, must pass, and at least one test must pass |
| `unchanged` / `changed` | those files must have survived, or moved away from the recorded baseline |
| `file_contains` / `file_matches` | the written answer must carry these phrases, or patterns |
| `url_hosts` | at least N URLs from the allowed official hosts |
| `lines` | the added and removed lines of `TODO.md` must match exactly |

A run is invalid when the session errored, was interrupted, hit the usage limit, or never reached the capability
because the server or the network failed; the pair is rerun. It fails when it hit the per-run cap, when a check did
not pass, and when a case that needs a capability finished without ever using it. The metric that matters is the
first relevant call: the first command that reaches the capability the case needs. Each web case carries the answer
it is judged against (`rubric` in `cases.json`), because a wrong but well-formed answer needs a human to see it.

`score.py` also reports cost per successful task (total cost of valid runs over the number that passed) and
writes `results.json`, `notion.json` (one row per case for the database) and `decision.json`.

## The decision table

- B repeatedly recovers cases A misses, at no more than 1.5x the cost per successful task: keep the hint.
- Both variants in the same range: keep stock.
- The model reaches the capability but still fails: test one direct tool in a new paired comparison.
- Cost is dominated by large outputs: test the existing output cap separately.
- If the hint ever becomes a default, repeat the pilot on a second frontier model family.

## The micro-VM runbook

`pilot/vm/bootstrap.sh` prepares a throwaway machine (a Maritime.sh ephemeral micro-VM, or any container) and
prints the commands to run. It is a runbook and nothing more: this repository talks to no sandbox provider and reads
no sandbox API key. The ephemeral machine ends with its disk, so copy `pilot/runs/<stamp>` out before it does.

## Layout

```
pilot/cases.json         the 12 cases, their prompts, checks and the pinned settings
pilot/homes/{A,B}/       the two homes; B adds skills/capabilities/SKILL.md
pilot/fixtures/todo/     the four task-list seeds
pilot/run.py             the A/B runner
pilot/score.py           the scorer and the decision
pilot/vm/bootstrap.sh    the micro-VM runbook
pilot/runs/              artifacts (events, meta, baselines, transcripts); not tracked
tests/test_pilot.py      offline tests for the runner and the scorer
```

## Not verified

The model slug and the cost estimate were not checked against the provider, and the four repository cases are the
closest real fixes to the case names rather than exact matches. Their parents were verified to fail the grader and
their fixes to pass it (recorded under `graders_verified` in `pilot/cases.json`)
The runner copies the real credential into the work home so the model can act, and the model can also
read the real `~/.freehand/auth.json`; only the micro-VM runbook isolates it.
