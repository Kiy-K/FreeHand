#!/usr/bin/env python3
"""A Terminal-Bench 2.1 subset, run in Modal sandboxes made from each task's own image.

The model session stays on this host; every command it runs, and the task's own
verifier, execute in one cloud sandbox per task. Tasks run one at a time, so the
heavy work never uses local memory.

    uv run python pilot/terminalbench.py --tasks regex-log polyglot-c-py
    uv run python pilot/terminalbench.py --tasks regex-log --dry   # solution and verifier only

Each task is public Terminal-Bench task: its container image is pulled from the
registry, its tests are copied to /tests, and its reward comes from
/logs/verifier/reward.txt. A trial calls the real model, so --dry, which runs
only the shipped solution, is the offline check.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from agent_session import MAX_COST_USD, MODEL, TIMEOUT_S, Timed, result_of, trial_overrides
from artifacts import read_json, write_json

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "pilot" / "runs"
WORK = Path(os.environ.get("TERMINALBENCH_WORK") or Path.home() / ".local" / "state" / "freehand-terminalbench")
DATASET = "harborframework/terminal-bench-2.1"
API = f"https://huggingface.co/api/datasets/{DATASET}"
RAW = f"https://huggingface.co/datasets/{DATASET}/resolve/main/"
HELPER = Path(__file__).resolve().parent / "modal_exec.py"
MODAL = ("uv", "run", "--no-project", "--with", "modal", "python", str(HELPER))
DEFAULT_TASKS = ("configure-git-webserver", "regex-log", "polyglot-c-py")


class Unsupported(RuntimeError):
    pass


def fetch_task(task: str) -> Path:
    """The task directory, downloaded once from the public dataset."""
    dest = WORK / "tasks" / task
    if (dest / ".fetched").is_file():
        return dest
    with urllib.request.urlopen(API, timeout=60) as response:
        tree = json.load(response)
    prefix = f"tasks/{task}/"
    for item in tree["siblings"]:
        name = item["rfilename"]
        if not name.startswith(prefix) or name.endswith(".enc"):
            continue
        target = dest / name[len(prefix):]
        target.parent.mkdir(parents=True, exist_ok=True)
        url = RAW + name
        if not url.startswith("https://huggingface.co/"):
            raise Unsupported("the task source must be the public https dataset")
        with urllib.request.urlopen(url, timeout=120) as response, target.open("wb") as out:
            shutil.copyfileobj(response, out)
    (dest / ".fetched").touch()
    return dest


def dockerfile_steps(text: str) -> list[tuple[str, str]]:
    """The Dockerfile's instructions, one per logical line, continuations joined."""
    steps, buf = [], ""
    for line in text.splitlines():
        stripped = line.strip()
        if not buf and (not stripped or stripped.startswith("#")):
            continue
        if stripped.endswith("\\"):
            buf += stripped[:-1] + " "
            continue
        buf += stripped
        op, _, arg = buf.strip().partition(" ")
        steps.append((op.upper(), arg.strip()))
        buf = ""
    return steps


def workdir_of(steps: list[tuple[str, str]]) -> str:
    workdir = "/app"
    for op, arg in steps:
        if op == "WORKDIR":
            workdir = arg if arg.startswith("/") else workdir.rstrip("/") + "/" + arg
    return workdir


def toml_scalars(text: str) -> dict[tuple[str, str], str]:
    """Enough TOML for task.toml: section, key and scalar value."""
    out, section = {}, ""
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            continue
        key, sep, value = line.partition("=")
        if sep:
            out[(section, key.strip())] = value.strip().strip('"')
    return out


def spec(task_dir: Path) -> dict:
    data = toml_scalars((task_dir / "task.toml").read_text(encoding="utf-8"))

    def get(section: str, key: str, default: str | int) -> str | int:
        value = data.get((section, key))
        return default if value is None else value

    return {"image": get("environment", "docker_image", ""),
            "cpus": float(get("environment", "cpus", 1)),
            "memory": int(get("environment", "memory_mb", 2048)),
            "agent_timeout": float(get("agent", "timeout_sec", 900)),
            "verifier_timeout": float(get("verifier", "timeout_sec", 900))}


class Modal:
    """The model's Bash in one dedicated cloud sandbox, made from the task's image."""

    def __init__(self, sandbox: str, workdir: str):
        self.name, self.workdir = sandbox, workdir

    @classmethod
    def create(cls, image: str, workdir: str, cpus: float, memory: int) -> "Modal":
        p = subprocess.run([*MODAL, "--create", image, "--workdir", workdir, "--cpus", str(cpus),
                            "--memory", str(memory)], capture_output=True, text=True, timeout=1800)
        if p.returncode:
            raise Unsupported((p.stderr or p.stdout).strip())
        return cls(p.stdout.strip().splitlines()[-1], workdir)

    def exec(self, command: str, *, cwd: str | None = None, timeout: int = 120) -> subprocess.CompletedProcess:
        return subprocess.run([*MODAL, "--sandbox", self.name, "--workdir", cwd or self.workdir,
                               "--timeout", str(max(1, min(timeout, 3600))), "--",
                               "/bin/bash", "-lc", "exec 2>&1\n" + command],
                              capture_output=True, text=True, timeout=timeout + 60)

    def bash_invocation(self, command: str, timeout: int) -> tuple[list[str], dict[str, str]]:
        # The model's command is one argv item to the guest Bash, never a host shell string.
        return ([*MODAL, "--sandbox", self.name, "--workdir", self.workdir,
                 "--timeout", str(max(1, min(timeout, 3600))), "--",
                 "/bin/bash", "-lc", "exec 2>&1\n" + command], dict(os.environ))

    def write(self, local: Path, remote: str) -> None:
        p = subprocess.run([*MODAL, "--sandbox", self.name, "--write", str(local), remote],
                           capture_output=True, text=True, timeout=600)
        if p.returncode:
            raise Unsupported((p.stderr or p.stdout).strip())

    def kill(self) -> None:
        subprocess.run([*MODAL, "--sandbox", self.name, "--kill"], capture_output=True, text=True, timeout=120)


def upload_tests(m: Modal, tests: Path) -> None:
    m.exec("mkdir -p /tests /logs/verifier", timeout=60)
    for source in sorted(tests.rglob("*")):
        if source.is_file():
            m.write(source, "/tests/" + source.relative_to(tests).as_posix())


def verify(m: Modal, workdir: str, timeout: float) -> dict:
    """The task's own verifier, inside the sandbox: only a reward written by this run counts."""
    m.exec("mkdir -p /logs/verifier && if [ -e /logs/verifier/reward.txt ]; then "
           "mv /logs/verifier/reward.txt /logs/verifier/reward.previous; fi", timeout=60)
    try:
        p = m.exec("bash /tests/test.sh", cwd=workdir, timeout=int(timeout))
        log = (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired as exc:
        return {"reward": "", "status": "invalid", "reason": f"the verifier did not finish in {timeout}s",
                "verifier_log_tail": (str(exc.stdout or "") + str(exc.stderr or ""))[-2000:]}
    reward = m.exec("cat /logs/verifier/reward.txt", timeout=60).stdout.strip()
    return {"reward": reward, "status": "pass" if reward == "1" else ("fail" if reward == "0" else "invalid"),
            "verifier_log_tail": log[-2000:]}


def one(task: str, rundir: Path) -> int:
    """One session: this is what --one runs in its own process."""
    rundir = Path(rundir).resolve()
    run = read_json(rundir / "run.json")
    repo = Path(run["repo"])
    os.environ["FREEHAND_HOME"] = run["home"]
    os.chdir(repo)

    from rich.console import Console

    from freehand import session, ui
    from freehand.runtime.auth import Store

    session.set_trust(repo, True)
    store = Store(Path(os.environ["HOST_FREEHAND_HOME"]))
    d = session.create(repo, interactive=False, overrides=trial_overrides())
    context = session.context_block(repo, project=False)
    m = Modal(run["modal"]["sandbox"], run["modal"]["workdir"])
    context = context.replace(str(repo), m.workdir).replace(run["home"], "/root")
    (d / "task.md").write_text(context + run["prompt"] + "\n", encoding="utf-8")
    t0 = time.time()
    with (rundir / "events.jsonl").open("w", encoding="utf-8") as f:
        rc, _ = ui.run_headless(d, console=Console(stderr=True, highlight=False), json_out=Timed(f, t0),
                                chatgpt_store=store, bash_invocation=m.bash_invocation)
    elapsed = round(time.time() - t0, 1)
    shutil.copy2(d / "task.md", rundir / "task.md")
    meta: dict = {"task": task, "rc": rc, "elapsed_s": elapsed, "session": str(d)}
    meta.update(result_of(rundir / "events.jsonl"))
    state_path = d / ".state" / "meta.json"
    state = read_json(state_path) if state_path.is_file() else {}
    meta["auth_route"] = state.get("auth")
    meta["cost_basis"] = "api_equivalent_estimate"
    meta["cost_known"] = (state.get("cost_known") is True and isinstance(state.get("model_calls"), int)
                          and state["model_calls"] > 0 and state.get("model_calls") == meta.get("model_calls")
                          and state.get("cost_usd") == meta.get("cost_usd"))
    try:
        (rundir / "transcript.md").write_text(session.export_markdown(d), encoding="utf-8")
    except Exception as exc:                 # a transcript is a nicety, never a reason to lose a run
        meta["transcript_error"] = f"{type(exc).__name__}: {exc}"
    write_json(rundir / "meta.json", meta)
    return rc


def trial(task: str, rundir: Path, dry: bool, keep: bool) -> dict:
    task_dir = fetch_task(task)
    settings = spec(task_dir)
    steps = dockerfile_steps((task_dir / "environment" / "Dockerfile").read_text(encoding="utf-8"))
    workdir = workdir_of(steps)
    rundir.mkdir(parents=True, exist_ok=True)
    write_json(rundir / "task.json", {"task": task, "workdir": workdir, **settings})
    m = Modal.create(settings["image"], workdir, settings["cpus"], settings["memory"])
    try:
        outcome: dict | None = None
        if dry:
            solve = task_dir / "solution" / "solve.sh"
            if solve.is_file():
                m.write(solve, "/root/solve.sh")
                m.exec("bash /root/solve.sh", timeout=1800)
        else:
            home = (rundir / "home").resolve()
            home.mkdir(parents=True, exist_ok=True)
            run = {"task": task, "repo": str(task_dir.resolve()), "home": str(home),
                   "prompt": (task_dir / "instruction.md").read_text(encoding="utf-8"),
                   "modal": {"sandbox": m.name, "workdir": workdir}}
            write_json(rundir / "run.json", run)
            host_home = Path(os.environ.get("FREEHAND_HOME") or Path.home() / ".freehand").resolve()
            limit = TIMEOUT_S + settings["agent_timeout"]
            cmd = [sys.executable, str(Path(__file__).resolve()), "--one", task, str(rundir)]
            try:
                proc = subprocess.run(cmd, cwd=task_dir, env=dict(os.environ, HOST_FREEHAND_HOME=str(host_home)),
                                      capture_output=True, text=True, timeout=limit)
                (rundir / "session.log").write_text((proc.stdout or "") + (proc.stderr or ""), encoding="utf-8")
            except subprocess.TimeoutExpired as exc:
                (rundir / "session.log").write_text(str(exc.stdout or "") + str(exc.stderr or ""),
                                                     encoding="utf-8")
                outcome = {"status": "invalid", "reason": f"the model session did not finish in {limit:.0f}s"}
            meta = read_json(rundir / "meta.json") if (rundir / "meta.json").is_file() else {}
            if outcome is None and (meta.get("auth_route") != "chatgpt"
                                    or meta.get("status") not in (None, "done", "stopped_max_cost")):
                reason = meta.get("summary") or meta.get("status") or "no result"
                outcome = {"status": "invalid", "reason": f"the session failed: {reason}"}
        if outcome is None:
            upload_tests(m, task_dir / "tests")
            outcome = verify(m, workdir, settings["verifier_timeout"])
        meta = read_json(rundir / "meta.json") if (rundir / "meta.json").is_file() else {}
        outcome.update({"task": task, "cost_usd": meta.get("cost_usd"), "tool_calls": meta.get("tool_calls"),
                        "elapsed_s": meta.get("elapsed_s"), "sandbox": m.name})
        write_json(rundir / "result.json", outcome)
        return outcome
    finally:
        if not keep:
            m.kill()


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    p.add_argument("--one", nargs=2, metavar=("TASK", "RUNDIR"), help=argparse.SUPPRESS)
    p.add_argument("--tasks", nargs="*", default=list(DEFAULT_TASKS), help="Terminal-Bench task names")
    p.add_argument("--out", help="run root (default pilot/runs/tb-<UTC stamp>)")
    p.add_argument("--dry", action="store_true", help="run the shipped solution and verifier instead of the model")
    p.add_argument("--keep-sandbox", action="store_true", help="leave each sandbox running for inspection")
    p.add_argument("--cap", type=float, default=20.0, help="estimated API-equivalent cap for the run")
    args = p.parse_args(argv)
    if args.one:
        return one(*args.one)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    root = (Path(args.out) if args.out else RUNS / f"tb-{stamp}").resolve()
    root.mkdir(parents=True, exist_ok=True)
    write_json(root / "plan.json", {"stamp": stamp, "tasks": args.tasks, "dry": args.dry, "model": MODEL,
                                   "max_cost_usd": MAX_COST_USD, "cap_usd": args.cap})
    outcomes, spent = [], 0.0
    try:
        for task in args.tasks:
            if spent > args.cap:
                print(f"stopping: estimated spend {spent:.2f} is over the {args.cap:.2f} cap", flush=True)
                break
            print(f"{task}: running", flush=True)
            outcome = trial(task, root / task, args.dry, args.keep_sandbox)
            outcomes.append(outcome)
            spent += outcome.get("cost_usd") or 0.0
            print(f"  {outcome['status']} reward={outcome.get('reward')}"
                  + (f" cost={outcome['cost_usd']:.4f}" if isinstance(outcome.get("cost_usd"), (int, float))
                     else "") + f" total={spent:.4f}", flush=True)
    finally:
        write_json(root / "results.json", {"outcomes": outcomes, "estimated_cost_usd": round(spent, 6)})
    passed = sum(1 for o in outcomes if o["status"] == "pass")
    print(f"{passed}/{len(outcomes)} passed, estimated cost {spent:.4f} USD -> {root}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

