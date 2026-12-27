#!/usr/bin/env python3
"""Drive the built-in Triage reader in tmux against a synthetic state socket."""

import argparse
import json
import os
import socketserver
import tempfile
import threading
from pathlib import Path

from prototype import run, wait_for


def message(i):
    context = "studio" if i == 7 else "pilot"
    similar = i in (1, 2, 5, 6, 7)
    return {
        "id": str(i),
        "fingerprint": f"{i:064x}",
        "thread": f"thread-{i}",
        "route": "classified",
        "from": "News <news@example.test>" if similar else f"Person {i} <p{i}@example.test>",
        "to": "reader@example.test",
        "cc": "",
        "subject": f"Letter {i}",
        "timestamp": 1797670800 + i,
        "date": f"Sat, 19 Dec 2026 10:00:0{i} +0100",
        "summary": f"Synthetic message {i}",
        "contexts": [context],
        "triage_contexts": [context],
        "reviewed_contexts": [],
        "seen": False,
        "reviewed": False,
        "ignored": False,
        "similar_ignored": similar,
        "similar_example": i == 6,
        "revision": 10 + i,
    }


class Fixture(socketserver.StreamRequestHandler):
    def handle(self):
        envelope = json.loads(self.rfile.readline())
        request = envelope["request"]
        response = {"version": envelope["version"]}
        if request["op"] == "review" and request["message_id"] == self.server.reject_once:
            self.server.reviews.append(request)
            self.server.reject_once = None
            response["error"] = "Synthetic write failure"
        else:
            response["result"] = self.request_result(request)
        self.wfile.write(json.dumps(response).encode() + b"\n")

    def request_result(self, request):
        rows, reviews = self.server.rows, self.server.reviews
        op = request["op"]
        if op in ("list", "archive"):
            context = request.get("context")
            ids = [
                mid for mid in sorted(rows, key=int, reverse=True)
                if context is None or context in rows[mid]["contexts"]
            ]
            return {
                "page": {
                    "generation": len(reviews),
                    "context_filter": True,
                    "context": context,
                    "ids": ids,
                    "total": len(ids),
                },
                "messages": list(rows.values()),
                "todos": [],
                "projects": [],
                "status": {
                    "live": {"similarity": {"enabled": True, "trial": True, "threshold": 0.93}},
                    "automatic": False,
                    "pending": 0,
                    "held": 0,
                    "updates": 0,
                },
            }
        if op == "changes":
            return len(reviews)
        if op == "outbox":
            return []
        if op == "bodies":
            self.server.reads.append(request["ids"])
            if len(request["ids"]) > 1:
                self.server.release.wait()
            return [f"Fixture body {mid}" for mid in request["ids"]]
        reviews.append(request)
        assert op == "review", request
        row = rows[request["message_id"]]
        assert request["revision"] == row["revision"], request
        assert request["context"] in row["triage_contexts"], request
        action = request["line"].split()[0]
        if action == "ignore-similar":
            # Saving a reference is independent of reviewing the message.
            row.update(similar_example=True, similarity_pending=True)
            return {"action": action}
        issue = "PILOT-1" if action in ("needs-reply", "needs-action") else None
        pending = [c for c in row["triage_contexts"] if c != request["context"]]
        row.update(
            reviewed=not pending,
            seen=not pending,
            ignored=action == "ignore",
            issue=issue,
            reviewed_contexts=[*row["reviewed_contexts"], request["context"]],
            triage_contexts=[] if issue or action == "ignore" else pending,
            revision=row["revision"] + 1,
        )
        return {
            "action": action,
            "issue": issue,
            "created": bool(issue),
            "note_pending": bool(issue),
            "request_id": request["request_id"],
        }


def terminal(root, binary, server, scenario, *, editor=None, ui_dir=None):
    env = {
        "HOME": str(root),
        "TMPDIR": str(root),
        "TERM": "xterm-256color",
        "LC_ALL": "C.UTF-8",
        "PATH": os.environ["PATH"],
    }
    if editor:
        env["EDITOR"] = str(editor)
        env["VISUAL"] = "/bin/false"

    def tmux(*args):
        return run(
            ["tmux", "-f", "/dev/null", "-S", root / f"{scenario.__name__}.sock"], *args, env=env
        )

    def screen():
        return tmux("capture-pane", "-p", "-t", "pilot")

    def keys(*args):
        tmux("send-keys", "-t", "pilot", *args)

    # Older tmux versions don't retain pane_dead_status.
    status = root / f"{scenario.__name__}.status"
    tmux(
        "new-session",
        "-d",
        "-x",
        "170",
        "-y",
        "40",
        "-s",
        "pilot",
        "--",
        "/bin/sh",
        "-c",
        '"$@"; echo "$?" > "$0"',
        status,
        binary,
        "prototype",
        "--dir",
        ui_dir or root,
        "ui",
        "--vim",
    )
    try:
        tmux("set-option", "-w", "remain-on-exit", "on")
        scenario(server, screen, keys)
        keys(":q", "Enter")
        wait_for(lambda: tmux("display-message", "-p", "#{pane_dead}"), "1")
        assert status.read_text().strip() == "0", screen()
    finally:
        tmux("kill-server")


def decisions(server, screen, keys):
    def selected(i, *labels):
        view = wait_for(screen, f"Fixture body {i}")
        for label in labels:
            assert label in view, view
        return view

    def row(view, i):
        return next(line for line in view.splitlines() if f"Letter {i}" in line)

    def clear_with(i, badge, *shortcut):
        keys(*shortcut)
        view = wait_for(screen, "Undecided")
        assert f"Fixture body {i}" in view and f"Triage  {i}/6" in view, view
        assert " N " in row(view, i) and badge not in row(view, i), view
        assert not server.reviews, server.reviews

    # Open on the first N, even if the first two rows have default actions.
    selected(3, "Triage  3/6", "Undecided")
    keys("k", "k")
    # The reference suggests Ack. Only matches suggest Ignore.
    view = selected(
        1,
        "Triage  1/6",
        "4 staged",
        "Ignore · default",
        "trial example from news@example.test",
        "cosine ≥ 0.93",
    )
    for i in (1, 2, 5):
        assert " ✓ " in row(view, i) and "[~Ignore]" in row(view, i), view
    assert "[Example]" in row(view, 6) and "[~Ack]" in row(view, 6), view
    assert " ✓ " in row(view, 6) and " N " in row(view, 3), view
    assert "Letter 7" not in view, view
    # Re-opening Triage must not inherit the selected Mail row.
    keys("a")
    archive = wait_for(screen, "Mail · pilot  ")
    assert "/6" in archive and "Letter 7" not in archive, archive
    keys("u")
    selected(3, "Triage  3/6", "Undecided")
    keys("k", "k")
    selected(1, "Ignore · default")
    # A suggested Ignore can be toggled off without a confirmation dialog.
    clear_with(1, "[~Ignore]", "x")
    keys("A")
    selected(2, "Ignore · default")
    keys("k")
    selected(1, "[Ack]")
    clear_with(1, "[Ack]", "A")
    keys("A")
    view = selected(2, "Triage  2/6", "Ignore · default")
    assert "[Ack]" in row(view, 1), view
    keys("j")
    selected(3, "Undecided")
    keys("X")
    view = selected(4, "Triage  4/6")
    assert "[Sender]" in row(view, 3), view
    keys("k")
    selected(3, "Ignore sender")
    clear_with(3, "[Sender]", "X")
    keys("x")
    view = selected(4, "Triage  4/6")
    assert "[Ignore]" in row(view, 3), view
    keys("k")
    selected(3, "[Ignore]")
    clear_with(3, "[Ignore]", "x")
    keys(":ignore", "Enter")
    selected(4)

    # Repeating the exact command clears it. A different action advances.
    keys(":needs-action File claim", "Enter")
    view = selected(5)
    assert "[Action]" in row(view, 4), view
    keys("k")
    selected(4, "Action notes", "File claim")
    clear_with(4, "[Action]", ":needs-action File claim", "Enter")
    keys(":needs-action File claim", "Enter")
    selected(5)
    keys("k")
    selected(4, "Action notes", "File claim")
    keys("R")
    wait_for(screen, ": needs-reply")
    keys("Confirm Friday", "Enter")
    selected(5)
    keys("k")
    selected(4, "Reply instructions", "Confirm Friday")
    # R clears even a reply with instructions. Changing the instructions
    # through the command line replaces the old reply and advances.
    clear_with(4, "[Reply]", "R")
    keys(":needs-reply Confirm Thursday", "Enter")
    selected(5)
    keys("k")
    selected(4, "Reply instructions", "Confirm Thursday")
    keys(":needs-reply Confirm Friday after lunch", "Enter")
    selected(5)
    keys(":clear", "Enter")
    wait_for(screen, "Choice cleared")
    keys("j")
    selected(6, "Acknowledge · default", "Apply keeps the rule")
    clear_with(6, "[~Ack]", "A")
    keys("k")
    selected(5)

    # Change only a summary, so that the refreshed frame is distinguishable.
    server.rows["6"]["summary"] = "Refreshed snapshot"
    keys("r")
    view = wait_for(screen, "Refreshed snapshot")
    assert "Triage  5/6" in view and "4 staged" in view and "Undecided" in view, view
    assert "[~Ignore]" not in row(view, 5), view
    for i, badge in enumerate(("[Ack]", "[~Ignore]", "[Ignore]", "[Reply]"), 1):
        assert " ✓ " in row(view, i) and badge in row(view, i), view
    keys("k")
    view = selected(4, "Reply instructions", "Confirm Friday after lunch")
    assert "File claim" not in view and "Confirm Thursday" not in view, view
    assert not server.reviews, server.reviews

    # Neither staging nor opening the confirmation should commit a review.
    keys("W")
    view = wait_for(screen, "Apply 5 choices · All contexts")
    assert "Enter apply" in view, view
    assert view.count("default from similar mail") == 2, view
    assert view.index("Letter 4") < view.rindex("studio") < view.index("Letter 7"), view
    assert "needs-reply Confirm Friday after lunch" in view and "File claim" not in view, view
    for i in (1, 2, 3, 4):
        assert f"Letter {i}" in view, view
    for i in (5, 6):
        assert f"Letter {i}" not in view, view
    assert not server.reviews, server.reviews
    keys("Escape")
    selected(4, "4 staged", "Confirm Friday after lunch")
    # The explicit command remains local to the selected context.
    keys(":apply", "Enter")
    view = wait_for(screen, "Apply 4 choices · pilot")
    assert "Letter 7" not in view, view
    assert not server.reviews, server.reviews
    keys("Enter")

    # Apply advances to the first message of the next context even with
    # undecided mail left in pilot. A suggested Ignore is still selectable.
    view = selected(7, "Applied 4 choices", "Triage  1/1", "Ignore · default")
    assert "[~Ignore]" in row(view, 7) and "Letter 5" not in view, view
    keys("A")
    view = wait_for(screen, "[Ack]")
    assert "Fixture body 7" in view and "[~Ignore]" not in view, view
    keys("W")
    view = wait_for(screen, "Apply 1 choice · All contexts")
    assert "Letter 7" in view and "acknowledge" in view, view
    assert len(server.reviews) == 4, server.reviews
    keys("Enter")

    # Skip empty contexts and wrap back to pilot. The cleared default stays off.
    view = selected(5, "Applied 1 choice", "Triage  1/2", "Undecided", "Letter 6")
    assert "[~Ignore]" not in view, view
    for i in (1, 2, 3, 4, 7):
        assert f"Letter {i}" not in view, view
    assert [(r["message_id"], r["revision"], r["context"], r["line"]) for r in server.reviews] == [
        ("1", 11, "pilot", "acknowledge"),
        ("2", 12, "pilot", "ignore"),
        ("3", 13, "pilot", "ignore"),
        ("4", 14, "pilot", "needs-reply Confirm Friday after lunch"),
        ("7", 17, "studio", "acknowledge"),
    ], server.reviews
    assert len({r["request_id"] for r in server.reviews}) == 5, server.reviews


def all_contexts(server, screen, keys):
    wait_for(screen, "Fixture body 3")
    keys("A", "C-t")
    wait_for(screen, "Fixture body 7")
    keys(":needs-action Book studio", "Enter")
    wait_for(screen, "Book studio")
    keys("W")
    view = wait_for(screen, "Apply 2 choices · All contexts")
    assert view.index("Letter 3") < view.index("Letter 7"), view
    assert "Book studio" in view and not server.reviews, view
    keys("Escape")
    wait_for(screen, "Fixture body 7")
    # Apply also works from an empty queue, including after a partial failure.
    keys("C-t")
    wait_for(screen, "[personal 0M 0T]")
    keys("u")
    wait_for(screen, "W Apply all")
    keys("W")
    wait_for(screen, "Apply 2 choices")
    server.reject_once = "7"
    keys("Enter")
    view = wait_for(screen, "Confirmed 1 of 2")
    assert "stopped in studio" in view and "W Apply all" in view, view
    assert [(r["context"], r["line"]) for r in server.reviews] == [
        ("pilot", "acknowledge"), ("studio", "needs-action Book studio")
    ]
    keys("W")
    view = wait_for(screen, "Apply 1 choice")
    assert "Letter 3" not in view and "Book studio" in view, view
    keys("Enter")
    wait_for(screen, "[Briefing]")
    assert len(server.reviews) == 3 and server.reviews[1] == server.reviews[2]


def other_defaults(server, screen, keys):
    wait_for(screen, "Fixture body 3")
    keys("A", "W")
    wait_for(screen, "Apply 2 choices")
    # Withdrawing a default in another context blocks the entire confirmation.
    server.rows["7"]["similar_ignored"] = False
    keys("Enter")
    wait_for(screen, "Triage changed in studio")
    assert not server.reviews
    keys("W")
    wait_for(screen, "Apply 1 choice")
    # A new default arriving after the review opened must wait for another W.
    server.rows["7"]["similar_ignored"] = True
    keys("Enter")
    view = wait_for(screen, "Fixture body 7")
    assert "[~Ignore]" in view and len(server.reviews) == 1, view
    keys("W", "Enter")
    wait_for(screen, "[Briefing]")
    assert [r["line"] for r in server.reviews] == ["acknowledge", "ignore"]


def shared(server, screen, keys):
    wait_for(screen, "Fixture body 3")
    keys("A", "C-t")
    wait_for(screen, "[studio 2M 0T]")
    keys("A", "W")
    # Two local acknowledgements but only one global Ignore for the match.
    view = wait_for(screen, "Apply 3 choices")
    assert view.count("Letter 3") == 2 and view.count("Letter 1") == 1, view
    keys("Enter")
    wait_for(screen, "[Briefing]")
    assert [(r["context"], r["line"], r["revision"]) for r in server.reviews] == [
        ("pilot", "ignore", 11), ("pilot", "acknowledge", 13),
        ("studio", "acknowledge", 14),
    ], server.reviews


def no_confirmation(server, screen, keys):
    wait_for(screen, "Fixture body 3")
    keys(":config", "Enter", "navigation", "Enter")
    wait_for(screen, "Navigation saved")
    keys(":ignore-similar", "Enter")
    view = wait_for(screen, "Fixture body 4")
    assert "[~Ack]" in view and not server.rows["3"]["seen"], view
    keys("k", ":unignore-similar", "Enter")
    wait_for(screen, "Clear all trial examples")
    keys("Escape")
    wait_for(screen, "W Apply all")
    keys("W")
    wait_for(screen, "Apply 1 choice")
    assert [r["line"] for r in server.reviews] == ["ignore-similar"]
    keys("Escape")
    wait_for(screen, "W Apply all")
    keys("j", "a")
    wait_for(screen, "Mail · pilot")
    keys(":ignore-similar", "Enter")
    wait_for(screen, "Example saved")
    assert [r["message_id"] for r in server.reviews] == ["3", "4"]
    assert all(not row["seen"] for row in server.rows.values())


def example(server, screen, keys):
    wait_for(screen, "Fixture body 3")
    keys(":ignore-similar", "Enter")
    wait_for(screen, "Mistral")
    assert not server.reviews
    keys("Enter")
    view = wait_for(screen, "Fixture body 4")
    assert "[~Ack]" in view and "[Pending]" in view, view
    row = server.rows["3"]
    assert row["similar_example"] and not row["seen"] and not row["reviewed"]
    row.update(similarity_pending=False, similar_ignored=True)
    keys("r")
    view = wait_for(screen, "[Example]")
    assert " ✓ " in next(r for r in view.splitlines() if "[~Ack]" in r), view
    keys("W")
    view = wait_for(screen, "Apply 1 choice")
    assert "acknowledge" in view and "keep trial example" in view, view
    keys("Escape")
    wait_for(screen, "Fixture body 4")
    assert not row["seen"] and [r["line"] for r in server.reviews] == ["ignore-similar"]
    keys("W")
    wait_for(screen, "Apply 1 choice")
    keys("Enter")
    view = wait_for(screen, "Applied 1 choice")
    assert "Letter 3" not in view and "Letter 4" in view, view
    assert row["seen"] and row["similar_example"] and not row["ignored"]
    assert [r["line"] for r in server.reviews] == ["ignore-similar", "acknowledge"]


def retry(server, screen, keys):
    # A match disappears while the review is open. The entire batch must stop,
    # including the valid first acknowledgement, even with no revision change.
    wait_for(screen, "Fixture body 3")
    keys("k", "k")
    wait_for(screen, "Fixture body 1")
    keys("A")
    wait_for(screen, "Fixture body 2")
    keys("j")
    wait_for(screen, "Fixture body 3")
    keys(":needs-action Check invoice", "Enter")
    wait_for(screen, "[Action]")
    keys(":apply", "Enter")
    view = wait_for(screen, "Apply 3 choices")
    assert "default from similar mail" in view, view
    server.rows["2"]["similar_ignored"] = False
    keys("Enter")
    view = wait_for(screen, "Triage changed")
    assert "2 staged" in view and "[~Ignore]" not in view, view
    assert not server.reviews, server.reviews

    # Only the acknowledgement succeeds. The task must remain editable and
    # retain its idempotency key across refresh and a second confirmation.
    keys(":apply", "Enter")
    view = wait_for(screen, "Apply 2 choices")
    assert "Letter 2" not in view and "needs-action Check invoice" in view, view
    server.reject_once = "3"
    keys("Enter")
    view = wait_for(screen, "Confirmed 1 of 2")
    assert "Synthetic write failure" in view and "1 staged" in view, view
    assert "Letter 1" not in view and "[Action]" in view and "Check invoice" in view, view
    assert [(r["message_id"], r["line"]) for r in server.reviews] == [
        ("1", "acknowledge"),
        ("3", "needs-action Check invoice"),
    ], server.reviews
    failed = server.reviews[1]
    assert failed["request_id"] != server.reviews[0]["request_id"], server.reviews
    keys(":apply", "Enter")
    view = wait_for(screen, "Apply 1 choice · pilot")
    assert "needs-action Check invoice" in view, view
    keys("Enter")
    view = wait_for(screen, "Applied 1 choice")
    assert "Triage  1/1" in view and "Fixture body 2" in view and "Undecided" in view, view
    assert len(server.reviews) == 3 and server.reviews[-1] == failed, server.reviews


def mail_scroll(server, screen, keys):
    wait_for(screen, "Fixture body 3")
    assert server.reads == [["3"]]
    server.release.clear()
    try:
        keys("a")
        # Display order differs from page.ids. Skip ignored, Slack and other-context rows.
        batch = ["5", "8", "2", "4", "10"]
        wait_for(lambda: server.reads, batch)
        archive = wait_for(screen, "Mail · pilot  1/9")
        assert "Letter 7" not in archive, archive
        keys("j")
        wait_for(screen, "Ignored message")
    finally:
        server.release.set()
    keys("j")
    wait_for(screen, "Local Slack post")
    for key, mid in (("j", 5), ("j", 8), ("k", 5), ("j", 8), ("j", 2), ("j", 4)):
        keys(key)
        wait_for(screen, f"Fixture body {mid}")
    # Refill only when there is one warm row left.
    wait_for(lambda: server.reads, ["1"])
    assert server.reads == [["3"], batch, ["1"]], server.reads
    assert not server.reviews and not any(m["seen"] for m in server.rows.values())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="mra-triage-", dir="/tmp") as directory:
        root = Path(directory)
        (root / ".prototype").touch()
        with socketserver.UnixStreamServer(str(root / "state.sock"), Fixture) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                # The live reader sorts by date. Deliberately scramble the wire order.
                for scenario, ids in (
                    (decisions, (4, 7, 2, 5, 3, 6, 1)),
                    (all_contexts, (7, 3)),
                    (other_defaults, (7, 3)),
                    (shared, (3, 1)),
                    (example, (3, 4)),
                    (retry, (3, 2, 1)),
                    (mail_scroll, (3, 6, 9, 5, 8, 2, 4, 7, 10, 1)),
                    (no_confirmation, (3, 4)),
                ):
                    server.rows = {str(i): message(i) for i in ids}
                    server.reads = []
                    server.release = threading.Event()
                    server.release.set()
                    editor = None
                    if scenario == shared:
                        for row in server.rows.values():
                            row.update(contexts=["pilot", "studio"], triage_contexts=["pilot", "studio"])
                    if scenario == no_confirmation:
                        editor = root / "editor"
                        editor.write_text(
                            '#!/bin/sh\nset -eu\ngrep -q "^confirm_ignore_similar: true" "$1"\n'
                            'echo "confirm_ignore_similar: off" > "$1"\n'
                        )
                        editor.chmod(0o700)
                    if scenario == mail_scroll:
                        server.rows["6"].update(ignored=True, triage_contexts=[])
                        server.rows["9"]["slack"] = {
                            "workspace": "Studio",
                            "conversation": "#room",
                            "reason": "Channel",
                            "posts": [
                                dict(author="Pat", time="09:00", text="Local Slack post", own=False)
                            ],
                        }
                    server.reviews = []
                    server.reject_once = None
                    terminal(root, args.binary.resolve(), server, scenario, editor=editor)
            finally:
                server.shutdown()
                worker.join()
    print("Passed editable triage, similarity defaults, context cycling, preflight and retry")


if __name__ == "__main__":
    main()
