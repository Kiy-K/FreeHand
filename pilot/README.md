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
block apart from the hint, the model and every other setting are identical. The pilot tests check that the two
homes differ by one file and nothing else. Shipping behaviour is untouched.

## Pinned settings

In `pilot/cases.json` under `settings`: model `gpt-6.2-sol`, reasoning effort `high`, a $2 per-run budget and
a $50 pilot budget, base revision `cf09267`. The runner applies the model, effort, and per-run budget as
session overrides. Freehand's estimated costs are not a billing limit.

## Offline preflight

```bash
uv sync --extra dev
uv run pytest -q tests/test_pilot.py tests/test_pilot_runner.py tests/test_pilot_bootstrap.py
uv run python pilot/run.py --dry
```

`--dry` prepares all 24 fixtures, homes, and baselines without copying a credential or calling a model.
It does not produce model events. Use a separate output directory for paid trials.

## Live-run gate

Run against a paid API only with isolated Bash execution, dedicated credentials, and a verified, enforced provider
limit of no more than $50 for the entire pilot, including smoke trials, retries, and any restart on another machine. A usage
alert or invoice estimate is not a hard limit. Confirm the configured model and pricing before you start. If the
provider cannot enforce the limit, do not run the paid pilot.

Start with one A/B pair per workflow (cases `01`, `05`, `09`). Check that actual events, costs, and scoring evidence
are present, and that only B receives the capability hint. Run the full matrix only after that review.
Keep the same `PILOT_WORK` for every paid invocation in the pilot. Artifacts are stored separately from fixture
repositories and homes, which are under `PILOT_WORK` (default `/tmp/freehand-pilot`).

```bash
uv run freehand login openai
uv run python pilot/run.py --provider-limit-confirmed --cases 01 05 09 --out pilot/runs/smoke
# Only after reviewing the smoke run:
RUN=pilot/runs/full
uv run python pilot/run.py --provider-limit-confirmed --out "$RUN"
```

`--provider-limit-confirmed` is your acknowledgment; it does not check the provider. The runner shares a local
ledger across output roots in `PILOT_WORK`. It reserves the per-run allowance before each call, spaces web-case
starts by at least ten seconds, and stops if cost accounting is missing or unresolved. Do not delete or switch
the ledger to continue. There are no automatic paid retries. Use a new output root for a fresh attempt if the
previous one did not finish, and check the provider's usage if a reservation remains unresolved.

## Local microVM: host model, guest Bash

Use `--sandbox NAME` with an already booted, dedicated local `microsandbox` VM with no host mounts. The host keeps
the model session, credentials, and transcript. The runner copies a history-free fixture and an A or B home
template into the VM. A different unprivileged guest account owns each fixture. Bash and repository grader tests
run as that account. The host scoring process compares bounded reads of declared guest files against the baseline;
it never executes code from the guest fixture. The two modes must not be mixed within one comparison.

Use the same pinned checkout to bootstrap the guest as for the host. After the guest has a checkout at
`/root/FreeHand` and `uv` on its path, install the pinned Freehand tools where the guest accounts can reach them:

```bash
microsandbox exec --local NAME -- env UV_PROJECT_ENVIRONMENT=/opt/freehand-pilot \
  uv sync --locked --no-editable --no-dev --project /root/FreeHand
```

Keep `/root` private in the VM. Do not mount the desktop home, forward a model credential, or sign in inside this
VM. Use a private host Freehand home with the dedicated credential. The split mode does not expose the live
transcript for editing from guest Bash; this applies equally to both variants.

```bash
# From the host checkout, validate fixture transfer without any model calls.
uv run python pilot/run.py --sandbox NAME --stock-first --dry --cases 01 05 09

# From the host, only after the live-run gate is satisfied.
uv run python pilot/run.py --sandbox NAME --stock-first --provider-limit-confirmed \
  --cases 01 05 09 --out pilot/runs/local-smoke
uv run python pilot/score.py pilot/runs/local-smoke
```

`--stock-first` runs A then B per smoke case. Omit it for the full pilot's alternating order. Keep the same guest
running until scoring is complete. The usual `--clean` affects host work directories only; dispose of the dedicated
VM separately when its artifacts are no longer needed.

### ChatGPT-plan benchmarks

Sign in to ChatGPT on the host. Both modes use that sign-in without copying it to fixture homes or the VM,
and neither falls back to an API key. `--chatgpt-smoke` selects cases `01`, `05`, and `09` in A-then-B order.
`--chatgpt-full` runs all 24 trials, alternating which variant goes first. The ledger limits each mode to its
own trial count across output roots. Keep `PILOT_WORK` on private, persistent storage if the run must survive a
reboot. A plan limit or unknown accounting stops the run; no failed trial is rerun automatically.

```bash
uv run python pilot/run.py --sandbox NAME --chatgpt-smoke --out pilot/runs/plan-smoke
uv run python pilot/run.py --sandbox NAME --chatgpt-full --out pilot/runs/plan-full
uv run python pilot/score.py pilot/runs/plan-full
```

The $2 per-run threshold uses list prices and can be crossed by a single response before it stops the run.
Neither that threshold nor the $50 ledger ceiling limits plan allowance. Check
[ChatGPT usage](https://chatgpt.com/settings/usage) for plan allowance. Report dollar figures as API-equivalent
estimates, not charges, and keep subscription results separate from paid-API pilot results.

## Scoring and Notion handoff

For an all-in-VM run, score there. For a split run, score on the host while the guest is still running. In both
modes, finish scoring before cleaning the fixtures or shutting down their VM:

```bash
uv run python pilot/score.py "$RUN"
uv run python pilot/score.py "$RUN" --adjudications "$VERDICTS"
```

Set `RUN` to the run output directory and `VERDICTS` to a local JSON file. After the first scoring pass, review the
web answers against their rubric and record a `pass` or `fail` and a brief evidence note for each variant:

```json
{"05": {"A": {"verdict": "pass", "note": "The cited official source supports the answer."}}}
```

Unadjudicated web answers remain pending. A human pass cannot override failed automated checks. The decision
requires all intended pairs and comparable, known costs. Review `notion.json` and transfer the final rows to Notion
manually; the scorer never writes to Notion.

A fixture is one revision unpacked out of this repository, not a branch: `git log` in it shows a single commit,
so the fix and this file's rubric are not in its history. The runner alternates which variant goes first.

## What a case is graded on

Each case in `pilot/cases.json` carries its own checks, and `score.py` implements exactly these kinds:

| kind | means |
| --- | --- |
| `pytest` | the case's grader test, run in the fixture, must pass, and at least one test must pass |
| `unchanged` / `changed` | those files must have survived, or moved away from the recorded baseline |
| `file_contains` / `file_matches` | the written answer must carry these phrases, or patterns |
| `url_hosts` | at least N URLs from the allowed official hosts |
| `lines` | the added and removed lines of `TODO.md` must match exactly |

A run is invalid when the session errored, was interrupted, hit the usage limit, or failed on the capability
without a later successful call. Repeat that pair only after investigating. A run fails when it hits the per-run
budget, fails a check, or finishes without using a required capability. The first relevant call measures when a
recognizable command attempted to use the needed capability, including in simple command lists and pipelines.
Listing `TODO.md` or mentioning it in a pattern, comment, or here-document is not evidence of reading it.

`score.py` also reports cost per successful task (total cost of valid runs over the number that passed) and
writes `results.json`, `notion.json` (one row per case for the database) and `decision.json`.

## The decision table

- B repeatedly recovers cases A misses, at no more than 1.5x the cost per successful task: keep the hint.
- Both variants in the same range: keep stock.
- The model reaches the capability but still fails: test one direct tool in a new paired comparison.
- Cost is dominated by large outputs: test the existing output cap separately.
- If the hint ever becomes a default, repeat the pilot on a second frontier model family.

## The micro-VM runbook

`pilot/vm/bootstrap.sh` prepares a throwaway Linux machine without calling a sandbox API. It requires a full
commit SHA for the harness. If that commit is on an accessible remote, the VM can clone it directly; otherwise
transfer a Git bundle from the checkout. Transfer only committed history you are authorized to share.

For [Maritime virtual machines](https://maritime.sh/docs/ephemeral-sandboxes), run these commands from the
checkout of the exact harness commit:

```bash
revision=$(git rev-parse HEAD)
git bundle create /tmp/freehand-pilot.bundle HEAD
maritime sandboxes create --name freehand-pilot --idle 30m --time-limit 4h
# Set SBX to the sbx-... ID printed by the create command.
maritime sandbox cp /tmp/freehand-pilot.bundle "$SBX:/tmp/freehand-pilot.bundle"
maritime sandbox cp pilot/vm/bootstrap.sh "$SBX:/tmp/freehand-pilot-bootstrap.sh"
maritime sandbox exec "$SBX" -- env REVISION="$revision" REPO_URL=/tmp/freehand-pilot.bundle \
  bash /tmp/freehand-pilot-bootstrap.sh
maritime sandbox shell "$SBX"
```

In the VM, `cd ~/FreeHand` and follow the offline and live-run gates above. Sign in only inside the disposable VM
using its dedicated, capped provider credential. Keep the VM open until grading and adjudication are done.

Copy the reports out before the VM expires. Set `RUN_REL` on your local machine to the run directory relative to
the clone (for example, `pilot/runs/<stamp>`), and use the clone's absolute path in the VM if it isn't
`/root/FreeHand`:

```bash
for report in results.json notion.json decision.json; do
  maritime sandbox cp "$SBX:/root/FreeHand/$RUN_REL/$report" "./$report"
done
```

Review other artifacts for secrets before transferring them. Never export model homes or credential files. The
three reports are enough to inspect the decision; regrading also needs the final fixture files on the VM.
After scoring, `uv run python pilot/run.py --clean all` removes marked fixture and home directories, not the
ledger or the run outputs.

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

The ChatGPT-plan smoke and full matrix ran on `gpt-6.2-sol`; the paid API route and genuine provider billing were
not tested. The repository cases use the closest real fixes rather than exact matches; `graders_verified` records
that their parents failed the grader and the fixes passed. In all-in-VM mode, a fixture's shell can read files
accessible to the VM user, including credentials. In split mode, the agent and its credential stay on the host.
