"""Offline tests for the Terminal-Bench runner's pure helpers."""
import importlib.util
import sys
from pathlib import Path

import pytest

PILOT = Path(__file__).resolve().parents[1] / "pilot"
if not (PILOT / "terminalbench.py").is_file():
    pytest.skip("the Terminal-Bench runner is not shipped here", allow_module_level=True)

spec = importlib.util.spec_from_file_location("pilot_terminalbench", PILOT / "terminalbench.py")
assert spec is not None and spec.loader is not None
terminalbench = importlib.util.module_from_spec(spec)
sys.path.insert(0, str(PILOT))
spec.loader.exec_module(terminalbench)
sys.path.pop(0)


def test_dockerfile_steps_joins_continuations_and_skips_comments():
    text = "FROM ubuntu:24.04\n\n# a comment\nRUN apt-get update && \\\n    apt-get install -y curl\nENV A=1\n"
    steps = terminalbench.dockerfile_steps(text)
    assert [op for op, _ in steps] == ["FROM", "RUN", "ENV"]
    assert steps[0][1] == "ubuntu:24.04"
    assert "apt-get install -y curl" in steps[1][1]
    assert steps[2][1] == "A=1"


def test_workdir_of_takes_the_last_absolute_setting():
    steps = [("WORKDIR", "/app"), ("WORKDIR", "sub"), ("WORKDIR", "/srv")]
    assert terminalbench.workdir_of(steps) == "/srv"


def test_workdir_of_defaults_to_app():
    assert terminalbench.workdir_of([]) == "/app"


def test_toml_scalars_keeps_section_and_key():
    data = terminalbench.toml_scalars('[environment]\ndocker_image = "img:1"\ncpus = 3\n[agent]\ntimeout_sec = 90.0\n')
    assert data[("environment", "docker_image")] == "img:1"
    assert data[("environment", "cpus")] == "3"
    assert data[("agent", "timeout_sec")] == "90.0"


def test_spec_reads_the_task_settings(tmp_path):
    (tmp_path / "task.toml").write_text(
        '[verifier]\ntimeout_sec = 600.0\n[agent]\ntimeout_sec = 900.0\n'
        '[environment]\ndocker_image = "x/y:1"\ncpus = 2\nmemory_mb = 4096\n', encoding="utf-8")
    assert terminalbench.spec(tmp_path) == {"image": "x/y:1", "cpus": 2.0, "memory": 4096,
                                           "agent_timeout": 900.0, "verifier_timeout": 600.0}


def test_spec_defaults_when_settings_are_missing(tmp_path):
    (tmp_path / "task.toml").write_text("[task]\nname = \"t\"\n", encoding="utf-8")
    assert terminalbench.spec(tmp_path) == {"image": "", "cpus": 1.0, "memory": 2048,
                                           "agent_timeout": 900.0, "verifier_timeout": 900.0}

