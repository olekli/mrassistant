#!/usr/bin/env python3
"""Exercise the real NeoMutt pager and pilot editor on a disposable inbox."""

import argparse
import fcntl
import os
import re
import select
import shutil
import struct
import subprocess
import tempfile
import termios
from pathlib import Path

from prototype import REPLY, ReaderPane, database, read, run, serve, stable, wait_for, workspace

FERRY = "sample-ferry-pass-2@pilot.example"
LIBRARY = "sample-lesesaal-1@pilot.example"
NOTE = "Please confirm Friday"


def message(state, mid):
    return next(m for m in state["messages"] if m["id"] == mid)


def context_shortcuts(root, cli, env):
    """Exercise tmux's real bindings. Direct send-keys would skip the NUL handoff."""
    fake = root / "codex"
    fake.write_text("#!/bin/sh\nexec cat\n")
    fake.chmod(0o700)
    env = dict(env, PATH=str(root) + os.pathsep + env["PATH"])
    with workspace(root, cli, env, vim=True, neomutt=True) as (tmux, _, reader):
        sock = tmux("display-message", "-p", "#{socket_path}")
        master, slave = os.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 35, 150, 0, 0))
        client = subprocess.Popen(
            ["tmux", "-S", sock, "attach-session", "-t", "pilot"],
            stdin=slave, stdout=slave, stderr=slave, env=env,
        )
        os.close(slave)

        def display():
            while select.select([master], [], [], 0)[0]:
                os.read(master, 65536)
            return tmux("capture-pane", "-p", "-t", reader)

        try:
            wait_for(lambda: tmux("display-message", "-p", "#{session_attached}"), "1")
            assert "NeoMutt" in wait_for(display, "Thursday noon.")
            os.write(master, b"\x14")
            assert "NeoMutt" in wait_for(display, "Yara Ostelin")
            os.write(master, b"\x00")
            assert "NeoMutt" in wait_for(display, "Thursday noon.")
            # Plain t still opens Task and lets the pager dispose of its projection.
            os.write(master, b"t")
            wait_for(display, "Tasks  ")
        finally:
            os.close(master)
            client.wait(timeout=5)


def terminal(root, cli, expect_min_height):
    before = read(cli, "list")
    for mid in (REPLY, FERRY, LIBRARY):
        row = message(before, mid)
        assert not row["seen"] and not row["reviewed"] and row["issue"] is None

    # Check the underlying flags too. A pager must not rename new/ mail to cur/.
    inbox = root / "home/worker/maildir/INBOX"
    files = set(inbox.glob("*/*"))
    env = dict(os.environ, HOME=str(root), TERM="xterm-256color", LC_ALL="C.UTF-8")
    for name in ("TMUX", "TMUX_PANE", "XDG_CONFIG_HOME", "MRASSISTANT_PROTOTYPE_WORK_PANES", "NO_COLOR"):
        env.pop(name, None)
    env["MRASSISTANT_KEYWORDS"] = 'desk, C++, .*, [oops, "; `printf bogus`'
    context_shortcuts(root, cli, env)

    def tmux(*args):
        return run(["tmux", "-f", "/dev/null", "-S", root / "ui.sock"], *args, env=env)

    def screen():
        return tmux("capture-pane", "-p", "-t", "pilot")

    def keys(*args):
        tmux("send-keys", "-t", "pilot", *args)

    def pager(body):
        wait_for(screen, " total")
        view = wait_for(screen, body)
        assert "Triage" in view and "NeoMutt" in view, view
        if expect_min_height:
            # Every tested context has fewer than seven eligible messages.
            status = view.splitlines()[7]
            assert "Triage" in status and " total" in status, view
            assert not view.splitlines()[6].strip(), view
        return view

    def check_ignore_toggle():
        # One keystroke stages the first row and moves to the second.
        keys("x")
        next_mail = pager("Seiteneingang")
        assert "2/3" in next_mail and "[Ignore]" in next_mail, next_mail
        # Only the disposable index copy should look read before Apply.
        (staged_copy,) = (root / "home").glob("mra-reader-*/Mail/cur/*:2,S")
        assert b"X-Action: ignore (staged)" in staged_copy.read_bytes()
        assert stable(read(cli, "list")) == stable(before)
        keys("k")
        staged = pager("X-Action: ignore (staged)")
        assert "1/3" in staged and "Thursday noon." in staged, staged
        keys("a")
        wait_for(screen, "Mail · pilot")
        keys("a")
        reopened = pager("Seiteneingang")
        assert "2/3" in reopened and "[Ignore]" in reopened, reopened
        keys("k")
        pager("X-Action: ignore (staged)")
        keys("x")
        # NeoMutt can paint the index and its status line before the pager.
        # Wait for the confirmation and the new message body in that order.
        pager("Choice cleared")
        cleared = pager("Thursday noon.")
        assert "1/3" in cleared and "[Ignore]" not in cleared and "X-Action:" not in cleared, cleared
        assert len(list((root / "home").glob("mra-reader-*/Mail/new/*"))) == 3
        assert stable(read(cli, "list")) == stable(before)

    def check_studio_and_return():
        # Applying advances even when pilot still has undecided mail.
        view = pager("Two signs need moving")
        assert "X-Context: studio" in view and "1/1" in view, view
        keys("Space", "c")
        wait_for(screen, "k previous")
        keys("pi", "Enter")

    def prompt():
        keys(":")
        # A clipped trailing space in capture-pane leaves just the colon.
        view = wait_for(screen, "ignore-sender")
        assert any(line.strip() == ":" for line in view.splitlines()), view

    reader = ReaderPane(root, tmux, ["env", "TERM=screen-256color", *cli], "--neomutt")
    reader.start("--vim")
    try:
        # Exercise the native split and full-screen keymaps and both directions
        # of the handoff before running the default bindings on the same inbox.
        initial = pager("Thursday noon.")
        for hint in ("A Acknowledge", "R Reply", "x Ignore", "W Apply", ": Action", "? More", ":q quit"):
            assert hint in initial, initial
        colored = tmux("capture-pane", "-p", "-e", "-t", "pilot")
        for index, word in [(117, "desk"), (222, "Friday"), (115, "Please confirm")]:
            assert re.search(rf"38;5;{index}(?:;[0-9]+)*m(?:\x1b\[[0-9;]*m)*{word}", colored), colored
        assert "48;5;16m" in colored and "48;5;239m" in colored, colored
        keys("R")
        wait_for(screen, ": needs-reply")
        keys("Escape")
        pager("Thursday noon.")
        check_ignore_toggle()
        keys("G")
        pager("bicycle.")
        keys("gg")
        pager("Thursday noon.")
        keys("l")
        detail = wait_for(screen, "j/k scroll")
        assert " total" not in detail and "W Apply" in detail, detail
        keys("/")
        wait_for(screen, "Find in text")
        keys("/studio")
        wait_for(screen, "Global search")
        keys("Escape")
        wait_for(screen, "j/k scroll")
        keys("/")
        wait_for(screen, "Find in text")
        keys("Thursday noon", "Enter")
        wait_for(screen, "Match 1 of")
        keys("Escape")
        pager("Thursday noon.")
        keys("l")
        wait_for(screen, "j/k scroll")
        keys("J")
        wait_for(screen, "Seiteneingang")
        keys("K")
        wait_for(screen, "Thursday noon.")
        keys("i")
        wait_for(screen, ": message-note")
        keys("Escape")
        wait_for(screen, "j/k scroll")
        keys("h")
        pager("Thursday noon.")
        keys("Space", "c")
        wait_for(screen, "k previous")
        keys("be", "Tab", "Enter")
        wait_for(screen, "[Task]")
        keys("Space", "m", "led", "Enter")
        assert "Ledger 3" in wait_for(screen, "Correspondence  5/5")
        keys("l", "gg")
        wait_for(screen, "Correspondence  1/5")
        keys("m")
        assert "We received your order for the hiking trip." in wait_for(screen, "Mail · bestellungen")
        keys("a")
        assert "Ledger 3" in wait_for(screen, "Correspondence  1/5")
        keys("Space", "c")
        wait_for(screen, "k previous")
        keys("st", "Tab", "Enter")
        pager("Yara Ostelin")
        keys("Space", "m")
        wait_for(screen, "k previous")
        keys("ta", "Enter")
        wait_for(screen, "Tasks  ")
        keys("Space", "?")
        wait_for(screen, "Vim reader shortcuts")
        keys("Escape")
        wait_for(screen, "Tasks  ")
        keys("a")
        studio = wait_for(screen, "Mail · studio")
        assert "Mira Klein" not in studio, studio
        keys("/")
        wait_for(screen, "Search mail in studio")
        keys("/Mira")
        wait_for(screen, "Global search")
        keys("Enter")
        assert "Mira Klein" in wait_for(screen, "Mail · pilot")
        keys(":q", "Enter")
        reader.exited()
        assert stable(read(cli, "list")) == stable(before)
        assert set(inbox.glob("*/*")) == files
        assert not list((root / "home").glob("mra-reader-*"))

        reader.respawn()
        first = pager("Thursday noon.")
        assert "Mira Klein" in first and "Oak Studio" not in first, first
        assert "W Apply" in first, first
        keys("C-t")
        pager("Yara Ostelin")
        keys("Space", "c")
        wait_for(screen, "k previous")
        keys("k", "Enter")
        pager("Thursday noon.")
        check_ignore_toggle()
        keys("F4")
        wait_for(screen, "Built-in reader")
        keys("F4")
        pager("Thursday noon.")
        keys("Space", "c")
        wait_for(screen, "k previous")
        keys("st", "Tab")
        wait_for(screen, "C studio")
        keys("Enter")
        pager("Yara Ostelin")
        keys("Space", "c")
        wait_for(screen, "k previous")
        keys("k", "Enter")
        pager("Thursday noon.")
        keys("j")
        assert "Lesesaal am Kai" in pager("Seiteneingang")
        keys("k")
        pager("Thursday noon.")

        prompt()
        keys("needs-r", "Tab")
        wait_for(screen, ": needs-reply")
        keys("Escape")
        pager("Thursday noon.")
        assert stable(read(cli, "list")) == stable(before), (
            "Browsing or cancelling changed the pilot"
        )
        assert set(inbox.glob("*/*")) == files

        # A decision midway through the list advances to the following entry.
        keys("j")
        pager("Seiteneingang")
        prompt()
        keys("acknowledge", "Enter")
        pager("bicycle.")
        assert not message(read(cli, "list"), LIBRARY)["reviewed"]
        keys("k")
        assert "[Ack]" in pager("X-Action: acknowledge (staged)")
        keys("k")
        pager("Thursday noon.")
        prompt()
        keys("needs-r", "Tab", NOTE)
        wait_for(screen, ": needs-reply " + NOTE)
        keys("Enter")
        pager("Seiteneingang")
        keys("k")
        assert "[Reply]" in pager("X-Input: " + NOTE)
        assert not message(read(cli, "list"), REPLY)["reviewed"]
        keys("W")
        assert NOTE in wait_for(screen, "Apply 2 choices")
        keys("Enter")
        check_studio_and_return()
        pager("bicycle.")
        state = read(cli, "list")
        assert message(state, LIBRARY)["reviewed"]
        reply = message(state, REPLY)
        assert reply["reviewed"] and reply["note"] == NOTE
        assert len(state["todos"]) == len(before["todos"]) + 1
        task = next(t for t in state["todos"] if t["key"] == reply["issue"])
        assert task["notes"] == [NOTE] and task["context"] == "pilot"

        keys("t")
        assert NOTE in wait_for(screen, "Correspondence  2/2")
        keys("Tab", "k", "Tab")
        wait_for(screen, "Your desk is packed")
        keys("k")
        wait_for(screen, "Tasks  3/4")
        keys("j")
        assert "Your desk is packed" in wait_for(screen, "Correspondence  1/2")
        keys("Tab", "j", "Tab")
        wait_for(screen, "Correspondence  2/2")
        keys("m")
        archive = wait_for(screen, "X-Note: " + NOTE)
        assert "Mail · pilot" in archive and "X-Task: " + task["key"] in archive
        assert "W Apply" not in archive, archive
        if expect_min_height:
            lines = archive.splitlines()
            divider = next(i for i, line in enumerate(lines) if "Mail · pilot" in line)
            assert divider >= 7 and not lines[divider - 1].strip(), archive
            assert lines[divider - 2].strip(), archive
        keys("a")
        pager("bicycle.")
        prompt()
        keys("acknowledge", "Enter")
        pager("X-Action: acknowledge (staged)")
        # Selecting the same action again leaves this message undecided.
        prompt()
        keys("acknowledge", "Enter")
        undecided = pager("bicycle.")
        assert "X-Action:" not in undecided and "[Ack]" not in undecided, undecided
        assert not message(read(cli, "list"), FERRY)["reviewed"]
        prompt()
        keys("acknowledge", "Enter")
        pager("X-Action: acknowledge (staged)")
        prompt()
        keys("apply", "Enter")
        wait_for(screen, "Apply 1 choice")
        keys("Enter")
        check_studio_and_return()
        empty = wait_for(screen, "No unread mail")
        assert "Triage" in empty and "Mail · pilot" not in empty, empty
        row = message(read(cli, "list"), FERRY)
        assert row["reviewed"] and row["issue"] is None
        keys("a")
        wait_for(screen, "Mail · pilot")
        keys("q")
        reader.exited()
        assert read(cli, "list")["todos"] == state["todos"]
        assert not list((root / "home").glob("mra-reader-*"))
        assert set(inbox.glob("*/*")) == files

        # A note is independent of a triage decision. Only creating the task
        # explicitly from Task may add work in this pass.
        reader.reader = ["env", "NO_COLOR=1", *reader.reader]
        reader.respawn("--vim")
        # Startup skips the now-empty first queue and selects studio.
        assert "X-Context: studio" in pager("Yara Ostelin")
        mono = tmux("capture-pane", "-p", "-e", "-t", "pilot")
        assert not re.search(r"\x1b\[[34][0-8](?:;[0-9;]*)?m", mono), mono
        keys("i")
        wait_for(screen, ": message-note")
        keys("Check the drafx", "C-h", "t", "Enter")
        assert "Yara Ostelin" in pager("X-Note: Check the draft")
        annotated = read(cli, "list")
        row = next(m for m in annotated["messages"] if m.get("note") == "Check the draft")
        assert not row["seen"] and not row["reviewed"] and row["issue"] is None
        assert annotated["todos"] == state["todos"]
        keys("A")
        pager("[Ack]")
        keys("W")
        wait_for(screen, "Apply 1 choice")
        keys("Escape")
        pager("[Ack]")
        keys("l")
        wait_for(screen, "j/k scroll")
        keys("W")
        wait_for(screen, "Apply 1 choice")
        keys("Enter")
        personal = pager("Both can make it")
        assert "X-Context: personal" in personal and "1/2" in personal, personal
        reviewed = message(read(cli, "list"), row["id"])
        assert reviewed["reviewed"] and reviewed["issue"] is None
        keys("Space", "c")
        wait_for(screen, "k previous")
        keys("st", "Enter")
        wait_for(screen, "No unread mail")
        keys("t")
        wait_for(screen, "Tasks  ")
        keys("o")
        wait_for(screen, ": new-task")
        keys("Test reader shortcuts", "Enter")
        wait_for(screen, "saved locally")
        keys("i")
        wait_for(screen, ": note")
        keys("Test multiple projects", "Enter")
        wait_for(screen, "saved locally")
        keys("x")
        wait_for(screen, "✓ Done")
        tasks = read(cli, "list")["todos"]
        assert len(tasks) == len(state["todos"]) + 1
        created = next(t for t in tasks if t["title"] == "Test reader shortcuts")
        assert created["context"] == "studio"
        assert created["completed"] and created["note"] == "Test multiple projects"
        keys("Space", "u")
        wait_for(screen, "Update preview")
        keys(":q", "Enter")
        reader.exited()
        assert set(inbox.glob("*/*")) == files
    finally:
        tmux("kill-server")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument(
        "--expect-min-height", action="store_true", help="Check the optional patched pager layout"
    )
    args = parser.parse_args()
    binary = args.binary.resolve()
    if not shutil.which("neomutt"):
        parser.error("Provide NeoMutt on PATH")
    with tempfile.TemporaryDirectory(prefix="mra-neomutt-", dir="/tmp") as directory:
        root = Path(directory)
        cli = [binary, "prototype", "--dir", root / "home"]
        with database(root, disposable=True) as (db, _):
            run(cli, "migrate", env={**os.environ, **db})
            with serve(cli, db):
                read(cli, "seed")
                read(cli, "samples")
                read(cli, "order-samples")
                terminal(root, cli, args.expect_min_height)
    print(
        "Passed default and Vim NeoMutt browsing, cancellation, review, empty triage, archive and tasks"
    )


if __name__ == "__main__":
    main()
