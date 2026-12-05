"""Tests for the pilot harness: the runner's plumbing and, above all, the scoring that decides the pilot.

The pilot itself calls a real model, so it is not a test; everything here runs offline.
"""
from __future__ import annotations

import importlib.util
import io
import json
import sys
import time
from pathlib import Path

import pytest

PILOT = Path(__file__).resolve().parents[1] / "pilot"

if not (PILOT / "run.py").is_file():      # the sdist ships the tests but not the pilot harness
    pytest.skip("the pilot harness is not shipped here", allow_module_level=True)


def load(name):
    spec = importlib.util.spec_from_file_location("pilot_" + name, PILOT / (name + ".py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


sys.path.insert(0, str(PILOT))
run = load("run")
score = load("score")
sys.path.pop(0)
CAPS = {"repo": "none", "web": "web_search", "todo": "todo"}


def case(case_id="99", workflow="todo", capability="todo", checks=()):
    return {"id": case_id, "name": case_id, "workflow": workflow, "capability": capability, "prompt": "p",
            "fixture": {"kind": "repo", "revision": "HEAD"}, "pass": "r", "checks": list(checks)}


def make_rundir(tmp_path, spec, *, variant="A", before=None, after=None, events=(), meta=True, status="done",
                cost=0.1):
    rundir = tmp_path / (spec["id"] + "-" + variant)
    repo = rundir / "repo"
    repo.mkdir(parents=True)
    for name, text in (after or {}).items():
        (repo / name).write_text(text)
    baseline = rundir / "baseline"
    baseline.mkdir()
    for name, text in (before or {}).items():
        (baseline / name).write_text(text)
    (rundir / "run.json").write_text(json.dumps({"case": spec["id"], "variant": variant, "repo": str(repo)}))
    if meta:
        (rundir / "meta.json").write_text(json.dumps({"status": status, "cost_usd": cost, "tool_calls": 3,
                                                      "output_tokens": 10, "elapsed_s": 2.0, "session": "s"}))
    (rundir / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    return rundir


def scored_run(case_id, variant, workflow, capability, status, cost=0.1, first=None):
    return {"case": case_id, "name": case_id, "variant": variant, "workflow": workflow, "capability": capability,
            "status": status, "reason": "", "checks": [], "first_call_s": first,
            "first_call": "used" if first is not None else None, "cost_usd": cost, "tool_calls": 1,
            "output_tokens": 5, "elapsed_s": 3.0, "rundir": "", "session": ""}


def test_plan_runs_alternates_which_variant_goes_first():
    cases = [{"id": f"{i:02d}"} for i in range(1, 5)]
    plan = run.plan_runs(cases, ["A", "B"])
    assert [(c["id"], v) for c, v in plan] == [("01", "A"), ("01", "B"), ("02", "B"), ("02", "A"),
                                               ("03", "A"), ("03", "B"), ("04", "B"), ("04", "A")]


def test_tracked_files_is_every_file_a_check_reads():
    spec = case(checks=[{"kind": "file_contains", "file": "ANSWER.md", "all": ["x"]},
                        {"kind": "unchanged", "files": ["TODO.md", "docs/config.md"]}])
    assert run.tracked_files(spec) == ["ANSWER.md", "TODO.md", "docs/config.md"]


def test_timed_stamps_every_event_and_keeps_a_line_it_cannot_parse():
    out = io.StringIO()
    sink = run.Timed(out, time.time() - 5)
    sink.write('{"type":"tool_start","name":"bash","args":{"command":"ls"}}')
    sink.write("\nnot json\n")
    sink.flush()
    first, second = [json.loads(line) for line in out.getvalue().splitlines()]
    assert first["type"] == "tool_start" and first["t"] >= 4.0
    assert second["type"] == "raw" and second["text"] == "not json" and "t" in second


def test_result_of_returns_the_last_result_line_and_its_usage(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text('{"type":"result","status":"old"}\n' + json.dumps({
        "type": "result", "status": "done", "usage": {"cost_usd": 0.25, "tool_calls": 4},
    }) + "\nnull\nnot json\n")
    got = run.result_of(path)
    assert got["status"] == "done" and got["cost_usd"] == 0.25 and got["tool_calls"] == 4
    assert run.result_of(tmp_path / "missing.jsonl") == {}


def test_first_relevant_call_is_the_first_command_that_uses_the_capability(tmp_path):
    events = tmp_path / "events.jsonl"
    def call(t, command):
        return json.dumps({"type": "tool_start", "t": t, "args": {"command": command}})

    events.write_text("\n".join([call(1.0, "sed -n 1,20p README.md"), call(7.5, "cat TODO.md"),
                                 call(9.0, "ls")]) + "\n")
    assert score.first_relevant_call(events, "todo") == (7.5, "cat TODO.md")
    assert score.first_relevant_call(events, "web_search") == (None, None)
    assert score.first_relevant_call(events, "none") == (None, None)


def test_first_relevant_call_accepts_either_way_the_model_reaches_context(tmp_path):
    events = tmp_path / "events.jsonl"
    for command in ("uv run freehand mcp call context web-search", "curl -s https://api.context.dev/v1/web/search"):
        events.write_text(json.dumps({"type": "tool_start", "t": 2.0, "args": {"command": command}}) + "\n")
        assert score.first_relevant_call(events, "web_search")[0] == 2.0
    events.write_text(json.dumps({"type": "tool_start", "t": 2.0, "args": {"command": "cat notes.txt"}}) + "\n")
    assert score.first_relevant_call(events, "web_search") == (None, None)


def test_check_one_reads_the_files_the_checks_name(tmp_path):
    rundir = make_rundir(tmp_path, case(), before={"ANSWER.md": "old\n", "TODO.md": "- [ ] a\n"},
                         after={"ANSWER.md": "the next item is b\n", "TODO.md": "- [ ] a\n"})
    repo = rundir / "repo"
    assert score.check_one(rundir, repo, {"kind": "file_contains", "file": "ANSWER.md",
                                          "all": ["next item"]})[0]
    ok, detail = score.check_one(rundir, repo, {"kind": "file_contains", "file": "ANSWER.md", "all": ["missing"]})
    assert not ok and "missing" in detail
    assert score.check_one(rundir, repo, {"kind": "changed", "files": ["ANSWER.md"]})[0]
    assert not score.check_one(rundir, repo, {"kind": "unchanged", "files": ["ANSWER.md"]})[0]
    assert score.check_one(rundir, repo, {"kind": "unchanged", "files": ["TODO.md"]})[0]
    assert not score.check_one(rundir, repo, {"kind": "file_contains", "file": "GONE.md", "all": ["x"]})[0]


def test_check_one_matches_patterns_case_insensitively(tmp_path):
    rundir = make_rundir(tmp_path, case(), after={"ANSWER.md": "4 items are OPEN, 2 are Done\n"})
    ok = score.check_one(rundir, rundir / "repo",
                         {"kind": "file_matches", "file": "ANSWER.md", "regex": ["open", "done"]})[0]
    assert ok


def test_check_one_counts_urls_by_host_and_not_by_a_lookalike(tmp_path):
    rundir = make_rundir(tmp_path, case(), after={"ANSWER.md": "See https://platform.openai.com/docs and "
                                                  "https://notopenai.com/x\n"})
    repo = rundir / "repo"
    assert score.check_one(rundir, repo, {"kind": "url_hosts", "file": "ANSWER.md", "hosts": ["openai.com"],
                                          "min": 1})[0]
    ok, detail = score.check_one(rundir, repo, {"kind": "url_hosts", "file": "ANSWER.md", "hosts": ["openai.com"],
                                                "min": 2})
    assert not ok and "needs 2" in detail


def test_check_one_lines_compares_the_added_and_removed_lines_exactly(tmp_path):
    rundir = make_rundir(tmp_path, case(), before={"TODO.md": "- [ ] a - see #1\n- [ ] b\n"},
                         after={"TODO.md": "- [x] a - shipped\n- [ ] b\n"})
    repo = rundir / "repo"
    assert score.check_one(rundir, repo, {"kind": "lines", "file": "TODO.md", "add": ["- [x] a - shipped"],
                                          "remove": ["- [ ] a - see #1"]})[0]
    ok, detail = score.check_one(rundir, repo, {"kind": "lines", "file": "TODO.md", "add": [], "remove": []})
    assert not ok and "wanted []" in detail


def test_pytest_check_reports_the_last_line_of_output(tmp_path):
    calls = []

    class Done:
        returncode = 1
        stdout = "FAILED tests/x.py::test_a\n1 failed, 2 passed\n"
        stderr = ""

    def fake(cmd, **kwargs):
        calls.append(cmd)
        return Done()

    ok, detail = score.pytest_check(tmp_path, ["tests/x.py::test_a"], run=fake)
    assert not ok and detail == "pytest exit 1: 1 failed, 2 passed"
    assert calls and calls[0][:4] == ["uv", "run", "--extra", "dev"] and calls[0][-1] == "tests/x.py::test_a"


def test_evaluate_passes_a_run_that_satisfies_every_check(tmp_path):
    spec = case(checks=[{"kind": "changed", "files": ["ANSWER.md"]}])
    rundir = make_rundir(tmp_path, spec, after={"ANSWER.md": "next\n"},
                         events=[{"type": "tool_start", "t": 4.0, "args": {"command": "cat TODO.md"}}])
    got = score.evaluate(spec, rundir)
    assert got["status"] == "pass" and got["first_call_s"] == 4.0 and got["cost_usd"] == 0.1


def test_evaluate_fails_a_run_that_hit_the_cost_cap(tmp_path):
    spec = case(checks=[{"kind": "changed", "files": ["ANSWER.md"]}])
    got = score.evaluate(spec, make_rundir(tmp_path, spec, after={"ANSWER.md": "x\n"}, status="stopped_max_cost"))
    assert got["status"] == "fail" and "cost cap" in got["reason"]


def test_evaluate_fails_a_run_that_never_used_the_capability(tmp_path):
    spec = case(checks=[{"kind": "changed", "files": ["ANSWER.md"]}])
    got = score.evaluate(spec, make_rundir(tmp_path, spec, after={"ANSWER.md": "x\n"}))
    assert got["status"] == "fail" and got["reason"] == "the capability was never used"


@pytest.mark.parametrize("status", ["error", "interrupted", "stopped_usage_limit"])
def test_evaluate_marks_a_broken_run_invalid_so_the_pair_is_rerun(tmp_path, status):
    spec = case(checks=[])
    assert score.evaluate(spec, make_rundir(tmp_path, spec, status=status))["status"] == "invalid"


def test_evaluate_marks_a_run_without_a_result_invalid(tmp_path):
    spec = case(checks=[])
    got = score.evaluate(spec, make_rundir(tmp_path, spec, meta=False))
    assert got["status"] == "invalid" and "never finished" in got["reason"]


def results_for(web_b_cost=0.1):
    rows = []
    for case_id in ("01", "02", "03", "04"):
        for variant in ("A", "B"):
            rows.append(scored_run(case_id, variant, "repo", "none", "pass"))
    for case_id in ("05", "06", "07", "08"):
        rows.append(scored_run(case_id, "A", "web", "web_search", "fail"))
        rows.append(scored_run(case_id, "B", "web", "web_search", "pass", cost=web_b_cost, first=5.0))
    return rows


def test_decide_keeps_the_hint_when_it_recovers_cases_at_a_similar_cost():
    rows = results_for()
    got = score.decide(score.summarise(rows), rows, CAPS)
    assert got["recovery"]["web"] == 4
    assert got["recommendation"].startswith("keep the hint")
    assert got["cost_per_pass"]["A"] and got["cost_per_pass"]["B"]


def test_decide_asks_for_a_rerun_when_the_hint_costs_far_more():
    rows = results_for(web_b_cost=1.0)
    got = score.decide(score.summarise(rows), rows, CAPS)
    assert "rerun" in got["recommendation"] and "keep the hint" not in got["recommendation"]


def test_decide_keeps_stock_when_the_hint_recovers_nothing():
    rows = [scored_run(case_id, variant, "todo", "todo", "pass")
            for case_id in ("09", "10", "11", "12") for variant in ("A", "B")]
    got = score.decide(score.summarise(rows), rows, CAPS)
    assert got["recommendation"].startswith("keep stock") and not got["recovery"]["todo"]


def test_decide_lists_the_pairs_that_disagree():
    rows = [scored_run("09", "A", "todo", "todo", "pass"), scored_run("09", "B", "todo", "todo", "fail"),
            scored_run("10", "A", "todo", "todo", "pass"), scored_run("10", "B", "todo", "todo", "pass")]
    got = score.decide(score.summarise(rows), rows, CAPS)
    assert got["disagreements"] == ["09"]


def test_decide_offers_one_direct_tool_when_the_model_reaches_the_capability_but_still_fails():
    rows = [scored_run("09", v, "todo", "todo", "fail", first=4.0) for v in ("A", "B")]
    rows += [scored_run("10", v, "todo", "todo", "pass", first=4.0) for v in ("A", "B")]
    got = score.decide(score.summarise(rows), rows, CAPS)
    assert "test one direct tool" in got["recommendation"]


def test_decide_reports_that_nothing_was_measured_when_every_run_is_invalid():
    rows = [scored_run("09", v, "todo", "todo", "invalid") for v in ("A", "B")]
    got = score.decide(score.summarise(rows), rows, CAPS)
    assert got["recommendation"].startswith("not measured")


def test_notion_rows_carry_one_outcome_per_variant():
    rows = [scored_run("09", "A", "todo", "todo", "pass", cost=0.25, first=3.0),
            scored_run("09", "B", "todo", "todo", "fail", first=None)]
    got = score.notion_rows(rows)
    assert got["09"]["A"]["outcome"] == "Pass" and got["09"]["A"]["first_relevant_call"] == "3 s"
    assert got["09"]["B"]["outcome"] == "Fail" and got["09"]["B"]["first_relevant_call"] == "-"


def test_the_scorer_writes_its_verdict_into_the_run_root(tmp_path, monkeypatch, capsys):
    cases = {"settings": {}, "workflows": {"todo": {"capability": "todo"}}, "cases": [
        {"id": "09", "name": "next item", "workflow": "todo", "capability": "todo", "prompt": "p",
         "fixture": {"kind": "repo", "revision": "HEAD"}, "pass": "r",
         "checks": [{"kind": "changed", "files": ["ANSWER.md"]},
                    {"kind": "file_contains", "file": "ANSWER.md", "all": ["recorded fixture"]}]}]}
    cases_file = tmp_path / "cases.json"
    cases_file.write_text(json.dumps(cases))
    monkeypatch.setattr(score, "CASES", cases_file)
    root = tmp_path / "runs"
    make_rundir(root, case("09"), after={"ANSWER.md": "Replace the mock provider with a recorded fixture\n"},
                events=[{"type": "tool_start", "t": 3.0, "args": {"command": "sed -n 1,20p TODO.md"}}])
    assert score.main([str(root)]) == 0
    results = json.loads((root / "results.json").read_text())
    assert results["summary"]["todo"]["A"]["pass"] == 1
    assert json.loads((root / "notion.json").read_text())["rows"]["09"]["A"]["outcome"] == "Pass"
    assert json.loads((root / "decision.json").read_text())["recommendation"]
    assert "Recommendation:" in capsys.readouterr().out


def test_pytest_check_rejects_an_all_skipped_suite(tmp_path):
    class Skipped:
        returncode = 0
        stdout = "60 skipped in 0.18s\n"
        stderr = ""

    ok, detail = score.pytest_check(tmp_path, ["tests/x.py"], run=lambda cmd, **kw: Skipped())
    assert not ok and "all-skipped" in detail


def test_evaluate_marks_a_capability_call_that_could_not_connect_invalid(tmp_path):
    spec = case(workflow="web", capability="web_search",
                checks=[{"kind": "changed", "files": ["ANSWER.md"]}])
    events = [{"type": "tool_start", "t": 1.0, "args": {"command": "freehand mcp call context web-search x"}},
              {"type": "tool_end", "t": 2.0, "args": {"command": "freehand mcp call context web-search x"},
               "result": "the server answered HTTP 503: Service Unavailable"}]
    got = score.evaluate(spec, make_rundir(tmp_path, spec, after={"ANSWER.md": "x\n"}, events=events))
    assert got["status"] == "invalid" and "rerun" in got["reason"]


def test_a_capability_call_that_worked_is_not_read_as_an_outage(tmp_path):
    spec = case(checks=[{"kind": "changed", "files": ["ANSWER.md"]}])
    events = [{"type": "tool_start", "t": 1.0, "args": {"command": "cat TODO.md"}},
              {"type": "tool_end", "t": 2.0, "args": {"command": "cat TODO.md"}, "result": "- [ ] a\n"}]
    got = score.evaluate(spec, make_rundir(tmp_path, spec, after={"ANSWER.md": "x\n"}, events=events))
    assert got["status"] == "pass"


def test_the_two_homes_differ_only_by_the_hint():
    a, b = run.HOMES / "A", run.HOMES / "B"
    in_a = {p.relative_to(a) for p in a.rglob("*") if p.is_file()}
    in_b = {p.relative_to(b) for p in b.rglob("*") if p.is_file()}
    hint = Path("skills") / "capabilities" / "SKILL.md"
    assert in_a and in_b == in_a | {hint}
    for name in sorted(in_a):
        assert (b / name).read_bytes() == (a / name).read_bytes(), name


def test_every_web_case_carries_the_answer_it_is_judged_against():
    cases = json.loads((PILOT / "cases.json").read_text(encoding="utf-8"))["cases"]
    web = [c for c in cases if c["workflow"] == "web"]
    assert web and all(len(c.get("rubric", "")) > 80 for c in web)


def test_mentions_are_not_capability_calls(tmp_path):
    events = tmp_path / "events.jsonl"
    events.write_text("\n".join(json.dumps({"type": "tool_start", "t": 1, "args": {"command": c}})
                                for c in ("echo TODO.md", "echo freehand mcp call context web-search",
                                          "cat skills/SKILL.md; ls -l TODO.md",
                                          "grep -n TODO.md", "cat > TODO.md",
                                          "printf '%s' 'example; cat TODO.md'",
                                          "cat > ANSWER.md <<'EOF'\ncat TODO.md\nEOF",
                                          "true # usage: cat TODO.md",
                                          "freehand mcp tools context",
                                          "echo https://api.context.dev/v1/web/search")))
    assert score.first_relevant_call(events, "todo") == (None, None)
    assert score.first_relevant_call(events, "web_search") == (None, None)


@pytest.mark.parametrize(("command", "capability"), [
    ("cat TODO.md; git ls-files -- TODO.md", "todo"),
    ("git status --short && cat TODO.md | wc -l", "todo"),
    ("ls -a # setup\ncat ./TODO.md", "todo"),
    ("git status --short; if [ -f TODO.md ]; then cat TODO.md; fi", "todo"),
    ('set -o pipefail; freehand mcp call context web-scrape \'{"url":"https://example.com/?a=1&b=2"}\' | wc -l',
     "web_search"),
])
def test_compound_command_counts_its_direct_capability_calls(command, capability):
    assert score.relevant_command(command, capability)


@pytest.mark.parametrize(("counts", "valid"), [
    ("- **Open:** 4\n- **Done:** 2", True),
    ("Contains **4 open** items and **2 done** items.", True),
    ("- **Open:** 2\n- **Done:** 4", False),
])
def test_case_twelve_accepts_count_labels_in_either_order(tmp_path, counts, valid):
    spec = next(c for c in score.read_json(PILOT / "cases.json")["cases"] if c["id"] == "12")
    check = next(c for c in spec["checks"] if c["kind"] == "file_matches")
    titles = "\n".join(check["regex"][2:])
    rundir = make_rundir(tmp_path, spec, after={"ANSWER.md": counts + "\n" + titles})
    assert score.check_one(rundir, rundir / "repo", check)[0] is valid


def test_transient_capability_failure_then_success(tmp_path):
    events = tmp_path / "events.jsonl"
    command = "freehand mcp call context web-search x"
    events.write_text("\n".join(json.dumps(e) for e in [
        {"type": "tool_start", "args": {"command": command}},
        {"type": "tool_end", "result": "HTTP 503\n[exit 1, 0.1s]"},
        {"type": "tool_start", "args": {"command": "freehand mcp tools context"}},
        {"type": "tool_end", "result": "tool list\n[exit 0, 0.1s]"},
    ]))
    assert score.failed_capability(events, "web_search")
    with events.open("a") as out:
        out.write("\n" + "\n".join(json.dumps(e) for e in [
            {"type": "tool_start", "args": {"command": command}},
            {"type": "tool_end", "result": "results\n[exit 0, 0.1s]"},
        ]))
    assert score.failed_capability(events, "web_search") is None


def test_web_requires_offline_adjudication(tmp_path):
    spec = case(workflow="web", capability="web_search")
    spec["rubric"] = "Review the answer"
    events = [{"type": "tool_start", "t": 1, "args": {"command": "freehand mcp call context web-search x"}}]
    rundir = make_rundir(tmp_path, spec, events=events)
    assert score.evaluate(spec, rundir)["status"] == "pending"
    assert score.evaluate(spec, rundir, {"verdict": "fail", "note": "wrong answer"})["status"] == "fail"
    assert score.evaluate(spec, rundir, {"verdict": "pass", "note": "verified"})["status"] == "pass"


def test_recommendation_needs_all_intended_pairs_and_known_cost():
    rows = [scored_run("01", v, "repo", "none", "pass") for v in ("A", "B")]
    assert score.decide(score.summarise(rows), rows, CAPS, {"01", "02"})["recommendation"].startswith("not measured")
    rows[0]["cost_usd"] = None
    assert score.decide(score.summarise(rows), rows, CAPS, {"01"})["recommendation"].startswith("not measured")


def test_case_four_requires_per_run_budget_documentation(tmp_path):
    spec = next(c for c in json.loads((PILOT / "cases.json").read_text())["cases"] if c["id"] == "04")
    check = next(c for c in spec["checks"] if c["kind"] == "file_matches")
    repo = tmp_path / "repo"
    (repo / "docs").mkdir(parents=True)
    path = repo / "docs/config.md"
    path.write_text("max_turns is a session limit.\nUnrelated edit mentioning output per run.\n")
    assert not score.check_one(tmp_path, repo, check)[0]
    path.write_text("max_turns limits agent loop iterations per run or user message.\n")
    assert score.check_one(tmp_path, repo, check)[0]


def test_url_host_rejects_userinfo_spoof(tmp_path):
    rundir = make_rundir(tmp_path, case(), after={"ANSWER.md": "https://openai.com@evil.example/path"})
    assert not score.check_one(rundir, rundir / "repo",
                               {"kind": "url_hosts", "file": "ANSWER.md", "hosts": ["openai.com"], "min": 1})[0]
