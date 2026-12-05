"""Local microVM transport for a pilot whose model session stays on the host."""
from __future__ import annotations

import json
import os
import re
import subprocess
import tarfile
import tempfile
import uuid
from pathlib import Path, PurePosixPath


TOOL_PATH = "/opt/freehand-pilot/bin:/usr/local/bin:/usr/bin:/bin"
MAX_FILE_BYTES = 2_000_000
HOST_ENV = ("HOME", "PATH", "USER", "LOGNAME", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME")


class GuestError(RuntimeError):
    pass


def host_env() -> dict[str, str]:
    return {key: os.environ[key] for key in HOST_ENV if key in os.environ}


def cli(action: str, *args: str, check: bool = True, timeout: int = 90) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["microsandbox", action, "--local", *args], capture_output=True, check=check,
                              env=host_env(), timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise GuestError(f"microsandbox {action} failed ({type(exc).__name__})") from exc


def validate_sandbox(name: str) -> None:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", name):
        raise GuestError("invalid microsandbox name")
    info = json.loads(cli("inspect", "--format", "json", name).stdout)
    active = info.get("active_config") or {}
    if info.get("status") != "Running" or active.get("mounts") != []:
        raise GuestError("use a running, dedicated microsandbox with no host mounts")
    probe = 'test -x /opt/freehand-pilot/bin/freehand && test "$(stat -c %a /root)" = 700'
    if cli("exec", "--no-stdin", "--user", "root", name, "--", "/bin/sh", "-c", probe, check=False).returncode:
        raise GuestError("install the pinned VM tooling and keep the guest /root directory private (mode 0700)")


class Guest:
    def __init__(self, sandbox: str, ident: str):
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", sandbox):
            raise GuestError("invalid microsandbox name")
        if not re.fullmatch(r"[a-f0-9]{20}", ident):
            raise GuestError("invalid guest fixture ID")
        self.sandbox, self.ident = sandbox, ident
        self.user = "pilot_" + ident
        self.root = f"/tmp/freehand-pilot-{ident}"
        self.repo = self.root + "/repo"
        self.home = self.root + "/home"

    def metadata(self) -> dict[str, str]:
        return {"sandbox": self.sandbox, "ident": self.ident}

    @classmethod
    def prepare(cls, sandbox: str, repo: Path, template: Path) -> Guest:
        guest = cls(sandbox, uuid.uuid4().hex[:20])
        guest.root_exec("/usr/bin/mkdir", "-m", "0711", guest.root)
        # Archive the trusted seed and fixture, not the session home that may hold host auth.
        with tempfile.NamedTemporaryFile(suffix=".tar") as archive:
            with tarfile.open(archive.name, "w") as tar:
                tar.add(repo, arcname="repo")
                tar.add(template / "config.json", arcname="home/config.json")
                if (template / "skills").is_dir():
                    tar.add(template / "skills", arcname="home/skills")
            cli("copy", archive.name, f"{sandbox}:{guest.root}/fixture.tar")
        guest.root_exec("/bin/sh", "-eu", "-c", """
            root=$1 user=$2 tool_path=$3
            tar -xf "$root/fixture.tar" -C "$root"
            rm "$root/fixture.tar"
            /usr/sbin/useradd --no-create-home --home-dir "$root/home" --shell /bin/bash "$user"
            mkdir "$root/home/tmp"
            printf 'export PATH=%s\\n' "$tool_path" > "$root/home/.bash_profile"
            chown -hR "$user:$user" "$root/repo" "$root/home"
            chmod 0700 "$root/repo" "$root/home"
        """, "pilot-prepare", guest.root, guest.user, TOOL_PATH)
        return guest

    def root_exec(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return cli("exec", "--no-stdin", "--user", "root", self.sandbox, "--", *args, check=check)

    def exec_args(self, argv: list[str], timeout: int) -> list[str]:
        return ["--no-stdin", "--user", self.user, "--workdir", self.repo, "--timeout", f"{timeout}s",
                self.sandbox, "--", "/usr/bin/env", "-i", f"HOME={self.home}", f"USER={self.user}",
                f"FREEHAND_HOME={self.home}", f"TMPDIR={self.home}/tmp", f"PATH={TOOL_PATH}", "LANG=C.UTF-8",
                *argv]

    def bash_invocation(self, command: str, timeout: int) -> tuple[list[str], dict[str, str]]:
        # The model's command is a single argv item to the guest Bash, never a host shell string.
        return ["microsandbox", "exec", "--local", *self.exec_args(["/bin/bash", "-lc", command], timeout)], host_env()

    def run(self, argv: list[str], timeout: int = 30, *, check: bool = True) -> subprocess.CompletedProcess:
        return cli("exec", *self.exec_args(argv, timeout), timeout=timeout + 10, check=check)

    def stop_processes(self) -> None:
        result = self.root_exec("/usr/bin/pkill", "-KILL", "-u", self.user, check=False)
        if result.returncode not in (0, 1):
            raise GuestError("could not stop the guest fixture's processes")

    def read_file(self, name: str) -> str:
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts:
            raise GuestError("grader paths must be relative to the fixture")
        result = self.run(["python", "-I", "-c", """
from pathlib import Path
import stat
import sys

path = Path(sys.argv[1]).resolve()
if path.is_relative_to(Path.cwd()) and path.is_file() and stat.S_ISREG(path.stat().st_mode):
    with path.open("rb") as f:
        sys.stdout.buffer.write(f.read(int(sys.argv[2]) + 1))
""", name, str(MAX_FILE_BYTES)])
        if len(result.stdout) > MAX_FILE_BYTES:
            raise GuestError("guest artifact exceeds the grader's file limit")
        return result.stdout.decode("utf-8", errors="replace")
