#!/usr/bin/env python3
"""The pilot runner: one session per case and variant, a fresh FREEHAND_HOME and a fresh fixture each time.

It calls the real model, so it is not a test: `--dry` prepares every fixture, home and baseline and stops before
the model. Events, meta, the baseline and the transcript land in pilot/runs/<stamp>/<case><variant>/; the worktree
and the home live outside the repository, under the PILOT_WORK directory (default /tmp/freehand-pilot), so that no
credential can be committed and no run directory can be mistaken for source.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PILOT = ROOT / "pilot"
CASES = PILOT / "cases.json"
HOMES = PILOT / "homes"
FIXTURES = PILOT / "fixtures"
RUNS = PILOT / "runs"
WORK = Path(os.environ.get("PILOT_WORK") or "/tmp/freehand-pilot")


def read_json(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def git(*args: str) -> str:
    p = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)
    if p.returncode:
        raise SystemExit(f"git {' '.join(args)} failed:\n{p.stderr.strip()}")
    return p.stdout


def plan_runs(cases: list[dict], variants: list[str]) -> list[tuple[dict, str]]:
    """Every case in both variants, the variant that goes first alternating per case: the second variant then meets
    a machine and a provider that have just done the same work."""
    plan = []
    for i, case in enumerate(cases):
        for variant in (variants if i % 2 == 0 else list(reversed(variants))):
            plan.append((case, variant))
    return plan


def tracked_files(case: dict) -> list[str]:
    """Every file this case's checks read, the seeded task list among them."""
    names = {"TODO.md", "ANSWER.md"}
    for check in case["checks"]:
        if "file" in check:
            names.add(check["file"])
        names.update(check.get("files") or ())
    return sorted(names)


def record_baseline(case: dict, repo: Path, rundir: Path) -> None:
    """What each tracked file held before the model touched it: a copy, and whether it existed at all."""
    out = rundir / "baseline"
    out.mkdir(parents=True, exist_ok=True)
    seen = {}
    for name in tracked_files(case):
        src = repo / name
        seen[name] = {"exists": src.is_file(), "bytes": src.stat().st_size if src.is_file() else 0}
        if src.is_file():
            (out / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, out / name)
    write_json(rundir / "baseline.json", seen)


def unpack(where: Path, revision: str) -> None:
    """Copy one revision of this repository into where. A copy, not a branch, so no history comes with it."""
    tar = subprocess.run(["git", "archive", revision], cwd=ROOT, capture_output=True, check=True)
    subprocess.run(["tar", "-x", "-C", str(where)], input=tar.stdout, check=True)


def prepare(case: dict, variant: str, slot: Path, rundir: Path) -> dict:
    """A copy of the case's revision with its grader test in place, the seeded task list, and a fresh home.

    The fixture is unpacked out of this repository rather than checked out of it: a worktree would carry every ref
    of the clone, and git log in it would hand the model the fix commit and this pilot's own rubric.
    """
    fix = case["fixture"]
    repo, home = slot / "repo", slot / "home"
    slot.mkdir(parents=True, exist_ok=True)
    rundir.mkdir(parents=True, exist_ok=True)
    revision = fix.get("parent") or fix["revision"]
    repo.mkdir(parents=True, exist_ok=True)
    unpack(repo, revision)
    git("-C", str(repo), "init", "-q")
    for grader in sorted({g.split("::")[0] for g in fix.get("graders") or []}):
        blob = subprocess.run(["git", "show", fix["fix"] + ":" + grader], cwd=ROOT,
                              capture_output=True, text=True, check=True).stdout
        (repo / grader).parent.mkdir(parents=True, exist_ok=True)
        (repo / grader).write_text(blob, encoding="utf-8")
    if fix.get("seed"):
        shutil.copy2(FIXTURES / "todo" / (fix["seed"] + ".md"), repo / "TODO.md")
    who = ["-c", "user.name=pilot", "-c", "user.email=pilot@example.invalid", "-c", "commit.gpgsign=false"]
    git("-C", str(repo), *who, "add", "-A")
    git("-C", str(repo), *who, "commit", "-q", "-m", "pilot fixture")
    shutil.copytree(HOMES / variant, home)
    real_home = Path(os.environ.get("FREEHAND_HOME") or Path.home() / ".freehand")
    signed_in = (real_home / "auth.json").is_file()
    if signed_in:
        shutil.copy2(real_home / "auth.json", home / "auth.json")
    run = {"case": case["id"], "variant": variant, "repo": str(repo), "home": str(home),
           "revision": revision, "graders": fix.get("graders") or [], "signed_in": signed_in}
    write_json(rundir / "run.json", run)
    record_baseline(case, repo, rundir)
    return run


def spawn(case: dict, run: dict, rundir: Path) -> int:
    """One session in its own process, so that nothing of the last run survives into it."""
    env = dict(os.environ, FREEHAND_HOME=run["home"])
    cmd = [sys.executable, str(Path(__file__).resolve()), "--one", case["id"], run["variant"], str(rundir)]
    p = subprocess.run(cmd, cwd=run["repo"], env=env, capture_output=True, text=True)
    (rundir / "session.log").write_text((p.stdout or "") + (p.stderr or ""), encoding="utf-8")
    return p.returncode


def spent(root: Path) -> float:
    """What the runs in this root have cost so far, for the pilot's own spending cap."""
    total = 0.0
    for meta in root.glob("*/meta.json"):
        total += float(read_json(meta).get("cost_usd") or 0)
    return total


class Timed:
    """The JSON event sink, each line stamped with the seconds since the task was submitted."""

    def __init__(self, out, t0: float):
        self.out, self.t0, self.buf = out, t0, ""

    def write(self, text: str) -> int:
        self.buf += text
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            if line.strip():
                try:
                    event: dict = json.loads(line)
                except ValueError:
                    event = {"type": "raw", "text": line}
                event["t"] = round(time.time() - self.t0, 1)
                line = json.dumps(event, ensure_ascii=False)
            self.out.write(line + "\n")
        return len(text)

    def flush(self) -> None:
        self.out.flush()


def result_of(events: Path) -> dict:
    """The last result line of a run: its status and usage, or nothing when the run never got that far."""
    if not events.is_file():
        return {}
    for line in reversed(events.read_text(encoding="utf-8").splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "result":
            usage = event.get("usage") or {}
            return {"status": event.get("status"), "summary": event.get("summary"),
                    **{k: usage.get(k) for k in ("model_calls", "tool_calls", "input_tokens", "cached_tokens",
                                                 "cache_write_tokens", "output_tokens", "cost_usd")}}
    return {}


def one(case_id: str, variant: str, rundir: Path) -> int:
    """One session, in the worktree of the case: this is what --one runs in its own process."""
    rundir = rundir.resolve()                   # before the chdir below, or a relative path would point elsewhere
    data = read_json(CASES)
    case = next(c for c in data["cases"] if c["id"] == case_id)
    settings = data["settings"]
    run = read_json(rundir / "run.json")
    os.environ["FREEHAND_HOME"] = run["home"]
    repo = Path(run["repo"])
    os.chdir(repo)

    from rich.console import Console

    from freehand import session, ui

    session.set_trust(repo, True)
    overrides = {"model": settings["model"], "reasoning_effort": settings["reasoning_effort"],
                 "max_cost_usd": settings["max_cost_usd"]}
    d = session.create(repo, interactive=False, overrides=overrides)
    (d / "task.md").write_text(session.context_block(repo, project=True) + case["prompt"] + "\n", encoding="utf-8")
    t0 = time.time()
    with open(rundir / "events.jsonl", "w", encoding="utf-8") as f:
        rc, _ = ui.run_headless(d, console=Console(stderr=True, highlight=False), json_out=Timed(f, t0))
    shutil.copy2(d / "task.md", rundir / "task.md")     # what the model was shown, kept with the run
    cfg = read_json(d / "config.json") if (d / "config.json").is_file() else {}
    meta: dict = {"case": case_id, "variant": variant, "workflow": case["workflow"], "capability": case["capability"],
            "rc": rc, "elapsed_s": round(time.time() - t0, 1), "session": str(d), "repo": run["repo"],
            "revision": run["revision"], "model": cfg.get("model") or settings["model"],
            "effort": cfg.get("reasoning_effort") or settings["reasoning_effort"],
            "provider": cfg.get("provider") or "", "max_cost_usd": settings["max_cost_usd"]}
    meta.update(result_of(rundir / "events.jsonl"))
    try:
        (rundir / "transcript.md").write_text(session.export_markdown(d), encoding="utf-8")
    except Exception as exc:                 # a transcript is a nicety, never a reason to lose a run
        meta["transcript_error"] = f"{type(exc).__name__}: {exc}"
    write_json(rundir / "meta.json", meta)
    return rc


def run_all(args) -> int:
    if WORK.resolve().is_relative_to(ROOT.resolve()):
        print("PILOT_WORK must be outside the repository: the home under it holds a real credential")
        return 2
    data = read_json(CASES)
    settings = data["settings"]
    wanted = set(args.cases or ())
    cases = [c for c in data["cases"] if not wanted or c["id"] in wanted]
    variants = args.variants or ["A", "B"]
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    root = Path(args.out) if args.out else RUNS / stamp
    root = root.resolve()                       # the child process runs in the worktree, so it needs absolute paths
    root.mkdir(parents=True, exist_ok=True)
    plan = plan_runs(cases, variants)
    write_json(root / "plan.json", {"stamp": stamp, "settings": settings,
                                    "runs": [[case["id"], variant] for case, variant in plan]})
    print(f"{len(plan)} runs into {root}")
    for case, variant in plan:
        rundir, slot = root / f"{case['id']}-{variant}", WORK / stamp / f"{case['id']}-{variant}"
        if (rundir / "meta.json").is_file():
            print(f"{case['id']}-{variant}: already run, kept")
            continue
        if (rundir / "run.json").is_file() and (slot / "repo").is_dir():
            run = read_json(rundir / "run.json")
        else:
            try:
                run = prepare(case, variant, slot, rundir)
            except Exception as exc:            # a broken fixture is an invalid pair, not a failed case
                rundir.mkdir(parents=True, exist_ok=True)
                write_json(rundir / "run.json", {"case": case["id"], "variant": variant, "repo": "", "home": "",
                                                 "revision": "", "graders": [], "signed_in": False})
                write_json(rundir / "meta.json", {"case": case["id"], "variant": variant, "status": "error",
                                                  "summary": "the fixture could not be prepared: " + str(exc)})
                print("  fixture failed: " + str(exc))
                continue
        if args.dry:
            print(f"{case['id']}-{variant}: {case['workflow']} fixture ready at {run['repo']}")
            continue
        if not run["signed_in"]:
            print(f"{case['id']}-{variant}: no credential to run with: sign in first")
            return 2
        cap = float(settings["total_cap_usd"])
        if spent(root) >= cap:
            print(f"{case['id']}-{variant}: the pilot cap of {cap} dollars is reached, stopping")
            return 3
        print(f"{case['id']}-{variant}: {case['workflow']} ...", flush=True)
        rc = spawn(case, run, rundir)
        meta = read_json(rundir / "meta.json") if (rundir / "meta.json").is_file() else {}
        print(f"  rc={rc} status={meta.get('status')} cost={meta.get('cost_usd')} "
              f"tool_calls={meta.get('tool_calls')} elapsed={meta.get('elapsed_s')}s")
    return 0


def clean(stamp: str | None) -> int:
    """Drop the work directories. A fixture is a plain copy, so nothing has to come out of git's own list."""
    root = WORK / stamp if stamp else WORK
    shutil.rmtree(root, ignore_errors=True)
    git("worktree", "prune")
    print("removed " + str(root))
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    p.add_argument("--one", nargs=3, metavar=("CASE", "VARIANT", "RUNDIR"), help=argparse.SUPPRESS)
    p.add_argument("--cases", nargs="*", default=[], help="only these case ids, e.g. --cases 01 05 09")
    p.add_argument("--variants", nargs="*", default=[], help="only these variants, e.g. --variants A")
    p.add_argument("--out", help="run root (default pilot/runs/<UTC stamp>)")
    p.add_argument("--dry", action="store_true", help="build every fixture and home, then stop before the model")
    p.add_argument("--clean", nargs="?", const="all", help="remove the worktrees this runner made")
    args = p.parse_args(argv)
    if args.one:
        return one(args.one[0], args.one[1], Path(args.one[2]))
    if args.clean:
        return clean(None if args.clean == "all" else args.clean)
    return run_all(args)


if __name__ == "__main__":
    sys.exit(main())
