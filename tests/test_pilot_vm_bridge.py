"""The split pilot keeps provider requests on the host and routes only Bash and grading to the guest."""
import importlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
from rich.console import Console

from fakes import FakeResponses, call, make_session, say
from freehand import ui


PILOT = Path(__file__).resolve().parents[1] / "pilot"
if not (PILOT / "vm_bridge.py").is_file():
    pytest.skip("the pilot harness is not shipped here", allow_module_level=True)


@pytest.fixture
def bridge(monkeypatch):
    monkeypatch.syspath_prepend(str(PILOT))
    return importlib.import_module("vm_bridge")


def test_guest_archive_contains_the_fixture_and_skill_but_not_the_host_session_home(bridge, tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "TODO.md").write_text("task")
    model_home = tmp_path / "home"
    shutil.copytree(PILOT / "homes" / "B", model_home)
    (model_home / "auth.json").write_text("not a credential")
    names = []

    def cli(action, *args, **kwargs):
        if action == "copy":
            with tarfile.open(args[0]) as archive:
                names.extend(archive.getnames())
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(bridge, "cli", cli)
    bridge.Guest.prepare("pilot-test", repo, model_home)
    assert "repo/TODO.md" in names
    assert "home/skills/capabilities/SKILL.md" in names
    assert "home/auth.json" not in names


def test_guest_preflight_rejects_host_mounts(bridge, monkeypatch):
    config = {"status": "Running", "active_config": {"mounts": [{"source": "/host"}]}}
    monkeypatch.setattr(bridge, "cli", lambda *a, **kw: subprocess.CompletedProcess(a, 0, json.dumps(config)))
    with pytest.raises(bridge.GuestError, match="no host mounts"):
        bridge.validate_sandbox("pilot-test")


def test_remote_bash_uses_the_same_model_tool_and_does_not_execute_on_host(bridge, tmp_path, monkeypatch):
    command = "printf guest > bridge-marker"
    entrypoint = tmp_path / "microsandbox"
    observed = tmp_path / "observed.json"
    entrypoint.write_text(f"""#!{sys.executable}
import json, os, pathlib, sys
pathlib.Path({str(observed)!r}).write_text(json.dumps({{
    "args": sys.argv[1:], "received_key": "OPENAI_API_KEY" in os.environ,
}}))
print("from the guest")
""")
    entrypoint.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    server = FakeResponses([[call("bash", 1, command=command)], [say("done")]] * 2)
    guest = bridge.Guest("pilot-test", "1" * 20)
    try:
        stock = make_session(tmp_path / "stock", server.url)
        assert ui.run_headless(stock, console=Console())[0] == 0
        split = make_session(tmp_path / "split", server.url)
        assert ui.run_headless(split, console=Console(), bash_invocation=guest.bash_invocation)[0] == 0
    finally:
        server.close()

    assert server.requests[0]["tools"] == server.requests[2]["tools"]
    assert (tmp_path / "stock" / "work" / "bridge-marker").read_text() == "guest"
    assert not (tmp_path / "split" / "work" / "bridge-marker").exists()
    forwarded = json.loads(observed.read_text())
    assert forwarded["args"][-3:] == ["/bin/bash", "-lc", command]
    assert forwarded["received_key"] is False
    assert "from the guest" in json.dumps(server.requests[3]["input"])


def test_scorer_reads_and_executes_only_in_the_recorded_guest(bridge, tmp_path, monkeypatch):
    score = importlib.import_module("score")
    guest_id = {"sandbox": "pilot-test", "ident": "2" * 20}
    (tmp_path / "run.json").write_text(json.dumps({"variant": "A", "repo": "/no-host-fixture", "guest": guest_id}))
    (tmp_path / "meta.json").write_text(json.dumps({"status": "done", "cost_usd": 0.01}))
    spec = {
        "id": "01", "name": "guest", "workflow": "repo", "capability": "none",
        "checks": [{"kind": "file_contains", "file": "ANSWER.md", "all": ["guest answer"]},
                   {"kind": "pytest", "tests": ["tests/test_fixture.py"]}],
    }
    launched = []
    monkeypatch.setattr(bridge.Guest, "read_file", lambda self, name: "guest answer")

    def run(self, argv, **kwargs):
        launched.append((self.metadata(), argv))
        return subprocess.CompletedProcess(argv, 0, b"1 passed\n", b"")

    monkeypatch.setattr(bridge.Guest, "run", run)
    assert score.evaluate(spec, tmp_path)["status"] == "pass"
    assert launched == [(guest_id, score.pytest_args(["tests/test_fixture.py"]))]
