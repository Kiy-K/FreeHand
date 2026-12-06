#!/usr/bin/env python3
"""A validated SWE-bench Verified subset, run with Freehand one trial at a time.

The task set is public and validated, and the machines are already prepared:
each instance's checkout and virtualenv sit in the local caches, and grading
uses the dataset's own FAIL_TO_PASS and PASS_TO_PASS lists. Trials run
sequentially, so a finished trial's memory is released before the next starts.

The model session stays on this host and every Bash command it runs executes in
one dedicated Maritime cloud sandbox, so the heavy work never uses local memory.

    uv run --with pyarrow python pilot/swebench.py --dry
    uv run --with pyarrow python pilot/swebench.py --ids pytest-dev__pytest-7982

A trial calls the real model, so this is not a test: --dry prepares every
fixture, applies the dataset's gold patch and grades it, and stops before the
model. No credential is copied into a fixture home or into the sandbox; the
ChatGPT sign-in stays in the host home, as in the pilot.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from agent_session import EFFORT, MAX_COST_USD, MODEL, TIMEOUT_S, Timed, result_of, trial_overrides

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "pilot" / "runs"
WORK = Path(os.environ.get("SWEBENCH_WORK") or Path.home() / ".local" / "state" / "freehand-swebench")
VERIFY = Path(os.environ.get("SWEBENCH_VERIFY") or Path.home() / ".cache" / "oxide" / "agent-eval" / "verify")
DEFAULT_DATASET = (Path.home() / ".cache" / "huggingface" / "datasets" / "princeton-nlp___swe-bench_verified"
                   / "default" / "0.0.0" / "c104f840cc67f8b6eec6f759ebc8b2693d585d4a" / "swe-bench_verified-test.arrow")
TOTAL_CAP_USD = 20.0
SANDBOX = "freehand-swebench"
GUEST = Path("/home/user")
DEFAULT_IDS = (
    "pytest-dev__pytest-7982",
    "pytest-dev__pytest-7432",
    "psf__requests-2931",
    "psf__requests-2317",
    "pylint-dev__pylint-6903",
    "mwaskom__seaborn-3069",
)
STATUS = re.compile(r"^(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\s+(.*)$")
TEST_FILE = re.compile(r"^diff --git a/(\S+) b/\S+$", re.MULTILINE)


def read_json(path: Path) -> dict:
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")


def git(repo: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if p.returncode:
        raise RuntimeError(f"git {' '.join(args)} failed in {repo}:\n{p.stderr.strip()}")
    return p.stdout


def dataset_rows(dataset: Path, ids: list[str]) -> dict[str, dict]:
    """The requested instances with their issue text, patches and test lists."""
    try:
        import pyarrow as pa
    except ImportError:
        raise SystemExit("pyarrow is needed to read the dataset: uv run --with pyarrow python pilot/swebench.py") from None
    table = pa.ipc.open_stream(str(dataset)).read_all()
    names = table.schema.names
    rows = {row: {name: table.column(name)[i].as_py() for name in names}
            for i, row in enumerate(table.column("instance_id").to_pylist())}
    missing = [i for i in ids if i not in rows]
    if missing:
        raise SystemExit("not in the dataset: " + ", ".join(missing))
    return {i: rows[i] for i in ids}


def prepared(task: str) -> tuple[Path, Path]:
    """The base checkout (HEAD is the base commit tree) and the virtualenv already built for this instance."""
    for suffix in ("current", "dated"):
        repo = VERIFY / f"{task}.{suffix}"
        venv = VERIFY / f"{task}.{suffix}.venv"
        if repo.is_dir() and venv.is_dir():
            return repo, venv
    raise SystemExit(f"no prepared checkout and virtualenv for {task} under {VERIFY}")


def unpack_base(task: str, dest: Path) -> None:
    """A history-free copy of the base commit. The cached checkout's working tree may hold the gold patch,
    so only its committed tree is used."""
    source, _ = prepared(task)
    dest.mkdir(parents=True, exist_ok=True)
    archive = subprocess.run(["git", "-C", str(source), "archive", "HEAD"], capture_output=True, check=True)
    subprocess.run(["tar", "-x", "-C", str(dest)], input=archive.stdout, check=True)
    git(dest, "init", "-q")
    git(dest, "add", "-A")
    git(dest, "-c", "user.name=swebench", "-c", "user.email=swebench@example.invalid", "commit", "-q", "-m", "base")


def task_prompt(row: dict, repo: Path, venv: Path) -> str:
    return (f"You are in a checkout of the {row['repo']} repository at {repo}. Resolve the issue below by "
            f"editing the repository. Do not modify or add tests: the evaluation applies its own test patch. "
            f"The project's virtualenv is {venv}; run it as {venv}/bin/python or {venv}/bin/pytest from the "
            f"checkout. Stop when the issue is resolved.\n\n## Issue\n\n{row['problem_statement']}\n")


class Maritime:
    """The model's Bash in one dedicated cloud sandbox. The model session itself stays on the host."""

    def __init__(self, name: str, task: str, *, root: bool = False, cwd: Path | None = None):
        self.name = name
        self.root = GUEST / "work" / task
        self.repo = self.root / "repo"
        self.venv = self.root / "venv"
        self.as_root = root
        self.cwd = Path(cwd) if cwd else self.repo

    def cli(self, *args: str, check: bool = True, timeout: int = 120) -> subprocess.CompletedProcess:
        p = subprocess.run(["maritime", "sandbox", *args], capture_output=True, text=True, timeout=timeout)
        if check and p.returncode:
            raise RuntimeError((p.stderr or p.stdout).strip() or f"maritime sandbox {' '.join(args[:1])} failed")
        return p

    def exec(self, command: str, *, cwd: Path | None = None, timeout: int = 120) -> subprocess.CompletedProcess:
        return self.cli("exec", self.name, "--timeout-seconds", str(max(1, min(timeout, 3600))),
                        "--cwd", str(cwd or GUEST), "--", "/bin/bash", "-lc", command, timeout=timeout + 30)

    def bash_invocation(self, command: str, timeout: int) -> tuple[list[str], dict[str, str]]:
        # The model's command is one argv item to the guest Bash, never a host shell string.
        shell = ["/usr/bin/sudo", "/bin/bash", "-lc", command] if self.as_root else ["/bin/bash", "-lc", command]
        return (["maritime", "sandbox", "exec", self.name, "--timeout-seconds",
                 str(max(1, min(timeout, 3600))), "--cwd", str(self.cwd), "--env",
                 f"PATH={self.venv}/bin:/usr/local/bin:/usr/bin:/bin",
                 "--", *shell], dict(os.environ))

    def setup(self, upload: Path, local_repo: Path) -> None:
        """Ship the prepared Python, this instance's virtualenv and its base checkout, once."""
        upload.mkdir(parents=True, exist_ok=True)
        self.cli("create", "--name", self.name, "--size", "small", "--keep-awake", check=False, timeout=180)
        probe = self.cli("exec", self.name, "--timeout-seconds", "60", "--", "test", "-x",
                         str(GUEST / "opt" / "python" / "bin" / "python3.9"), check=False)
        if probe.returncode:
            source = Path.home() / ".local" / "share" / "uv" / "python"
            real = next(p for p in source.glob("cpython-3.9.*-linux-x86_64-gnu") if p.is_dir())
            tar = upload / "python.tgz"
            subprocess.run(["tar", "czf", str(tar), "--exclude=*/share/*", "-C", str(source), real.name],
                           check=True)
            self.cli("cp", str(tar), f"{self.name}:/tmp/python.tgz", timeout=600)
            self.exec("mkdir -p /home/user/opt && tar xzf /tmp/python.tgz -C /home/user/opt"
                      f" && mv /home/user/opt/{real.name} /home/user/opt/python", timeout=600)
        source_venv = prepared(self.root.name)[1]
        repo_tar, venv_tar = upload / "repo.tgz", upload / "venv.tgz"
        subprocess.run(["tar", "czf", str(repo_tar), "-C", str(local_repo), "."], check=True)
        subprocess.run(["tar", "czf", str(venv_tar), "-C", str(source_venv.parent), source_venv.name], check=True)
        self.cli("cp", str(repo_tar), f"{self.name}:/tmp/repo.tgz", timeout=600)
        self.cli("cp", str(venv_tar), f"{self.name}:/tmp/venv.tgz", timeout=600)
        self.exec(f"set -e; mkdir -p {self.root}; "
                  f"if [ -e {self.repo} ]; then mv {self.repo} {self.root}/repo.old.$$; fi; "
                  f"if [ -e {self.venv} ]; then mv {self.venv} {self.root}/venv.old.$$; fi; "
                  f"mkdir -p {self.repo}; tar xzf /tmp/repo.tgz -C {self.repo}; "
                  f"tar xzf /tmp/venv.tgz -C {self.root}; mv {self.root}/{source_venv.name} {self.venv}; "
                  f"ln -sf /home/user/opt/python/bin/python3.9 {self.venv}/bin/python; "
                  f"sed -i 's|^home = .*|home = /home/user/opt/python/bin|' {self.venv}/pyvenv.cfg; "
                  f"for f in {self.venv}/lib/python3.9/site-packages/__editable__*; do "
                  f"[ -e \"$f\" ] || continue; sed -i 's|{source_venv.parent}|{self.repo}|g' \"$f\"; done; "
                  f"for f in {self.venv}/bin/*; do sed -i '1s|^#!.*python.*|#!{self.venv}/bin/python|' "
                  f"\"$f\" 2>/dev/null || true; done", timeout=600)

    def model_patch(self) -> str:
        return self.exec("git add -A && git diff --binary $(git rev-list --max-parents=0 HEAD)",
                         cwd=self.repo, timeout=120).stdout

    def kill(self) -> None:
        self.cli("kill", self.name, check=False, timeout=120)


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
    context = session.context_block(repo, project=True)
    options = {}
    if run.get("maritime"):
        m = Maritime(run["maritime"]["sandbox"], task, root=bool(run["maritime"].get("root")),
                     cwd=run["maritime"].get("cwd"))
        context = context.replace(str(repo), str(m.repo)).replace(run["home"], str(GUEST / "home"))
        options["bash_invocation"] = m.bash_invocation
    (d / "task.md").write_text(context + run["prompt"] + "\n", encoding="utf-8")
    t0 = time.time()
    with (rundir / "events.jsonl").open("w", encoding="utf-8") as f:
        rc, _ = ui.run_headless(d, console=Console(stderr=True, highlight=False), json_out=Timed(f, t0),
                                chatgpt_store=store, **options)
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


def restore(repo: Path, files: list[str]) -> None:
    """The tests as the base commit had them, so the evaluation's test patch applies cleanly."""
    for name in files:
        blob = subprocess.run(["git", "-C", str(repo), "show", f"HEAD:{name}"], capture_output=True)
        target = repo / name
        if blob.returncode:
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(blob.stdout)


def parse_report(text: str) -> dict[str, str]:
    """The outcome of every test pytest reported, keyed by the node id it printed."""
    seen = {}
    for line in text.splitlines():
        match = STATUS.match(line.strip())
        if match:
            seen[match.group(2)] = match.group(1)
    return seen


def outcome_for(name: str, seen: dict[str, str]) -> str:
    """A summary line may append " - message" to the id, so fall back to that prefix."""
    if name in seen:
        return seen[name]
    for key, status in seen.items():
        if key.startswith(name + " - "):
            return status
    return "missing"


def editable_roots(venv: Path, repo: Path, source: Path) -> list[str]:
    """The repo paths that shadow a cached checkout's editable install."""
    roots = set()
    for file in (venv / "lib" / "python3.9" / "site-packages").glob("__editable__*"):
        for path in re.findall(r"/[^\s'\"]+", file.read_text(errors="ignore")):
            if path.startswith(str(source)):
                roots.add(str(repo / Path(path).relative_to(source)))
    return sorted(roots)


def grade(task: str, rundir: Path, row: dict, test_timeout: int = TIMEOUT_S) -> dict:
    """Apply the model patch, then the dataset's test patch, and run the dataset's tests."""
    source, venv = prepared(task)
    repo = rundir / "grade"
    if repo.exists():
        shutil.rmtree(repo)
    unpack_base(task, repo)
    patch = (rundir / "model.patch").read_text(encoding="utf-8") if (rundir / "model.patch").is_file() else ""
    applied = bool(patch.strip())
    if applied:
        check = subprocess.run(["git", "-C", str(repo), "apply", "--check", "-"], input=patch, text=True,
                               capture_output=True)
        applied = check.returncode == 0
        if applied:
            subprocess.run(["git", "-C", str(repo), "apply", "-"], input=patch, text=True, check=True)
    restore(repo, TEST_FILE.findall(row["test_patch"]))
    test = subprocess.run(["git", "-C", str(repo), "apply", "-"], input=row["test_patch"], text=True,
                          capture_output=True)
    (rundir / "test_patch.log").write_text(test.stdout + test.stderr, encoding="utf-8")
    if test.returncode:
        return {"status": "invalid", "reason": "the test patch did not apply"}
    f2p = json.loads(row["FAIL_TO_PASS"])
    p2p = json.loads(row["PASS_TO_PASS"])
    pythonpath = os.pathsep.join([str(repo), *editable_roots(venv, repo, source)])
    env = dict(os.environ, PYTHONPATH=pythonpath, PATH=f"{venv}/bin:" + os.environ.get("PATH", ""))
    files = sorted({name.split("::")[0] for name in f2p + p2p})   # node ids with spaces are not valid argv
    try:
        run = subprocess.run([str(venv / "bin" / "python"), "-m", "pytest", "-rA", "-p", "no:cacheprovider",
                              "--no-header", *files], cwd=repo, env=env, capture_output=True, text=True,
                             timeout=test_timeout)
        log = run.stdout + run.stderr
    except subprocess.TimeoutExpired as exc:
        log = str(exc.stdout or "") + str(exc.stderr or "")
        (rundir / "tests.log").write_text(log, encoding="utf-8")
        return {"status": "invalid", "reason": f"the tests did not finish in {test_timeout}s"}
    (rundir / "tests.log").write_text(log, encoding="utf-8")
    seen = parse_report(log)
    detail = {name: outcome_for(name, seen) for name in f2p + p2p}
    failed_f2p = [n for n in f2p if detail[n] != "PASSED"]
    failed_p2p = [n for n in p2p if detail[n] != "PASSED"]
    if not applied:
        return {"status": "fail", "reason": "the model patch was empty or did not apply", "tests": detail}
    return {"status": "pass" if not failed_f2p and not failed_p2p else "fail",
            "failed_fail_to_pass": failed_f2p, "failed_pass_to_pass": failed_p2p, "tests": detail}


def prepare(task: str, rundir: Path, row: dict) -> dict:
    repo = (rundir / "repo").resolve()
    unpack_base(task, repo)
    home = (rundir / "home").resolve()
    home.mkdir(parents=True, exist_ok=True)
    return {"task": task, "repo": str(repo), "home": str(home),
            "prompt": task_prompt(row, repo, prepared(task)[1])}


def trial(task: str, rundir: Path, row: dict, dry: bool, sandbox: str | None,
          test_timeout: int = TIMEOUT_S) -> dict:
    rundir.mkdir(parents=True, exist_ok=True)
    write_json(rundir / "spec.json", {"instance_id": task, "repo": row["repo"], "base_commit": row["base_commit"],
                                     "FAIL_TO_PASS": json.loads(row["FAIL_TO_PASS"]),
                                     "PASS_TO_PASS": json.loads(row["PASS_TO_PASS"])})
    guest, outcome = None, None
    if dry:
        repo = rundir / "repo"
        unpack_base(task, repo)
        subprocess.run(["git", "-C", str(repo), "apply", "-"], input=row["patch"], text=True, check=True)
        (rundir / "model.patch").write_text(row["patch"], encoding="utf-8")
    else:
        run = prepare(task, rundir, row)
        if sandbox:
            guest = Maritime(sandbox, task)
            guest.setup(rundir / "upload", rundir / "repo")
            run["maritime"] = {"sandbox": sandbox}
            run["prompt"] = task_prompt(row, guest.repo, guest.venv)
        write_json(rundir / "run.json", run)
        env = dict(os.environ, HOST_FREEHAND_HOME=str(Path(os.environ.get("FREEHAND_HOME")
                                                          or Path.home() / ".freehand").resolve()))
        cmd = [sys.executable, str(Path(__file__).resolve()), "--one", task, str(rundir)]
        try:
            p = subprocess.run(cmd, cwd=rundir / "repo", env=env, capture_output=True, text=True,
                               timeout=TIMEOUT_S)
            (rundir / "session.log").write_text((p.stdout or "") + (p.stderr or ""), encoding="utf-8")
        except subprocess.TimeoutExpired as exc:
            (rundir / "session.log").write_text(str(exc.stdout or "") + str(exc.stderr or ""), encoding="utf-8")
            outcome = {"status": "invalid", "reason": f"the model session did not finish in {TIMEOUT_S}s"}
        meta = read_json(rundir / "meta.json") if (rundir / "meta.json").is_file() else {}
        if outcome is None and (meta.get("auth_route") != "chatgpt"
                                or meta.get("status") not in (None, "done", "stopped_max_cost")):
            reason = meta.get("summary") or meta.get("status") or "no result"
            outcome = {"status": "invalid", "reason": f"the session failed: {reason}"}
        if outcome is None:
            patch = guest.model_patch() if guest else model_patch(rundir / "repo")
            (rundir / "model.patch").write_text(patch, encoding="utf-8")
    if outcome is None:
        outcome = grade(task, rundir, row, test_timeout)
    meta = read_json(rundir / "meta.json") if (rundir / "meta.json").is_file() else {}
    outcome.update({"task": task, "repo": row["repo"], "cost_usd": meta.get("cost_usd"),
                    "tool_calls": meta.get("tool_calls"), "elapsed_s": meta.get("elapsed_s"),
                    "sandbox": bool(guest)})
    write_json(rundir / "result.json", outcome)
    return outcome


def model_patch(repo: Path) -> str:
    """Every tracked and untracked change the session left, committed or not, as one patch."""
    git(repo, "add", "-A")
    base = git(repo, "rev-list", "--max-parents=0", "HEAD").split()[0]
    return git(repo, "diff", "--binary", base)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    p.add_argument("--one", nargs=2, metavar=("TASK", "RUNDIR"), help=argparse.SUPPRESS)
    p.add_argument("--ids", nargs="*", default=list(DEFAULT_IDS), help="SWE-bench Verified instance ids")
    p.add_argument("--out", help="run root (default pilot/runs/swebench-<UTC stamp>)")
    p.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    p.add_argument("--dry", action="store_true", help="grade the gold patch instead of calling the model")
    p.add_argument("--sandbox", default=SANDBOX, help="Maritime sandbox that runs the model's Bash")
    p.add_argument("--host", action="store_true", help="run the model's Bash on this host instead")
    p.add_argument("--keep-sandbox", action="store_true", help="do not kill the Maritime sandbox at the end")
    p.add_argument("--cap", type=float, default=TOTAL_CAP_USD, help="estimated API-equivalent cap for the run")
    p.add_argument("--test-timeout", type=int, default=TIMEOUT_S, help="seconds one task may spend in its tests")
    args = p.parse_args(argv)
    if args.one:
        return one(*args.one)
    sandbox = None if args.dry or args.host else args.sandbox
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    root = Path(args.out) if args.out else RUNS / f"swebench-{stamp}"
    root.mkdir(parents=True, exist_ok=True)
    root = root.resolve()
    rows = dataset_rows(args.dataset, args.ids)
    write_json(root / "plan.json", {"stamp": stamp, "ids": args.ids, "dry": args.dry, "model": MODEL,
                                   "effort": EFFORT, "max_cost_usd": MAX_COST_USD, "cap_usd": args.cap,
                                   "sandbox": sandbox})
    outcomes, spent = [], 0.0
    try:
        for task in args.ids:
            if spent > args.cap:
                print(f"stopping: estimated spend {spent:.2f} is over the {args.cap:.2f} cap", flush=True)
                break
            print(f"{task}: running", flush=True)
            outcome = trial(task, root / task, rows[task], args.dry, sandbox, args.test_timeout)
            outcomes.append(outcome)
            spent += outcome.get("cost_usd") or 0.0
            print(f"  {outcome['status']}"
                  + (f" ({outcome['reason']})" if outcome.get("reason") else "")
                  + (f" cost={outcome['cost_usd']:.4f}" if isinstance(outcome.get("cost_usd"), (int, float))
                     else "") + f" total={spent:.4f}", flush=True)
    finally:
        write_json(root / "results.json", {"outcomes": outcomes, "estimated_cost_usd": round(spent, 6)})
        if sandbox and not args.keep_sandbox:
            Maritime(sandbox, args.ids[0] if args.ids else "cleanup").kill()
    passed = sum(1 for o in outcomes if o["status"] == "pass")
    print(f"{passed}/{len(outcomes)} passed, estimated cost {spent:.4f} USD -> {root}")
    return 0



if __name__ == "__main__":
    sys.exit(main())
