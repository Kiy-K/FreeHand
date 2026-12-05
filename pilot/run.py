#!/usr/bin/env python3
"""The pilot runner: one session per case and variant, a fresh FREEHAND_HOME and a fresh fixture each time.

It calls the real model, so it is not a test: `--dry` prepares every fixture, home and baseline and stops before
the model. Events, meta, the baseline and the transcript land in pilot/runs/<stamp>/<case><variant>/; the worktree
and the home live outside the repository, under the PILOT_WORK directory (default /tmp/freehand-pilot), so that no
credential can be committed and no run directory can be mistaken for source.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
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
STAMP = re.compile(r"[0-9]{8}-[0-9]{6}(?:-[0-9]{9})?")
CHATGPT_SMOKE_CASES = frozenset({"01", "05", "09"})
CHATGPT_SMOKE_TRIALS = 2 * len(CHATGPT_SMOKE_CASES)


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


def plan_runs(cases: list[dict], variants: list[str], *, stock_first: bool = False) -> list[tuple[dict, str]]:
    """Every case in both variants, the variant that goes first alternating per case: the second variant then meets
    a machine and a provider that have just done the same work."""
    plan = []
    for i, case in enumerate(cases):
        for variant in (variants if stock_first or i % 2 == 0 else list(reversed(variants))):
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


def prepare(case: dict, variant: str, slot: Path, rundir: Path, *, copy_auth: bool) -> dict:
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
    signed_in = copy_auth and (real_home / "auth.json").is_file()
    if signed_in:
        shutil.copy2(real_home / "auth.json", home / "auth.json")
        (home / "auth.json").chmod(0o600)
    run = {"case": case["id"], "variant": variant, "repo": str(repo), "home": str(home),
           "revision": revision, "graders": fix.get("graders") or [], "signed_in": signed_in}
    write_json(rundir / "run.json", run)
    record_baseline(case, repo, rundir)
    return run


def spawn(case: dict, run: dict, rundir: Path) -> int:
    """One session in its own process, so that nothing of the last run survives into it."""
    env = dict(os.environ, FREEHAND_HOME=run["home"])
    if run.get("chatgpt_plan"):
        from freehand.runtime.auth import home

        env["PILOT_CHATGPT_HOME"] = str(home().resolve())
    cmd = [sys.executable, str(Path(__file__).resolve()), "--one", case["id"], run["variant"], str(rundir)]
    p = subprocess.run(cmd, cwd=run["repo"], env=env, capture_output=True, text=True)
    (rundir / "session.log").write_text((p.stdout or "") + (p.stderr or ""), encoding="utf-8")
    return p.returncode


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


def trial_overrides(settings: dict, plan_usage: bool) -> dict:
    overrides = {"model": settings["model"], "reasoning_effort": settings["reasoning_effort"],
                 "max_cost_usd": settings["max_cost_usd"]}
    if plan_usage:
        from freehand.runtime import providers

        provider = providers.get(providers.RESPONSES)
        overrides.update(auth="chatgpt", provider=provider.name, api_base=provider.api_base, api_key_env=None)
    return overrides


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
    plan_usage = bool(run.get("chatgpt_plan"))
    options = {}
    if plan_usage:
        from freehand.runtime.auth import Store

        host_home = os.environ.get("PILOT_CHATGPT_HOME")
        if "guest" not in run or not host_home:
            raise SystemExit("ChatGPT benchmark requires host sign-in and Bash in a microsandbox")
        options["chatgpt_store"] = Store(Path(host_home))
    d = session.create(repo, interactive=False, overrides=trial_overrides(settings, plan_usage))
    context = session.context_block(repo, project=True)
    guest = None
    if "guest" in run:
        from vm_bridge import Guest

        guest = Guest(**run["guest"])
        context = context.replace(str(repo), guest.repo).replace(run["home"], guest.home)
        context = context.replace(session.own_command() + " mcp", "freehand mcp")
        options["bash_invocation"] = guest.bash_invocation
    (d / "task.md").write_text(context + case["prompt"] + "\n", encoding="utf-8")
    t0 = time.time()
    try:
        with open(rundir / "events.jsonl", "w", encoding="utf-8") as f:
            rc, _ = ui.run_headless(d, console=Console(stderr=True, highlight=False), json_out=Timed(f, t0), **options)
        elapsed = round(time.time() - t0, 1)
    finally:
        if guest:
            guest.stop_processes()
    shutil.copy2(d / "task.md", rundir / "task.md")     # what the model was shown, kept with the run
    cfg = read_json(d / "config.json") if (d / "config.json").is_file() else {}
    meta: dict = {"case": case_id, "variant": variant, "workflow": case["workflow"], "capability": case["capability"],
            "rc": rc, "elapsed_s": elapsed, "session": str(d), "repo": guest.repo if guest else run["repo"],
            "revision": run["revision"], "model": cfg.get("model") or settings["model"],
            "effort": cfg.get("reasoning_effort") or settings["reasoning_effort"],
            "provider": cfg.get("provider") or "", "max_cost_usd": settings["max_cost_usd"]}
    meta.update(result_of(rundir / "events.jsonl"))
    state_path = d / ".state" / "meta.json"
    state = read_json(state_path) if state_path.is_file() else {}
    meta["auth_route"] = state.get("auth")
    if plan_usage:
        meta["cost_basis"] = "api_equivalent_estimate"
        if state.get("auth") != "chatgpt":
            meta["status"] = "error"
            meta["summary"] = "ChatGPT-plan usage was not recorded; the run cannot be counted."
    meta["cost_known"] = (state.get("cost_known") is True
                          and isinstance(state.get("model_calls"), int) and state["model_calls"] > 0
                          and state.get("model_calls") == meta.get("model_calls")
                          and state.get("cost_usd") == meta.get("cost_usd"))
    try:
        (rundir / "transcript.md").write_text(session.export_markdown(d), encoding="utf-8")
    except Exception as exc:                 # a transcript is a nicety, never a reason to lose a run
        meta["transcript_error"] = f"{type(exc).__name__}: {exc}"
    write_json(rundir / "meta.json", meta)
    return rc


def safe_work() -> bool:
    if WORK.is_symlink() or WORK.resolve().is_relative_to(ROOT.resolve()):
        return False
    if not WORK.exists():
        return True
    info = WORK.stat()
    return WORK.is_dir() and info.st_uid == os.getuid() and not info.st_mode & 0o022


def run_all(args) -> int:
    if not safe_work():
        print("PILOT_WORK must be outside the repository, owned by you, and not writable by others", file=sys.stderr)
        return 2
    plan_mode = getattr(args, "chatgpt_plan", None)
    if not args.dry and not args.provider_limit_confirmed and not plan_mode:
        print("Configure and verify a provider-side hard USD limit covering all pilot usage, then pass "
              "--provider-limit-confirmed. Local accounting cannot enforce provider charges.")
        return 2
    sandbox = getattr(args, "sandbox", None)
    stock_first = getattr(args, "stock_first", False)
    if plan_mode and (not sandbox or args.cases or args.variants or (plan_mode == "full" and stock_first)):
        print("ChatGPT benchmarks require --sandbox and use a fixed case list and trial order", file=sys.stderr)
        return 2
    if plan_mode and not args.dry:
        from freehand.runtime.auth import Store

        if not Store().has_login():
            print("No ChatGPT sign-in on the host; run `freehand login` first", file=sys.stderr)
            return 2
    if sandbox:
        from vm_bridge import Guest, GuestError, validate_sandbox

        try:
            validate_sandbox(sandbox)
        except (ValueError, GuestError) as exc:
            print(f"Guest preflight failed: {exc}", file=sys.stderr)
            return 2
    manifest = CASES.read_bytes()
    data = json.loads(manifest)
    settings = data["settings"]
    wanted = CHATGPT_SMOKE_CASES if plan_mode == "smoke" else set(args.cases or ())
    if wanted - {c["id"] for c in data["cases"]}:
        print("Unknown pilot case ID", file=sys.stderr)
        return 2
    cases = [c for c in data["cases"] if not wanted or c["id"] in wanted]
    variants = args.variants or ["A", "B"]
    if len(set(variants)) != len(variants):
        print("Duplicate pilot variant", file=sys.stderr)
        return 2
    stamp = f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{time.time_ns() % 1_000_000_000:09d}"
    work_root = WORK / stamp
    WORK.mkdir(parents=True, exist_ok=True, mode=0o700)
    root = Path(args.out) if args.out else RUNS / stamp
    root = root.resolve()                       # the child process runs in the worktree, so it needs absolute paths
    root.mkdir(parents=True, exist_ok=True)
    stock_first = plan_mode == "smoke" or stock_first
    if stock_first:
        variants = sorted(variants)
    plan = plan_runs(cases, variants, stock_first=stock_first)
    plan_path = root / "plan.json"
    planned = {"settings": settings, "manifest_sha256": hashlib.sha256(manifest).hexdigest(), "dry": args.dry,
               "sandbox": sandbox, "chatgpt_plan": plan_mode,
               "runs": [[case["id"], variant] for case, variant in plan]}
    if plan_path.exists():
        prior = read_json(plan_path)
        if prior.get("chatgpt_smoke") is True:
            prior.setdefault("chatgpt_plan", "smoke")
        if any(prior.get(key) != val for key, val in planned.items()):
            print("Output already has a different plan; use a new output root", file=sys.stderr)
            return 2
    else:
        write_json(plan_path, {"stamp": stamp, **planned})
    work_root.mkdir(mode=0o700)
    (work_root / ".freehand-pilot-work").touch()
    print(f"{len(plan)} runs into {root}")
    for case, variant in plan:
        rundir, slot = root / f"{case['id']}-{variant}", work_root / f"{case['id']}-{variant}"
        if (rundir / "meta.json").is_file():
            meta = read_json(rundir / "meta.json")
            if meta.get("status") in ("done", "stopped_max_cost") and meta.get("cost_known") is True:
                print(f"{case['id']}-{variant}: already run, kept")
                continue
            print(f"{case['id']}-{variant}: unsuccessful attempt; use a new output root to retry")
            return 2
        if (rundir / "run.json").exists() or slot.exists():
            print(f"{case['id']}-{variant}: incomplete attempt; use a new output root to retry")
            return 2
        else:
            try:
                run = prepare(case, variant, slot, rundir, copy_auth=not (args.dry or plan_mode))
                if sandbox:
                    guest = Guest.prepare(sandbox, Path(run["repo"]), HOMES / variant)
                    run["guest"] = guest.metadata()
                if plan_mode:
                    run["chatgpt_plan"] = plan_mode
                if sandbox:
                    write_json(rundir / "run.json", run)
            except Exception as exc:            # a broken fixture is an invalid pair, not a failed case
                rundir.mkdir(parents=True, exist_ok=True)
                write_json(rundir / "run.json", {"case": case["id"], "variant": variant, "repo": "", "home": "",
                                                 "revision": "", "graders": [], "signed_in": False})
                write_json(rundir / "meta.json", {"case": case["id"], "variant": variant, "status": "error",
                                                  "summary": "the fixture could not be prepared: " + str(exc)})
                print("  fixture failed: " + str(exc))
                return 2
        if args.dry:
            location = guest.repo if sandbox else run["repo"]
            print(f"{case['id']}-{variant}: {case['workflow']} fixture ready at {location}")
            continue
        if not plan_mode and not run["signed_in"]:
            print(f"{case['id']}-{variant}: no credential to run with: sign in first")
            return 2
        cap = valid_amount(settings.get("total_cap_usd"))
        allowance = valid_amount(settings.get("max_cost_usd"))
        if cap is None or allowance is None or allowance <= 0:
            print("Invalid pilot budget settings")
            return 2
        ledger_path = WORK / "budget.json"
        with open(WORK / "budget.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                ledger = read_json(ledger_path) if ledger_path.exists() else {"cap_usd": cap, "runs": []}
                if ledger.get("cap_usd") != cap or not isinstance(ledger.get("runs"), list):
                    raise ValueError("invalid or changed budget ledger")
                total = 0.0
                for entry in ledger["runs"]:
                    cost = valid_amount(entry.get("cost_usd"))
                    if entry.get("state") != "complete" or cost is None:
                        raise ValueError("unresolved or invalid budget entry")
                    total += cost
                if plan_mode:
                    slots = CHATGPT_SMOKE_TRIALS if plan_mode == "smoke" else len(plan)
                    used = sum((entry.get("chatgpt_plan") or ("smoke" if entry.get("chatgpt_smoke") else None))
                               == plan_mode for entry in ledger["runs"])
                    if used >= slots:
                        print(f"All {slots} ChatGPT-plan {plan_mode} trial slots have been used")
                        return 3
                if total + allowance > cap:
                    print("Insufficient remaining pilot allowance")
                    return 3
                entry = {"state": "reserved", "allowance_usd": allowance, "output": str(rundir)}
                if plan_mode:
                    entry["chatgpt_plan"] = plan_mode
                ledger["runs"].append(entry)
                save_ledger(ledger_path, ledger)
                if case.get("workflow") == "web":
                    last = ledger.get("last_web_start")
                    if last is not None:
                        time.sleep(max(0, 10 - (time.time() - last)))
                    ledger["last_web_start"] = time.time()
                    save_ledger(ledger_path, ledger)
                print(f"{case['id']}-{variant}: {case['workflow']} ...", flush=True)
                rc = spawn(case, run, rundir)
                meta = read_json(rundir / "meta.json") if (rundir / "meta.json").is_file() else {}
                cost = valid_amount(meta.get("cost_usd"))
                if (cost is None or meta.get("cost_known") is not True
                        or (plan_mode and meta.get("auth_route") != "chatgpt")):
                    print("Missing or invalid cost; reservation remains unresolved")
                    return 2
                entry.update(state="complete", cost_usd=cost)
                save_ledger(ledger_path, ledger)
            except (OSError, ValueError, TypeError, AttributeError) as exc:
                print(f"Budget accounting error: {exc}")
                return 2
        cost_label = "estimated_api_cost_usd" if plan_mode else "cost"
        print(f"  rc={rc} status={meta.get('status')} {cost_label}={meta.get('cost_usd')} "
              f"tool_calls={meta.get('tool_calls')} elapsed={meta.get('elapsed_s')}s")
        if meta.get("status") not in ("done", "stopped_max_cost"):
            return 2
    return 0


def valid_amount(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def save_ledger(path: Path, ledger: dict) -> None:
    temporary = path.with_suffix(".tmp")
    with open(temporary, "w", encoding="utf-8") as out:
        json.dump(ledger, out, indent=2)
        out.write("\n")
        out.flush()
        os.fsync(out.fileno())
    os.replace(temporary, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def clean(stamp: str | None) -> int:
    """Drop the work directories. A fixture is a plain copy, so nothing has to come out of git's own list."""
    if not safe_work():
        print("Refusing to clean an unsafe PILOT_WORK", file=sys.stderr)
        return 2
    if stamp is not None and not STAMP.fullmatch(stamp):
        print("Invalid pilot stamp", file=sys.stderr)
        return 2
    if not WORK.exists():
        return 0
    targets = [WORK / stamp] if stamp else sorted(WORK.iterdir())
    for target in targets:
        if not STAMP.fullmatch(target.name):
            continue
        marker = target / ".freehand-pilot-work"
        if target.is_symlink() or not target.is_dir() or marker.is_symlink() or not marker.is_file():
            print(f"Refusing to clean unowned work directory: {target}", file=sys.stderr)
            return 2
        try:
            shutil.rmtree(target)
        except OSError as exc:
            print(f"Could not remove {target}: {exc}", file=sys.stderr)
            return 2
        print("removed " + str(target))
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    p.add_argument("--one", nargs=3, metavar=("CASE", "VARIANT", "RUNDIR"), help=argparse.SUPPRESS)
    p.add_argument("--cases", nargs="*", default=[], help="only these case ids, e.g. --cases 01 05 09")
    p.add_argument("--variants", nargs="*", choices=("A", "B"), default=[], help="only these variants")
    p.add_argument("--out", help="run root (default pilot/runs/<UTC stamp>)")
    p.add_argument("--dry", action="store_true", help="build every fixture and home, then stop before the model")
    p.add_argument("--sandbox", help="keep the model on the host and execute Bash in this dedicated local microsandbox")
    p.add_argument("--stock-first", action="store_true", help="run A before B for each selected case (smoke tests only)")
    billing = p.add_mutually_exclusive_group()
    billing.add_argument("--provider-limit-confirmed", action="store_true",
                         help="confirm a provider-side hard USD limit covering all pilot usage")
    billing.add_argument("--chatgpt-smoke", dest="chatgpt_plan", action="store_const", const="smoke",
                         help="use ChatGPT plan only for six local VM trials; report API-equivalent estimates")
    billing.add_argument("--chatgpt-full", dest="chatgpt_plan", action="store_const", const="full",
                         help="use ChatGPT plan only for all paired local VM trials; no paid API fallback")
    p.add_argument("--clean", nargs="?", const="all", help="remove owned pilot fixtures and homes, not budget records")
    args = p.parse_args(argv)
    if args.one:
        return one(args.one[0], args.one[1], Path(args.one[2]))
    if args.clean:
        return clean(None if args.clean == "all" else args.clean)
    return run_all(args)


if __name__ == "__main__":
    sys.exit(main())
