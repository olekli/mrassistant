"""Smoke-test the installed launcher, its foreground tty and real workspace.

The tmux wrapper only records the randomly selected test socket. No existing
tmux server, SSH executable, credential store or user mailbox is used.
"""

import contextlib
import os
from pathlib import Path
import pty
import select
import shlex
import shutil
import signal
import subprocess
import termios
import time


def check(lab):
    env = dict(lab.env, TERM="xterm-256color")
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    tools = lab.folder / "fixture-tools"
    tools.mkdir(mode=0o700)
    log = tools / "socket"
    trap = tools / "unexpected-program"
    tmux = shutil.which("tmux")
    assert tmux and os.path.isabs(tmux)
    for name in ("ssh", "scp", "kubectl", "vibe", "codex", "tmux"):
        program = tools / name
        if name == "tmux":
            shell = (
                'if [ "$1" = -S ]; then printf "%s\\n" "$2" >' + shlex.quote(str(log)) + "; fi\n"
                "exec " + shlex.quote(tmux) + ' "$@"\n'
            )
        else:
            shell = "touch " + shlex.quote(str(trap)) + "\nexit 95\n"
        program.write_text("#!/bin/sh\n" + shell)
        program.chmod(0o700)
    env["PATH"] = str(tools) + os.pathsep + env["PATH"]
    with contextlib.ExitStack() as stack:
        master, slave = pty.openpty()
        stack.callback(os.close, master)
        stack.callback(os.close, slave)
        if hasattr(termios, "tcsetwinsize"):
            termios.tcsetwinsize(slave, (38, 154))
        else:
            import fcntl
            import struct

            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 38, 154, 0, 0))
        proc = subprocess.Popen(
            [lab.client, "app", "--memory-only", lab.site, "--no-browser"],
            env=env,
            stdin=slave,
            stdout=slave,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )

        def tmux_call(*args):
            if not log.exists():
                return ""
            path = Path(log.read_text().strip())
            if not (
                path.name == "tmux"
                and path.parent.parent == Path("/tmp")
                and path.parent.name.startswith("mra-work-")
                and path.is_socket()
            ):
                return ""
            return subprocess.run(
                [tmux, "-S", path, *args],
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=4,
            ).stdout

        def screen():
            until = time.monotonic() + 20
            while proc.poll() is None and time.monotonic() < until:
                if select.select([master], [], [], 0.1)[0]:
                    os.read(master, 65536)
                if trap.exists():
                    raise AssertionError("Unexpected SSH, kubectl or provider invocation")
                content = tmux_call("capture-pane", "-p", "-t", "pilot:0.1")
                if content.strip() and tmux_call("show-options", "-gvq", "@pilot_view").strip() in {
                    "Mail",
                    "Triage",
                    "Briefing",
                    "Task",
                }:
                    return
            if proc.poll() is not None:
                raise AssertionError(
                    f"Launcher exited with {proc.returncode} while opening workspace"
                )
            raise AssertionError("Workspace did not render the requested views")

        try:
            lab.authorize(proc)
            screen()
            # Switch to Mail and Tasks through the same terminal input as a real user.
            for key, view in ((b"m", "Mail"), (b"t", "Task")):
                os.write(master, key)
                until = time.monotonic() + 8
                while time.monotonic() < until:
                    if select.select([master], [], [], 0.1)[0]:
                        os.read(master, 65536)
                    if view in tmux_call("show-options", "-gqv", "@pilot_view"):
                        break
                else:
                    raise AssertionError("View did not switch to " + view)
            os.write(master, b"\x17d")
            assert proc.wait(timeout=12) == 0
            assert not trap.exists()
            print(
                "Full app launched, changed modes and detached without SSH, kubectl or provider processes",
                flush=True,
            )
        finally:
            if proc.poll() is None:
                tmux_call("kill-server")
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.wait(timeout=4)
            proc.stderr.close()
