"""Exercise the VM bootstrap with a local Git source and no dependency downloads."""

import os
import subprocess
from pathlib import Path

import pytest


BOOTSTRAP = Path(__file__).resolve().parents[1] / "pilot" / "vm" / "bootstrap.sh"
if not BOOTSTRAP.is_file():
    pytest.skip("the pilot harness is not shipped here", allow_module_level=True)


@pytest.mark.parametrize("revision", ["", "main", "abc123"])
def test_bootstrap_requires_a_full_commit(revision):
    result = subprocess.run(
        ["bash", str(BOOTSTRAP)], env={**os.environ, "REVISION": revision}, capture_output=True, text=True,
    )
    assert result.returncode == 2
    assert "full commit SHA" in result.stderr


def test_bootstrap_checks_out_the_pinned_commit_from_a_bundle(tmp_path):
    env = {
        **os.environ, "HOME": str(tmp_path / "vm"), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
    }
    bin_dir = Path(env["HOME"]) / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    uv = bin_dir / "uv"
    uv.write_text('#!/bin/sh\nprintf "%s\\n" "$*" > "$HOME/uv-args"\n', encoding="utf-8")
    uv.chmod(0o700)
    env["PATH"] = str(bin_dir) + os.pathsep + os.environ["PATH"]
    source = tmp_path / "source"
    source.mkdir()

    def git(*args, cwd=source):
        return subprocess.check_output(["git", *args], cwd=cwd, env=env, text=True).strip()

    git("init", "-q")
    identity = ("-c", "user.name=Pilot", "-c", "user.email=pilot@example.invalid")
    git(*identity, "commit", "-qm", "pinned version", "--allow-empty")
    revision = git("rev-parse", "HEAD")
    git(*identity, "commit", "-qm", "newer version", "--allow-empty")
    bundle = tmp_path / "pilot.bundle"
    git("bundle", "create", str(bundle), "HEAD")

    subprocess.run(
        ["bash", str(BOOTSTRAP)], env={**env, "REPO_URL": str(bundle), "REVISION": revision}, check=True,
    )

    assert git("rev-parse", "HEAD", cwd=Path(env["HOME"]) / "FreeHand") == revision
    assert (Path(env["HOME"]) / "uv-args").read_text(encoding="utf-8") == "sync --extra dev\n"
