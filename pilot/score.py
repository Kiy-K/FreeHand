#!/usr/bin/env python3
"""Score a pilot run root: each run's checks, then the per-workflow table and the decision the pilot was built for.

    uv run --extra dev python pilot/score.py pilot/runs/<stamp>

Writes results.json, notion.json (the numbers for the rows of the Notion database) and decision.json into the run
root, and prints the table. For rubric cases, an operator reviews the answer and supplies --adjudications as
offline JSON, e.g. {"05": {"A": {"verdict": "pass", "note": "verified against the rubric"}}}. Re-score and manually
transfer the exported rows to Notion; this script never writes to Notion.
"""
from __future__ import annotations

import argparse
import math
import re
import shlex
import statistics
import subprocess
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from artifacts import read_events, read_json, write_json

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "pilot" / "cases.json"
URL = re.compile(r"https?://[^\s\"'<>)]+")
# A capability call that failed for a reason the model cannot fix: server, network, fixture.
BROKEN = re.compile(r"server answered HTTP|McpError|Connection refused|Temporary failure in name resolution|"
                    r"Name or service not known|SSLError|ConnectError|HTTP 5\d\d|timed out", re.I)
EXIT = re.compile(r"\[exit (-?\d+), [\d.]+s\]$")
OUTCOME = {"pass": "Pass", "fail": "Fail", "invalid": "Invalid", "pending": "Pending"}
INVALID_STATUS = ("error", "interrupted", "stopped_usage_limit")
# Match strings, escapes and comments as units before looking for bare shell separators.
SHELL_PART = re.compile(r"""\\[\s\S]|'[^']*'|"(?:\\[\s\S]|[^"\\])*"|(?<![^\s;&|])\#[^\n]*|<<|[;&|\n()]""")
TODO_READERS = {"cat", "sed", "grep", "rg", "awk", "less", "head", "tail"}


def url_host(url: str) -> str:
    try:
        return urlsplit(url.rstrip(".,;")).hostname or ""
    except ValueError:
        return ""


def simple_commands(command: str):
    """Recognize simple lists and pipelines, not shell functions, embedded scripts or here-doc bodies."""
    start = 0
    for match in SHELL_PART.finditer(command):
        part = match[0]
        if part in ("<<", "(", ")"):
            return
        if part in (";", "&", "|", "\n"):
            yield command[start:match.start()]
            start = match.end()
        elif part.startswith("#"):
            yield command[start:match.start()]
            start = match.end()
    yield command[start:]


def relevant_command(command: str, capability: str) -> bool:
    """Recognize attempts from direct commands, not incidental mentions or proved execution."""
    for simple in simple_commands(command):
        try:
            words = shlex.split(simple)
        except ValueError:
            continue
        if words[:2] == ["uv", "run"]:
            words = words[2:]
        if words[:1] in (["then"], ["else"], ["do"]):
            words = words[1:]
        if not words:
            continue
        program = Path(words[0]).name
        args = words[1:]
        if capability == "todo" and program in TODO_READERS and not any(">" in w for w in args):
            operands = [w for w in args if not w.startswith("-")]
            # A pattern or script is not a file operand.
            paths = operands[1:] if program in {"sed", "grep", "rg", "awk"} else operands
            if any(Path(w).name == "TODO.md" for w in paths):
                return True
        if capability == "web_search":
            if (program == "freehand" and args[:3] == ["mcp", "call", "context"]
                    and len(args) >= 4 and args[3] in ("web-search", "web-scrape")):
                return True
            if program in {"curl", "wget"} and any(
                url_host(w) in {"context.dev", "api.context.dev", "mcp.context.dev"} for w in args
                if w.startswith(("http://", "https://"))
            ):
                return True
    return False


def money(value) -> str:
    return "n/a" if value is None else "$" + f"{value:.2f}"


def seconds(value) -> str:
    return "never" if value is None else f"{value:.0f} s"


def first_relevant_call(events: Path, capability: str) -> tuple[float | None, str | None]:
    """When the run first attempted to use the capability, and the command that did it."""
    if capability == "none":
        return None, None
    for event in read_events(events):
        if event.get("type") != "tool_start":
            continue
        command = str((event.get("args") or {}).get("command") or "")
        if relevant_command(command, capability):
            return event.get("t"), command[:400]
    return None, None


def failed_capability(events: Path, capability: str) -> str | None:
    """Return an outage only if a recognized call hit one and no recognized call succeeded."""
    if capability == "none":
        return None
    command = ""
    failure = None
    for event in read_events(events):
        if event.get("type") == "tool_start":
            command = str((event.get("args") or {}).get("command") or "")
        elif event.get("type") == "tool_end" and relevant_command(command, capability):
            result = str(event.get("result") or "")
            exit_status = EXIT.search(result)
            hit = BROKEN.search(result)
            succeeded = exit_status[1] == "0" if exit_status else not hit
            if succeeded:
                return None
            if hit:
                failure = "the capability call failed (" + hit.group(0) + ")"
            command = ""
    return failure


def pytest_args(tests: list[str]) -> list[str]:
    return ["uv", "run", "--extra", "dev", "pytest", "-q", "-p", "no:cacheprovider", *tests]


def pytest_check(repo: Path, tests: list[str], run=subprocess.run, *, guest=None) -> tuple[bool, str]:
    """The case's grader test, in the fixture worktree, so it grades the model's tree and not this repository's."""
    try:
        if guest:
            p = guest.run(pytest_args(tests), timeout=1800, check=False)
        else:
            p = run(pytest_args(tests), cwd=repo, capture_output=True, text=True, timeout=1800)
    except subprocess.TimeoutExpired:
        return False, "pytest timed out after 1800 s"
    if guest:
        stdout, stderr = (part.decode("utf-8", errors="replace") for part in (p.stdout, p.stderr))
    else:
        stdout, stderr = p.stdout or "", p.stderr or ""
    tail = [ln.strip() for ln in (stdout.strip() or stderr).splitlines() if ln.strip()]
    detail = f"pytest exit {p.returncode}: {tail[-1] if tail else 'no output'}"
    if p.returncode:
        return False, detail
    if not re.search(r"\b\d+ passed\b", stdout + "\n" + stderr):
        return False, detail + " (no test passed: an empty or all-skipped suite is not a pass)"
    return True, detail


def baseline_text(rundir: Path, name: str) -> str:
    path = rundir / "baseline" / name
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""


def check_one(rundir: Path, repo: Path, check: dict, *, guest=None) -> tuple[bool, str]:
    def read(name: str) -> str:
        if guest:
            return guest.read_file(name)
        path = repo / name
        return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""

    kind = check["kind"]
    if kind == "pytest":
        return pytest_check(repo, check["tests"], guest=guest)
    if kind in ("unchanged", "changed"):
        wrong = []
        for name in check["files"]:
            was, now = baseline_text(rundir, name), read(name)
            same = bool(was) == bool(now) and was == now
            if (kind == "unchanged") != same:
                wrong.append(name)
        return not wrong, (f"unchanged: {', '.join(check['files'])}" if not wrong
                           else f"{kind} failed for {', '.join(wrong)}")
    name = check["file"]
    text = read(name)
    if not text:
        return False, f"{name} is missing"
    if kind == "file_contains":
        missing = [s for s in check["all"] if s.lower() not in text.lower()]
        return not missing, (f"{name} has every expected phrase" if not missing
                             else f"{name} is missing {missing}")
    if kind == "file_matches":
        missing = [rx for rx in check["regex"] if not re.search(rx, text, re.I | re.M)]
        return not missing, (f"{name} matches every pattern" if not missing
                             else f"{name} does not match {missing}")
    if kind == "url_hosts":
        hosts = [h.lower() for h in check["hosts"]]
        found = []
        for url in URL.findall(text):
            host = url_host(url)
            if any(host == h or host.endswith("." + h) for h in hosts):
                found.append(host)
        return len(found) >= check["min"], (f"{name} cites {len(found)} official URL(s): {found}"
                                            if len(found) >= check["min"]
                                            else f"{name} cites {len(found)} official URL(s), needs {check['min']}")
    if kind == "lines":
        before = Counter(ln.strip() for ln in baseline_text(rundir, name).splitlines())
        after = Counter(ln.strip() for ln in text.splitlines())
        added, removed = after - before, before - after
        want_add = Counter(ln.strip() for ln in check["add"])
        want_remove = Counter(ln.strip() for ln in check["remove"])
        ok = added == want_add and removed == want_remove
        return ok, (f"{name}: added {list(added.elements())}, removed {list(removed.elements())}"
                    if ok else f"{name}: added {list(added.elements())} (wanted {list(want_add.elements())}), "
                               f"removed {list(removed.elements())} (wanted {list(want_remove.elements())})")
    return False, f"unknown check {kind}"


def evaluate(case: dict, rundir: Path, adjudication: dict | None = None) -> dict:
    """One run: its status, every check, the first relevant call and what it cost."""
    run = read_json(rundir / "run.json")
    repo = Path(run["repo"])
    meta_file = rundir / "meta.json"
    meta = read_json(meta_file) if meta_file.is_file() else {}
    result = {"case": case["id"], "name": case["name"], "variant": run["variant"], "workflow": case["workflow"],
              "capability": case["capability"], "status": "invalid", "reason": "", "checks": [],
              "first_call_s": None, "first_call": None, "run_status": meta.get("status"),
              "cost_usd": meta.get("cost_usd"), "tool_calls": int(meta.get("tool_calls") or 0),
              "cost_basis": meta.get("cost_basis"),
              "output_tokens": int(meta.get("output_tokens") or 0), "elapsed_s": meta.get("elapsed_s"),
              "session": meta.get("session"), "provider": meta.get("provider") or "",
              "rubric": case.get("rubric", "")}
    cost = result["cost_usd"]
    if (meta.get("cost_known") is False or isinstance(cost, bool) or not isinstance(cost, (int, float))
            or not math.isfinite(cost) or cost < 0):
        result["cost_usd"] = None
    result["first_call_s"], result["first_call"] = first_relevant_call(rundir / "events.jsonl", case["capability"])
    if not meta:
        result["reason"] = "no meta.json: the run never finished"
        return result
    if meta.get("status") is None or meta.get("status") in INVALID_STATUS:
        result["reason"] = f"run status {meta.get('status')!r}: rerun the pair"
        return result
    broken = failed_capability(rundir / "events.jsonl", case["capability"])
    if broken:
        result["reason"] = broken + ": rerun the pair"
        return result
    guest = None
    if "guest" in run:
        from vm_bridge import Guest

        guest = Guest(**run["guest"])
    try:
        for check in case["checks"]:
            ok, detail = check_one(rundir, repo, check, guest=guest)
            result["checks"].append({"kind": check["kind"], "ok": ok, "detail": detail})
    except RuntimeError as exc:
        if not guest:
            raise
        result["reason"] = f"guest grader could not read or run the fixture: {exc}"
        return result
    failed = [c for c in result["checks"] if not c["ok"]]
    if meta.get("status") == "stopped_max_cost":
        result["status"], result["reason"] = "fail", "hit the per-run cost cap"
    elif failed:
        result["status"], result["reason"] = "fail", "; ".join(c["detail"] for c in failed)
    else:
        result["status"], result["reason"] = "pass", "every check passes"
    if case["capability"] != "none" and result["first_call"] is None:
        if result["status"] == "pass":                     # reaching the capability is part of the task
            result["status"], result["reason"] = "fail", "the capability was never used"
        else:
            result["reason"] += " (the capability was never used)"
    if case.get("rubric") and meta.get("status") != "stopped_max_cost":
        if adjudication is None:
            result["reason"] = "human rubric adjudication required; automated checks: " + result["reason"]
            result["status"] = "pending"
        elif result["status"] == "pass" or adjudication["verdict"] == "fail":
            result["status"] = adjudication["verdict"]
            result["reason"] = "human adjudication: " + adjudication["note"]
    return result


def summarise(results: list[dict]) -> dict:
    """Per workflow and variant: how many runs, how they ended, what they cost, when the capability was reached."""
    agg: dict = {}
    for r in results:
        s = agg.setdefault(r["workflow"], {}).setdefault(
            r["variant"], {"runs": 0, "pass": 0, "fail": 0, "invalid": 0, "pending": 0,
                           "cost": 0.0, "calls": []})
        s["runs"] += 1
        s[r["status"]] += 1
        if r["status"] != "invalid":
            if r["cost_usd"] is None:
                s["cost"] = None
            elif s["cost"] is not None:
                s["cost"] += r["cost_usd"]
        if r["first_call_s"] is not None:
            s["calls"].append(r["first_call_s"])
    for workflow in agg:
        for s in agg[workflow].values():
            s["cost_per_pass"] = (s["cost"] / s["pass"]) if s["pass"] and s["cost"] is not None else None
            s["first_call_median"] = statistics.median(s["calls"]) if s["calls"] else None
    return agg


def cost_per_pass(agg: dict, variant: str):
    if any(s["cost"] is None for w in agg for v, s in agg[w].items() if v == variant):
        return None
    cost = sum(s["cost"] for w in agg for v, s in agg[w].items() if v == variant)
    passes = sum(s["pass"] for w in agg for v, s in agg[w].items() if v == variant)
    return (cost / passes) if passes else None


def decide(agg: dict, results: list[dict], caps: dict, expected: set[str] | None = None) -> dict:
    """The decision table the pilot was built for, applied to what the runs actually show."""
    findings, disagreements, pairs = [], [], {}
    for r in results:
        pairs.setdefault(r["case"], {})[r["variant"]] = r
    for case_id, pair in sorted(pairs.items()):
        a, b = pair.get("A"), pair.get("B")
        if a and b and all(r["status"] in ("pass", "fail") for r in (a, b)) and a["status"] != b["status"]:
            disagreements.append(case_id)
    recovery = {}
    for workflow in sorted(agg):
        a, b = agg[workflow].get("A"), agg[workflow].get("B")
        if not (a and b):
            continue
        # Only a workflow where both variants finished every run is evidence: an invalid run proves nothing.
        if caps.get(workflow, "none") != "none" and not (a["invalid"] or b["invalid"]
                                                           or a["pending"] or b["pending"]):
            recovery[workflow] = b["pass"] - a["pass"]
        findings.append(f"{workflow}: A {a['pass']}/{a['runs']} pass, B {b['pass']}/{b['runs']} pass; "
                        f"first relevant call {seconds(a['first_call_median'])} against "
                        f"{seconds(b['first_call_median'])}")
    a_cpp, b_cpp = cost_per_pass(agg, "A"), cost_per_pass(agg, "B")
    findings.append(f"cost per successful task: A {money(a_cpp)}, B {money(b_cpp)}")
    recovered = [w for w, delta in recovery.items() if delta >= 2]
    stuck = [r for r in results if caps.get(r["workflow"], "none") != "none"
             and r["first_call"] is not None and r["status"] == "fail"]
    if stuck:
        findings.append(f"{len(stuck)} runs reached the capability and still failed: "
                        + ", ".join(f"{r['case']}-{r['variant']}" for r in stuck))
    costliest = sorted((r for r in results if r["status"] != "invalid" and r["cost_usd"] is not None),
                       key=lambda r: -r["cost_usd"])[:3]
    if costliest:
        findings.append("costliest valid runs: " + ", ".join(
            f"{r['case']}-{r['variant']} {money(r['cost_usd'])} ({r['output_tokens']} output tokens)"
            for r in costliest))
        total = sum(r["cost_usd"] for r in results if r["status"] != "invalid" and r["cost_usd"] is not None)
        if total and costliest[0]["cost_usd"] > 0.5 * total:
            findings.append("one run is more than half the spend: test the existing output cap separately")
    if disagreements:
        findings.append("the pairs that disagree and deserve a rerun: " + ", ".join(disagreements))
    # A recommendation requires exactly one measured A and B for every intended case and known comparable costs.
    intended = expected if expected is not None else set(pairs)
    complete = (bool(intended) and len(results) == 2 * len(intended) and set(pairs) == intended
                and all(set(pair) == {"A", "B"} and all(r["status"] in ("pass", "fail")
                        for r in pair.values()) for pair in pairs.values()))
    measured = complete and a_cpp is not None and b_cpp is not None and a_cpp > 0
    if not measured:
        recommendation = "not measured: complete all intended pairs and adjudications with known comparative cost"
    elif recovered and b_cpp <= 1.5 * a_cpp:
        recommendation = (f"keep the hint: it recovers {', '.join(recovered)} at {money(b_cpp)} per successful "
                          f"task against {money(a_cpp)} for the stock prompt")
    elif recovered and a_cpp and b_cpp:
        recommendation = (f"the hint recovers {', '.join(recovered)} but costs {b_cpp / a_cpp:.1f}x per successful "
                          f"task: rerun the pairs that disagree before deciding")
    else:
        recommendation = "keep stock: no workflow shows the hint recovering two or more cases"
    if measured and len(stuck) >= 2 and not recovered:
        recommendation += ("; the model already reaches the capability, so test one direct tool in a new "
                           "paired comparison")
    return {"findings": findings, "disagreements": disagreements, "recovery": recovery,
            "recommendation": recommendation, "cost_per_pass": {"A": a_cpp, "B": b_cpp}}


def notion_rows(results: list[dict]) -> dict:
    """One row per case, in the shape of the Notion database's A outcome and B outcome properties."""
    rows: dict = {}
    for r in results:
        rows.setdefault(r["case"], {"name": r["name"]})[r["variant"]] = {
            "outcome": OUTCOME[r["status"]], "cost_usd": (round(r["cost_usd"], 4)
                                                            if r["cost_usd"] is not None else None),
            "cost_basis": r.get("cost_basis"),
            "first_relevant_call": "-" if r["first_call_s"] is None else seconds(r["first_call_s"]),
            "tool_calls": r["tool_calls"], "nudges": "", "note": r["reason"][:300],
            "expected": r.get("rubric", ""),
            "trace": r.get("session") or r.get("rundir", "")}
    return rows


def table(agg: dict) -> str:
    lines = ["| workflow | variant | runs | pass | fail | invalid | pending | cost | cost / pass | first call (median) |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for workflow in sorted(agg):
        for variant in ("A", "B"):
            s = agg[workflow].get(variant)
            if not s:
                continue
            call = seconds(s["first_call_median"]) if s["first_call_median"] is not None else "-"
            lines.append(f"| {workflow} | {variant} | {s['runs']} | {s['pass']} | {s['fail']} | {s['invalid']} | "
                         f"{s['pending']} | "
                         f"{money(s['cost'])} | {money(s['cost_per_pass'])} | {call} |")
    return "\n".join(lines)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    p.add_argument("root", help="a pilot run root, e.g. pilot/runs/20261204-120000")
    p.add_argument("--out", help="where to write results.json (default: the run root)")
    p.add_argument("--quiet", action="store_true", help="print the table only, not every run")
    p.add_argument("--adjudications", help="offline JSON: case IDs -> variants -> {verdict: pass|fail, note: text}")
    args = p.parse_args(argv)
    root = Path(args.root)
    data = read_json(CASES)
    cases = {c["id"]: c for c in data["cases"]}
    try:
        adjudications = read_json(Path(args.adjudications)) if args.adjudications else {}
    except (OSError, ValueError) as exc:
        p.error(f"could not read adjudications: {exc}")
    if not isinstance(adjudications, dict):
        p.error("adjudications must map case IDs to variants")
    for case_id, variants in adjudications.items():
        if case_id not in cases or not cases[case_id].get("rubric") or not isinstance(variants, dict):
            p.error(f"invalid adjudication case: {case_id}")
        for variant, entry in variants.items():
            if (variant not in ("A", "B") or not isinstance(entry, dict)
                    or entry.get("verdict") not in ("pass", "fail")
                    or not isinstance(entry.get("note"), str) or not entry["note"].strip()):
                p.error(f"invalid adjudication: {case_id}-{variant}")
    caps = {w: spec.get("capability", "none") for w, spec in data["workflows"].items()}
    results = []
    for rundir in sorted(d for d in root.glob("*") if d.is_dir()):
        if not (rundir / "run.json").is_file():
            continue
        case = cases.get(read_json(rundir / "run.json")["case"])
        if case is None:
            continue
        variant = read_json(rundir / "run.json")["variant"]
        row = evaluate(case, rundir, adjudications.get(case["id"], {}).get(variant))
        row["rundir"] = str(rundir)
        results.append(row)
    agg = summarise(results)
    verdict = decide(agg, results, caps, set(cases))
    out = Path(args.out) if args.out else root
    write_json(out / "results.json", {"results": results, "summary": agg})
    write_json(out / "notion.json", {"rows": notion_rows(results)})
    write_json(out / "decision.json", verdict)
    print(f"{len(results)} runs scored from {root}")
    if any(r["cost_basis"] == "api_equivalent_estimate" for r in results):
        print("ChatGPT-plan costs are API-equivalent estimates, not charges or units of plan allowance.")
    print(table(agg))
    print()
    for line in verdict["findings"]:
        print("- " + line)
    print()
    print("Recommendation: " + verdict["recommendation"])
    if not args.quiet:
        print()
        for r in results:
            print(f"  {r['case']}-{r['variant']} {r['status']}: {r['reason']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
