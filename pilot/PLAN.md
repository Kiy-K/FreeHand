# Freehand Minimal Harness Pilot — implementation plan

## Context

The Notion page [Freehand Minimal Harness Pilot](https://app.notion.com/p/42ce948ceeb1812cbfb9ca6e299381a7)
(plus its *Experiment protocol*, *Research evidence* and *Pilot cases and results* children) asks one question:

> Does a one-line description of the available capabilities help a frontier model *find* web search and Todo,
> while Freehand keeps its single bash tool?

- **A · Stock Freehand** — bash and the usual MCP server names.
- **B · Stock + hint** — the same setup plus one short skill description of when web search and Todo are useful.

It proposes 12 cases (4 repo, 4 web research, 4 Todo), graded pass/fail/invalid, run headless with
`freehand -p … --json`, measuring first relevant call, cost, elapsed time and tool calls, then a decision table.

**Intended outcome:** a reproducible A/B pilot in this repo plus a results file that applies the page's decision
table, and the results written back to the "Pilot cases and results" database.

### What the repo gives us (verified)

- **Skills** are listed to the model in the first message by `session.context_block`
  (`src/freehand/session.py:898`) from `session.skills` / `session.skill_dirs` (`src/freehand/session.py:872`).
  `skill_dirs` starts with `auth.home()/"skills"`, so a hint skill is one extra
  `<FREEHAND_HOME>/skills/<name>/SKILL.md`; `tests/test_setup.py:153` already relies on this. A skill is a
  directory with a `SKILL.md` (name + description front matter).
- **MCP servers** live under `mcp_servers` in `<FREEHAND_HOME>/config.json`; the model is told only their names
  and the `tools`/`call` commands (`mcp.note`, `src/freehand/mcp.py`). `Http` in `src/freehand/mcp.py` posts with
  no auth header when none is set, so a keyless remote server needs only `{"url": "…"}`.
- **Headless `--json`** emits one object per line: `tool_start` {name, args}, `tool_end`, and a final `result`
  whose `usage` carries `model_calls, tool_calls, input_tokens, cached_tokens, cache_write_tokens, output_tokens,
  cost_usd` (`src/freehand/ui.py`, `cli.py::run_print`). Every model tool is `bash`, so "first relevant call" is
  scored from the `args.command` string.
- **Flags** — `-p TASK`, `--json`, `--model`, `--effort` (low/medium/high/xhigh/max), `--resume` (`cli.py:1081`).
  `max_cost_usd` in config.json stops a run (`agent.py`); under a ChatGPT sign-in `cost_usd` is approximate.
- **Isolation** — `FREEHAND_HOME` redirects auth/sessions/config/skills (`auth.home()`); `tests/conftest.py`
  `isolated_home` is the precedent.
- The repo tracks **no `.agents/skills`** (only `AGENTS.md`), so project skills do not confound A and B.

**Constraints (AGENTS.md):** what the model sees (`prompt.md`, tool descriptions, status line, harness notes, the
context block) is not changed as a side effect of this task; the runtime stays stdlib + Python 3.9; tests never
call a real model API. This pilot changes no shipping prompt or context code.

### Decisions taken with the user

1. **Deliverable** — the in-repo pilot harness, run, then results written back to the Notion database.
2. **Capabilities** — *web search* is the real **Context.dev** MCP server (`https://mcp.context.dev/mcp`, keyless
   `web-search`/`web-scrape`); *Todo* is a plain **`TODO.md`** in the case fixture, edited with bash — no MCP server.
3. **Runner home** — an isolated **git worktree**; code executes in **Maritime.sh micro-VMs** for repro, wired as a
   runbook (**runbook-only, VM-agnostic runner**), not through the Maritime API.
4. **Hint text (variant B only)** — an extra `SKILL.md`:
   `name: capabilities`, description "Web search retrieves public sources over the MCP server `context`, and the
   task list lives in TODO.md at the repository root, read and updated with bash."
5. **Pinned run settings** — model **gpt-6.2-sol**, effort **high**, `max_cost_usd` **2.00** per run, total pilot
   cap **$50**.

## Approach

- **The hint is opt-in and outside shipping code.** Variant B = variant A plus one extra `SKILL.md` in its fixture
  `FREEHAND_HOME`. `prompt.md` and `context_block` are untouched, so nothing stock Freehand shows the model changes.
  Both variants get the identical `config.json` (the `context` server, the cost cap).
- **Repo fixtures are pinned commits of this repo.** Each repo case checks out the **parent of a real fix commit**
  in a git worktree; the model sees the real AGENTS.md, tests and MCP names. The grader copies in only the
  fixed behaviour's **test file from the fix commit** and runs it, so the task is reproducible and does not leak
  the fix. Chosen pairs (closest real fixes; swappable):

  - 01 Repair a failing regression test — `bbf24cc` (malformed Chat Completions image recovery); fixture `bbf24cc^`;
    grader `tests/test_chat_images.py`.
  - 02 Fix a CLI option default — `a47ab5b` (safe model-discovery errors and CLI timeouts); fixture `a47ab5b^`;
    grader `tests/test_model_discovery.py`.
  - 03 Handle an empty config input — `5b5c279` (background connection checks after saving, `connections.py`);
    fixture `5b5c279^`; grader `tests/test_connection_checks.py`.
  - 04 Update docs to match the CLI — `92e329c` (`max_turns` budget + `docs/config.md`); fixture `92e329c^`;
    grader the `test_setup.py` additions plus a check that the documented example matches the CLI.

- **Web and Todo fixtures are synthetic and resettable.** A web case is a fresh worktree plus the prompt; a Todo
  case is a seeded `TODO.md` the runner restores before every run.
- **Runner is a script, not a pytest** — it makes real model calls, which tests must never do. It runs
  `freehand -p "<prompt>" --json --model gpt-6.2-sol --effort high` with a case `FREEHAND_HOME`, alternates which
  variant goes first, and stores the raw JSON, the prompt, provider/model/effort, elapsed time and a trace path.
- **Scoring comes from the JSON events.** Repo cases: run the grader tests. Todo cases: diff the resulting
  `TODO.md`. Web cases: check the transcript cites an official source (URL/version string) plus a short rubric
  for a human or model to fill. All cases also record outcome, first relevant call and cost.
- **Maritime is a runbook.** `pilot/vm/bootstrap.sh` provisions a micro-VM (uv + Freehand + seeded home) and
  `pilot/README.md` gives the `maritime sandboxes create` → push worktree → run → fetch commands. No Maritime API
  code and no `MARITIME_API_KEY` in the repo.

## Files to add

- `PLAN.md` — this plan.
- `pilot/homes/A/config.json` — `mcp_servers.context = {"url": "https://mcp.context.dev/mcp"}`, `max_cost_usd`.
- `pilot/homes/B/config.json` — identical to A.
- `pilot/homes/B/skills/capabilities/SKILL.md` — the one hint that distinguishes B.
- `pilot/cases.json` — the 12 cases: id, workflow, prompt, fixture (pinned SHA or `TODO.md` seed), pass criteria,
  scoring rule.
- `pilot/fixtures/todo/` — the four `TODO.md` seeds.
- `pilot/run.py` — A/B runner (fresh `FREEHAND_HOME`, reset fixture, alternating order, capture JSON + trace).
- `pilot/score.py` — outcomes, first relevant call, cost per successful task, per-workflow table, decision table.
- `pilot/vm/bootstrap.sh` — provision a Maritime micro-VM for a run.
- `pilot/README.md` — runbook (local worktree and Maritime VM).
- `tests/test_pilot.py` — offline tests of the runner's event parsing and the scorer, using `tests/fakes.py`.
- `CHANGELOG.md` — only if a user-visible change ships (expected: none; the harness is not product behaviour).

## Reuse

- `session.skills` / `session.skill_dirs` / `session.context_block` — `src/freehand/session.py`.
- `mcp.servers` / `mcp.note` — `src/freehand/mcp.py`.
- Headless JSON events — `src/freehand/ui.py`, `run_print` in `src/freehand/cli.py`, `docs/usage.md` "Headless runs".
- `FREEHAND_HOME` isolation — `tests/conftest.py::isolated_home`, `auth.home()` in `src/freehand/runtime/auth.py`.
- Deterministic model fakes for the runner's unit tests — `tests/fakes.py`, `tests/fake_providers.py`.
- Comparable cost accounting — `docs/benchmarks.md`, `src/freehand/integrations/harbor.py`.

## Steps

- [x] Write the variant-B hint `SKILL.md` and both fixture `config.json` files; confirm
      `FREEHAND_HOME=pilot/homes/A freehand skills` omits the hint and `…/B` shows it.
- [x] Seed the `context` server and confirm `freehand mcp tools context` lists `web-search` keyless.
- [x] Turn the 12 Notion rows into `pilot/cases.json` with prompt, fixture and pass criteria.
- [x] Record the four pinned parent SHAs and the grader test paths; verify each parent fails its grader test.
- [x] Build the four `TODO.md` seeds.
- [x] Write `run.py`: per case, fresh home, reset fixture, run A then B (alternating), capture JSON + trace.
- [x] Write `score.py`: pass/fail/invalid, first relevant call, cost per successful task, decision table.
- [x] Write `tests/test_pilot.py` against the fakes; keep `pyflakes` and `pytest` green.
- [x] Dry-run one case per workflow A/B and confirm the JSON carries what the protocol needs.
- [ ] Run all 24 runs, write results to the Notion database, apply the decision table.

## Verification

- `uv run pyflakes src tests` and `uv run pytest -q` stay green (the pilot must not touch shipping behaviour).
- `FREEHAND_HOME=pilot/homes/A freehand skills` omits the hint; `…/B` shows it — the only A/B difference.
- `FREEHAND_HOME=pilot/homes/B freehand mcp tools context` lists `web-search`.
- A dry run of one repo, one web and one Todo case for A and B yields a `result` line and the expected
  `tool_start`/`tool_end` events, with B alone carrying the extra skill in its first message.

## Risks and confounds

- **Live network.** The web cases need Context.dev reachable; keyless calls are rate limited, so runs are paced and
  an outage is graded *Invalid* (per the protocol) rather than *Fail*.
- **Approximate cost.** Under a ChatGPT sign-in, `cost_usd` is an estimate and may be unknown for an unrecognised
  model id, so the cost-per-success comparison is directional and the token counts are recorded alongside.
- **Both variants see the same project context** (the pinned repo's AGENTS.md and tests); that is intended and
  equal for A and B, but it means the repo cases are not a clean room.
- **Grader tests come from the fix commit.** Copying only the test file is what makes a pinned parent gradeable;
  if a fix's tests depend on internals the fix added, that case is swapped for another fix commit.
