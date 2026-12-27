"""First desktop start and context edit, through the actual packaged app, on synthetic data."""

from pathlib import Path
import os
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import desktop


def ui(
    client,
    root,
    modify=True,
    add=None,
    populated=False,
    resume=False,
    expect_saved=False,
    exercise=None,
):
    editor = root / "editor"
    receipt = root / "edited"
    operation = (
        'grep -q -Fx "Synthetic lab fallback context" "$1"'
        if expect_saved
        else 'printf "%s\\n" "Synthetic lab fallback context" >"$1"'
    )
    editor.write_text(
        '#!/bin/sh\nset -eu\n[ "$(basename "$1")" = misc.md ]\n'
        + operation
        + '\ntouch "'
        + str(receipt)
        + '"\n'
    )
    editor.chmod(0o700)
    env = dict(
        client.env,
        TERM="xterm-256color",
        EDITOR=str(editor),
        VISUAL="/usr/bin/false",
        LANG="en_US.UTF-8" if sys.platform == "darwin" else "C.UTF-8",
    )

    def mux(*args, ok=True):
        p = subprocess.run(
            ["tmux", "-f", "/dev/null", "-S", root / "ui.sock", *args],
            capture_output=True,
            env=env,
            timeout=10,
        )
        if p.returncode and ok:
            raise RuntimeError("Terminal exited during " + args[0])
        return p.stdout.decode(errors="replace")

    def keys(*items):
        mux("send-keys", "-t", "outer", *items)
        time.sleep(0.15)

    def see(expect, timeout=15):
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            screen = mux("capture-pane", "-p", "-t", "outer")
            if expect in screen:
                return screen
            time.sleep(0.15)
        # Only known test labels. Never include a transcript or links.
        markers = [
            label
            for label in (
                "Sign in",
                "Configuration",
                "Credentials",
                "tmux",
                "failed",
                "Traceback",
                "Settings",
                "Settings unchanged",
                "Triage",
                "Briefing",
                "closed",
                "ENOENT",
                "Error:",
                "No such file",
                "offline",
                "Cannot",
                "available",
                "started",
            )
            if label in screen
        ]
        raise RuntimeError(
            "Missing " + expect + " · visible test markers " + str(markers)
        )

    mux(
        "new-session",
        "-d",
        "-x",
        "166",
        "-y",
        "40",
        "-s",
        "outer",
        "--",
        "/bin/sh",
        "-c",
        'unset TMUX; "$@"; echo $? >"$0"; sleep 20',
        root / "exit",
        client.binary,
        "app",
        "--profile",
        client.profile,
    )
    try:
        screen = see("misc" if add or populated else "Briefing · All contexts")
        desktop.check(
            all(s in screen for s in ("misc", "invoices", "orders")),
            "Missing starter contexts",
        )
        if resume:
            signal = Path("resume-test")
            desktop.check(not signal.exists(), "Use a fresh private test directory")
            signal.mkdir(mode=0o700)
            print("Ready for suspend", flush=True)
            until = time.monotonic() + 175
            while signal.exists() and time.monotonic() < until:
                time.sleep(0.35)
            desktop.check(not signal.exists(), "Missing resume signal")
            see("misc", 30)
            print("Reader remained open after resume", flush=True)
        if add or populated:
            time.sleep(1.0)
        if exercise:
            exercise(keys, see)
        keys(":config", "Enter")
        see("Mail Accounts")
        keys("contexts", "Enter")
        see("Add New Context")
        if add:
            keys("Enter")
            see("Start with a lowercase letter")
            keys(add, "Enter")
            see("Added " + add, 30)
            time.sleep(0.7)
            keys("Escape")
        elif modify:
            keys("misc", "Enter")
            see("Settings")
            time.sleep(0.45)
            desktop.check(receipt.is_file(), "Local $EDITOR was not invoked")
        else:
            keys("Escape")
            see("Mail Accounts")
            keys("Escape")
        keys("Escape")
        keys(":q", "Enter")
        deadline = time.monotonic() + 8
        while not (root / "exit").is_file() and time.monotonic() < deadline:
            time.sleep(0.1)
        desktop.check(
            (root / "exit").is_file() and (root / "exit").read_text().strip() == "0",
            "Reader did not quit cleanly",
        )
        print(
            "Verified packaged interactive reader, starter contexts, configuration menu and clean exit"
        )
    finally:
        mux("kill-server", ok=False)


def main():
    args = desktop.arguments()
    client = desktop.Client(args)
    if args.expect_saved:
        desktop.check(
            not args.add_context, "Choose either edit verification or creation"
        )
        desktop.check(client.state()["signed_in"], "Missing previous vault binding")
        desktop.check(isinstance(client.cli("status"), dict), "Previous login unusable")
    elif not client.state()["signed_in"]:
        client.login()
    try:
        with tempfile.TemporaryDirectory(dir="/tmp") as name:
            ui(
                client,
                Path(name),
                add=args.add_context,
                populated=args.populated or args.negative,
                resume=args.await_resume,
                expect_saved=args.expect_saved,
            )
        print(
            "Verified context creation"
            if args.add_context
            else "Verified login and the original editor content survived restart"
            if args.expect_saved
            else "Verified local $EDITOR against the selected context"
        )
    finally:
        if not args.keep:
            client.logout()


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as err:
        sys.exit(str(err))
