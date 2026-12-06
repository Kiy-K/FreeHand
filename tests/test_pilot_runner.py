"""Offline safety tests for pilot runner operations."""
import importlib.util
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from fakes import FakeResponses, call, say


PILOT = Path(__file__).resolve().parents[1] / "pilot"
if not (PILOT / "run.py").is_file():
    pytest.skip("the pilot harness is not shipped here", allow_module_level=True)

spec = importlib.util.spec_from_file_location("pilot_runner_safety", PILOT / "run.py")
run = importlib.util.module_from_spec(spec)
sys.path.insert(0, str(PILOT))
spec.loader.exec_module(run)
sys.path.pop(0)


@pytest.mark.parametrize("stamp", ["../outside", "/tmp/outside", ".", "20260101-000000/.."])
def test_clean_rejects_escaping_stamps(tmp_path, monkeypatch, stamp):
    monkeypatch.setattr(run, "WORK", tmp_path / "work")
    outside = tmp_path / "outside"
    outside.mkdir()
    assert run.clean(stamp) == 2
    assert outside.exists()


def test_clean_only_owned_stamps(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "WORK", tmp_path)
    owned = tmp_path / "20260101-000000"
    owned.mkdir()
    (owned / ".freehand-pilot-work").touch()
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    assert run.clean(None) == 0
    assert not owned.exists()
    assert unrelated.exists()


def test_clean_refuses_symlink(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(run, "WORK", work)
    outside = tmp_path / "outside"
    outside.mkdir()
    (work / "20260101-000000").symlink_to(outside, target_is_directory=True)
    assert run.clean("20260101-000000") == 2
    assert outside.exists()


def test_live_launch_requires_provider_limit_acknowledgment(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "WORK", tmp_path / "work")
    assert run.run_all(SimpleNamespace(dry=False, provider_limit_confirmed=False)) == 2


def test_paid_launch_refuses_subscription_only_auth(tmp_path, monkeypatch):
    from freehand.runtime import auth, providers

    monkeypatch.setattr(auth.Store, "has_login", lambda self: True)
    monkeypatch.setattr(providers, "api_key", lambda name: None)
    monkeypatch.setattr(run, "WORK", tmp_path / "work")
    assert run.run_all(SimpleNamespace(dry=False, provider_limit_confirmed=True, cases=[], variants=[])) == 2
    assert not run.WORK.exists()


def test_ledger_blocks_unknown_cost_across_output_roots(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    work = tmp_path / "work"
    monkeypatch.setattr(run, "WORK", work)
    cases = tmp_path / "cases.json"
    cases.write_text(json.dumps({"settings": {"total_cap_usd": 5, "max_cost_usd": 2}, "cases": [
        {"id": "01", "workflow": "web"}]}))
    monkeypatch.setattr(run, "CASES", cases)

    def prepare(case, variant, slot, rundir, *, copy_auth):
        rundir.mkdir(parents=True)
        return {"signed_in": True, "repo": str(slot)}

    monkeypatch.setattr(run, "prepare", prepare)
    monkeypatch.setattr(run, "spawn", lambda *args: 0)
    args = SimpleNamespace(dry=False, provider_limit_confirmed=True, cases=[], variants=["A"], out=str(tmp_path / "a"))
    assert run.run_all(args) == 2
    assert json.loads((work / "budget.json").read_text())["runs"][0]["state"] == "reserved"
    args.out = str(tmp_path / "b")
    monkeypatch.setattr(run.time, "strftime", lambda *args: "20270101-000000")
    assert run.run_all(args) == 2
    assert len(json.loads((work / "budget.json").read_text())["runs"]) == 1
    assert run.clean(None) == 0
    assert (work / "budget.json").exists()


def test_one_delivers_variant_context_and_writes_actual_events(tmp_path, monkeypatch):
    cases = tmp_path / "cases.json"
    cases.write_text(json.dumps({"settings": {"model": "gpt-6.2-sol", "reasoning_effort": "high", "max_cost_usd": 2},
                                 "cases": [{"id": "01", "prompt": "do task", "workflow": "repo",
                                            "capability": "none"}]}))
    monkeypatch.setattr(run, "CASES", cases)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "unused"))
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    monkeypatch.chdir(Path.cwd())
    server = FakeResponses([[call("bash", 1, command="printf pilot")], [say("done")]] * 2)
    try:
        overrides = run.trial_overrides
        monkeypatch.setattr(run, "trial_overrides", lambda *args: {**overrides(*args), "api_base": server.url})
        for variant in ("A", "B"):
            root = tmp_path / variant
            root.mkdir()
            home = root / "home"
            shutil.copytree(run.HOMES / variant, home)
            (root / "run.json").write_text(json.dumps({"home": str(home), "repo": str(root), "revision": "fake"}))
            assert run.one("01", variant, root) == 0
            events = [json.loads(line) for line in (root / "events.jsonl").read_text().splitlines()]
            assert {event["type"] for event in events} >= {"tool_start", "tool_end", "result"}
            assert events[-1]["status"] == "done"
            meta = json.loads((root / "meta.json").read_text())
            assert meta["cost_known"] is True and meta["cost_usd"] > 0
    finally:
        server.close()
    assert len(server.requests) == 4
    tasks = [r["input"][0]["content"][0]["text"] for r in server.requests[::2]]
    assert all("do task" in task for task in tasks)
    assert "Web search retrieves public sources" not in tasks[0]
    assert "Web search retrieves public sources" in tasks[1]


def test_prepare_can_keep_auth_out_of_fixture_homes(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "private"))
    (tmp_path / "private").mkdir()
    (tmp_path / "private" / "auth.json").write_text("fake credential")
    monkeypatch.setattr(run, "unpack", lambda *args: None)
    monkeypatch.setattr(run, "git", lambda *args: "")
    case = {"id": "01", "fixture": {"revision": "fake"}, "checks": []}
    slot, output = tmp_path / "slot", tmp_path / "output"
    result = run.prepare(case, "A", slot, output, copy_auth=False)
    assert result["signed_in"] is False
    assert not (slot / "home" / "auth.json").exists()


def test_reconciles_reservations_and_paces_web_calls_across_outputs(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    work = tmp_path / "work"
    monkeypatch.setattr(run, "WORK", work)
    cases = tmp_path / "cases.json"
    cases.write_text(json.dumps({"settings": {"total_cap_usd": 5, "max_cost_usd": 2},
                                 "cases": [{"id": "05", "workflow": "web"}]}))
    monkeypatch.setattr(run, "CASES", cases)

    def prepare(case, variant, slot, rundir, *, copy_auth):
        rundir.mkdir(parents=True)
        return {"signed_in": True, "repo": str(slot)}

    launches = []

    def spawn(case, fixture, rundir):
        ledger = json.loads((work / "budget.json").read_text())
        assert ledger["runs"][-1]["state"] == "reserved"
        launches.append(rundir)
        (rundir / "meta.json").write_text(json.dumps({
            "status": "done", "cost_known": True, "cost_usd": 1.75, "auth_route": "api_key",
        }))
        return 0

    waits = []
    monkeypatch.setattr(run, "prepare", prepare)
    monkeypatch.setattr(run, "spawn", spawn)
    monkeypatch.setattr(run.time, "time", lambda: 100)
    monkeypatch.setattr(run.time, "sleep", waits.append)
    args = SimpleNamespace(dry=False, provider_limit_confirmed=True, cases=[], variants=["A"], out=str(tmp_path / "a"))
    assert run.run_all(args) == 0
    args.out = str(tmp_path / "b")
    assert run.run_all(args) == 0
    args.out = str(tmp_path / "c")
    assert run.run_all(args) == 3
    assert waits == [10] and len(launches) == 2
    assert [entry["cost_usd"] for entry in json.loads((work / "budget.json").read_text())["runs"]] == [1.75] * 2


def test_chatgpt_route_uses_injected_host_store_and_never_falls_back(tmp_path, monkeypatch):
    from freehand.runtime import agent, auth, providers

    cfg = run.trial_overrides({"model": "gpt-6.2-sol", "reasoning_effort": "high", "max_cost_usd": 2}, True)
    assert cfg["api_base"] == providers.get(providers.RESPONSES).api_base
    calls = []

    def access_token(force_refresh):
        calls.append(force_refresh)
        if force_refresh:
            raise auth.NeedLogin("host plan sign-in expired")
        return "fake-plan-token"

    session = agent.Agent(tmp_path, chatgpt_store=SimpleNamespace(access_token=access_token))
    session.cfg.update(cfg)
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    assert session.credentials() == ("fake-plan-token", "chatgpt")
    with pytest.raises(auth.NeedLogin):
        session.credentials(force_refresh=True)
    assert calls == [False, True]


@pytest.mark.parametrize("mode, slots", [("smoke", 6), ("full", 24)])
def test_chatgpt_matrix_is_sandbox_only_and_bounded_across_outputs(tmp_path, monkeypatch, mode, slots):
    from freehand.runtime.auth import Store

    monkeypatch.setattr(Store, "has_login", lambda self: True)
    work = tmp_path / "work"
    monkeypatch.setattr(run, "WORK", work)
    cases = tmp_path / "cases.json"
    cases.write_text(json.dumps({"settings": {"total_cap_usd": 50, "max_cost_usd": 2},
                                 "cases": [{"id": f"{i:02}", "workflow": "repo"} for i in range(1, 13)]}))
    monkeypatch.setattr(run, "CASES", cases)
    monkeypatch.syspath_prepend(str(run.PILOT))
    import vm_bridge

    monkeypatch.setattr(vm_bridge, "validate_sandbox", lambda name: None)
    guest = SimpleNamespace(metadata=lambda: {"sandbox": "test"})
    monkeypatch.setattr(vm_bridge.Guest, "prepare", lambda *args: guest)

    def prepare(case, variant, slot, rundir, *, copy_auth):
        assert copy_auth is False
        rundir.mkdir(parents=True)
        return {"signed_in": False, "repo": str(slot)}

    launched = []

    def spawn(case, run, rundir):
        assert run["chatgpt_plan"] == mode
        launched.append(rundir.name)
        (rundir / "meta.json").write_text(json.dumps({
            "status": "done", "cost_known": True, "cost_usd": 0.25, "auth_route": "chatgpt",
        }))
        return 0

    monkeypatch.setattr(run, "prepare", prepare)
    monkeypatch.setattr(run, "spawn", spawn)
    args = SimpleNamespace(dry=False, provider_limit_confirmed=False, chatgpt_plan=mode, sandbox=None,
                           cases=[], variants=[], out=str(tmp_path / "a"))
    assert run.run_all(args) == 2
    args.sandbox = "test"
    work.mkdir()
    if mode == "full":
        run.save_ledger(work / "budget.json", {"cap_usd": 50, "runs": [
            {"chatgpt_smoke": True, "state": "complete", "cost_usd": 0.1} for _ in range(6)
        ]})
    assert run.run_all(args) == 0
    if mode == "smoke":
        assert launched == ["01-A", "01-B", "05-A", "05-B", "09-A", "09-B"]
    else:
        assert launched == [f"{i:02}-{arm}" for i in range(1, 13) for arm in ("AB" if i % 2 else "BA")]
    assert run.run_all(args) == 0
    args.out = str(tmp_path / "b")
    assert run.run_all(args) == 3
    assert len(launched) == slots
