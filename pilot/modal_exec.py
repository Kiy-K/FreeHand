#!/usr/bin/env python3
"""One operation against an existing Modal sandbox, for a runner whose model session stays on this host.

    python modal_exec.py --sandbox sb-... --workdir /app --timeout 300 -- /bin/bash -lc 'ls'
    python modal_exec.py --create alexgshaw/regex-log:20251031 --workdir /app
    python modal_exec.py --sandbox sb-... --write ./test.sh /tests/test.sh
    python modal_exec.py --sandbox sb-... --kill
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

APP = "freehand-terminalbench"


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--sandbox")
    p.add_argument("--create", help="registry image to start a sandbox from")
    p.add_argument("--workdir")
    p.add_argument("--timeout", type=int, default=120)
    p.add_argument("--lifetime", type=int, default=6 * 3600)
    p.add_argument("--cpus", type=float, default=1.0)
    p.add_argument("--memory", type=int, default=2048)
    p.add_argument("--write", nargs=2, action="append", metavar=("LOCAL", "REMOTE"))
    p.add_argument("--kill", action="store_true")
    p.add_argument("command", nargs=argparse.REMAINDER)
    args = p.parse_args(argv)
    import modal

    if args.create:
        app = modal.App.lookup(APP, create_if_missing=True)
        image = modal.Image.from_registry(args.create)
        sb = modal.Sandbox.create("sleep", "infinity", app=app, image=image, timeout=args.lifetime,
                                  cpu=args.cpus, memory=args.memory, workdir=args.workdir or None)
        print(sb.object_id)
        return 0
    if not args.sandbox:
        p.error("--sandbox is required")
    sb = modal.Sandbox.from_id(args.sandbox)
    if args.kill:
        sb.terminate()
        return 0
    for local, remote in args.write or []:
        target = Path(remote)
        if str(target.parent) not in ("", "."):
            sb.filesystem.make_directory(str(target.parent))
        sb.filesystem.write_bytes(Path(local).read_bytes(), str(target))
    command = args.command
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        return 0
    proc = sb.exec(*command, workdir=args.workdir or None, timeout=args.timeout, text=True)
    sys.stdout.write(proc.stdout.read())
    sys.stdout.flush()
    return proc.wait()


if __name__ == "__main__":
    sys.exit(main())

