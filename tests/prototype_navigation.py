"""Exercise workspace navigation with real tmux and a small command budget."""

import fcntl
import json
import os
import pty
import re
import select
import shutil
import signal
import socketserver
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import uuid
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples/prototype"))
import pilot
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples/pilot"))
import connect
from socket_fixture import BINDING


def check_reader_choice():
    # Installing NeoMutt must not silently change the default in either layout.
    for flags, native in [([], False), (["--builtin"], False), (["--neomutt"], True)]:
        for standalone in (True, False):
            args = ["app", "--profile", "fixture", "--binary", sys.executable, "--session", "codex", *flags]
            if standalone:
                args.append("--standalone")
            with (
                patch.object(sys, "argv", args),
                patch.dict(os.environ),
                patch.object(shutil, "which", return_value="/usr/bin/neomutt"),
                patch.object(connect, "open_reader", return_value=nullcontext((Path("."), ["cli"], ["pilot"], BINDING))),
                patch.object(connect, "workspace") as workspace,
                patch.object(subprocess, "call", return_value=0) as run,
            ):
                workspace.return_value.__enter__.return_value = (lambda *args: None, None, None)
                assert connect.main() == 0
                if standalone:
                    run.assert_called_once_with(["cli", *pilot.reader_args(native, True)])
                else:
                    assert workspace.call_args.kwargs["neomutt"] == native
                    assert workspace.call_args.kwargs["upload_contexts"] == ["pilot"]


def check_sessions(binary, root, mixed):
    """Run the packaged launcher and reader in a real PTY with an offline gateway stand-in."""
    for bad in ("", "Pilot", "--", "../pilot", "pilot;id", "pilot\n", "a" * 33):
        try:
            pilot.validated_views([dict(name=bad, views=["Mail"], default_view="Mail")], {})
        except ValueError:
            continue
        raise AssertionError(bad)

    policies = [
        dict(name=name, views=["Task", "Triage", "Briefing", "Session"], default_view="Task",
             processor="default", triage=True, on_update=False, daily=False)
        for name in ("pilot", "studio")
    ]
    policies.append(dict(
        name="invoices", views=["Mail", "Task", "Ledger", "Briefing", "Calendar"],
        default_view="Ledger", ledger="invoices", processor="default",
        triage=False, on_update=False, daily=False,
    ))
    catalog = []
    routes = {}
    revision = [1, 0]
    for policy in policies:
        name = policy["name"]
        if mixed:
            policy["gdpr-strict"] = name == "pilot"
        enabled = "Session" in policy["views"]
        engines = ["vibe"] if policy.get("gdpr-strict") else ["codex", "vibe"]
        route = "pod" if enabled else "disabled"
        workspace = dict(phase="ready" if enabled else "disabled")
        routes[name] = dict(route=route, providers=engines, workspace=workspace)
        policy["views"] = [v for v in policy["views"] if v != "Session"]
        catalog.append(dict(policy, session_route=route, session_providers=engines,
                            workspace=workspace, catalog_revision=revision))
    if mixed:
        catalog = {"requires": "gdpr-strict", "policies": catalog}
    state = dict(
        messages=[], policies=policies, projects=[],
        status=dict(pending=0, held=0, updates=0, automatic=False),
        planning={
            "today": "2026-12-20", "now": "2026-12-20T10:00", "timezone": "Europe/Berlin",
            "briefing": [{"key": "PILOT-1", "group": "Today", "reason": "Due today"}],
        },
        todos=[dict(key="PILOT-1", title="Desk delivery", priority=2, deadline="2026-12-20",
                    summary="hello\n@private", context="pilot", revision=1,
                    completed=False, sync="local", notes=["private note"], checklist=[])],
    )
    reviews = []
    outboxes = []
    outgoing = {
        "id": "<reply:demo>", "contexts": ["pilot"], "reviewed_contexts": ["pilot"],
        "thread": "demo", "fingerprint": "session-outbox", "route": "confirmation-requested",
        "triage_contexts": [], "date": "Sat, 19 Dec 2026 10:00:00 +0100", "timestamp": 1797670800,
        "subject": "Delivery slot", "cc": "", "to": "desk@example.test", "from": "me@example.test",
        "summary": "Review requested", "seen": True, "reviewed": True, "ignored": False,
        "revision": 7,
        "reply": {
            "id": "6c029d41-a516-4bdb-b070-003b6f5586b7", "source": "", "state": "ready",
            "body": "Friday morning works.", "senders": ["me@example.test"],
        },
    }

    studio_draft = dict(outgoing, id="<reply:studio>", contexts=["studio"],
                        reviewed_contexts=["studio"], subject="Studio reservation",
                        reply=dict(outgoing["reply"], body="Reserve the room."))
    slot = dict(
        outgoing, id="slot@example.test", reply=None, reviewed_contexts=[], seen=False,
        reviewed=False, fingerprint="slot", route="thread", triage_contexts=["pilot"],
        subject="Confirm delivery", similar_ignored=True,
    )
    studio = dict(
        slot, id="studio@example.test", fingerprint="studio", thread="studio",
        contexts=["studio"], triage_contexts=[], similar_ignored=False, seen=True,
        subject="Studio opening",
    )
    bodies = {slot["id"]: "Test delivery slot", studio["id"]: "Open the studio on Tuesday"}
    body_reads = []
    release_studio = threading.Event()
    release_studio.set()
    state["messages"] = [slot, studio]
    state["page"] = {"ids": list(bodies), "total": 2, "generation": outgoing["revision"]}
    decisions = []
    advertised = ["studio"] if mixed else ["pilot", "studio", "invoices"]
    status = {"live": {"settings": True, "installation": "test", "upload_contexts": advertised, "catalog_revision": revision,
                       "workspaces": dict(revision=revision, routes=routes, uploads=advertised)}}
    synced = int(time.time())
    status["live"]["mail_sync"] = dict(checked_at=synced, ok=True, last_success=synced,
                                       interval_seconds=120)
    if mixed:
        status["live"]["fetchmail"] = dict(interval_seconds=90, problem=None, accounts=[
            dict(host="mail.example.test", checked_at=synced, last_success=synced-90, failure="dns")
        ])
    state["status"].update(status)
    settings = dict(
        revision=1,
        config="".join(f'[contexts.{name}]\ndescription="{name}"\n' for name in routes),
    )
    tickets = {}
    connections = []

    class Fixture(socketserver.StreamRequestHandler):
        def handle(self):
            envelope = json.loads(self.rfile.readline())
            request = envelope["request"]
            if request["op"] == "session_control":
                op = request["operation"]
                name = op["context"]
                binding = routes[name]
                if op["op"] == "inspect":
                    result = dict(binding, state="idle")
                else:
                    assert binding["route"] == "pod"
                    assert op["op"] == "open" and op["provider"] in binding["providers"]
                    ticket = str(uuid.uuid4())
                    tickets[ticket] = name, op["provider"]
                    result = dict(state="running", provider=op["provider"],
                                  ticket=ticket, lease=str(uuid.uuid4()))
            elif request["op"] == "get_settings":
                result = settings
            elif request["op"] == "save_settings":
                assert request["revision"] == settings["revision"] == 1
                assert "[contexts.fresh]" in request["config"]
                settings.update(config=request["config"], revision=2)
                policies.append(dict(policies[1], name="fresh"))
                routes["fresh"] = dict(route="disabled", providers=["codex", "vibe"],
                                       workspace=dict(phase="preparing"))
                revision[1] += 1
                state["page"]["generation"] += 1
                result = dict(catalog_changed=True)
            elif request["op"] == "changes":
                result = state["page"]["generation"]
            elif request["op"] == "attachment_downloads":
                result = {"items": []}
            elif request["op"] == "bodies":
                body_reads.extend(request["ids"])
                if studio["id"] in request["ids"]:
                    release_studio.wait(timeout=8)
                result = [bodies[mid] for mid in request["ids"]]
            elif request["op"] == "archive":
                result = state
            elif request["op"] == "review":
                decisions.append((request["context"], request["message_id"], request["line"]))
                row = next(m for m in state["messages"] if m["id"] == request["message_id"])
                row.update(seen=True, reviewed=True, reviewed_contexts=[request["context"]], triage_contexts=[])
                row["revision"] += 1
                state["page"]["generation"] += 1
                result = {}
            elif request["op"] == "outbox":
                outboxes.append(request["context"])
                result = {"pilot": [outgoing], "studio": [studio_draft]}.get(request["context"], [])
            elif request["op"] == "draft":
                reviews.append(request)
                outgoing["reply"]["state"] = "queued"
                outgoing["route"] = "outgoing"
                outgoing["revision"] += 1
                state["page"]["generation"] += 1
                result = {"state": "queued"}
            else:
                result = {"status": status, "capabilities": catalog, "list": state}[request["op"]]
            self.wfile.write(json.dumps(dict(version=envelope["version"], result=result)).encode() + b"\n")

    class Terminal(socketserver.StreamRequestHandler):
        def handle(self):
            header = self.rfile.read(41)
            assert header.startswith(b"MRA1 ")
            name, engine = tickets.pop(header[5:].decode())
            connections.append((name, engine))
            try:
                self.wfile.write(b"OK\n")
                self.wfile.write(f"Ready {name} {engine}".encode())
                while header := self.rfile.read(5):
                    kind, size = struct.unpack("!cI", header)
                    data = self.rfile.read(size)
                    if kind == b"R":
                        continue
                    assert kind == b"I"
                    if b"\x04" in data:
                        return
                    if b"\n" in data or b"\r" in data:
                        (root / "submitted").touch()
                    self.wfile.write(data)
            except (ConnectionResetError, BrokenPipeError):
                return

    class Upload(socketserver.StreamRequestHandler):
        def handle(self):
            header = self.rfile.readline()
            (root / "received").write_bytes(self.rfile.read())
            (root / "upload.json").write_bytes(header)
            self.wfile.write(header)

    bridge = root / "bridge"
    bridge.write_text(f"#!{sys.executable}\n" + r"""
import os,sys,json
from pathlib import Path
if sys.argv[1] == "desktop-transport":
    home = Path(sys.argv[sys.argv.index("--home") + 1])
    for name in ("state.sock", "session.sock", "upload.sock"):
        (home / name).symlink_to(Path(os.environ["FIXTURE"]) / name)
    print(json.dumps(dict(root="gateway-" + "7"*64, installation="test")),flush=True)
    sys.stdin.buffer.read()
else:
    os.execv(os.environ["REAL_BINARY"],[os.environ["REAL_BINARY"], *sys.argv[1:]])
""")
    bridge.chmod(0o700)
    wrapper = root / "tmux"
    wrapper.write_text(r"""#!/bin/sh
if [ "$1" = -S ] && [ "$5" = attach-session ]; then
    [ -z "$MISTRAL_API_KEY" ] && [ -z "$MRASSISTANT_KEYWORDS" ] || exit 1
    printf '%s\n' "$2" > "$FIXTURE/tmux-path.tmp"
    mv "$FIXTURE/tmux-path.tmp" "$FIXTURE/tmux-path"
fi
exec "$REAL_TMUX" "$@"
""")
    wrapper.chmod(0o700)
    config = root / ".config" / "mrassistant"
    config.mkdir(parents=True)
    # Exercise raw Ctrl-Space (NUL) and Ctrl-T, plus a user override.
    shortcuts = "previous_context: Ctrl-Left\nnext_context: Ctrl-Right\n" if mixed else ""
    (config / "navigation.yaml").write_text("context_order: [pilot, invoices]\n" + shortcuts)
    previous, following = (b"\x1b[1;5D", b"\x1b[1;5C") if mixed else (b"\0", b"\x14")
    env = dict(os.environ, HOME=str(root), XDG_CONFIG_HOME=str(config.parent),
               PATH=str(root) + ":" + os.environ["PATH"], FIXTURE=str(root), REAL_TMUX=shutil.which("tmux"),
               TERM="xterm-256color", LC_ALL="C.UTF-8", MISTRAL_API_KEY="no-forward",
               MRASSISTANT_SESSION="codex", MRASSISTANT_KEYWORDS="morning,$(exit 1);")
    env.pop("NO_COLOR", None)
    env["COLORTERM"] = "truecolor"
    env.pop("TMUX", None)
    env["REAL_BINARY"] = str(Path(binary).resolve())
    command = [binary, "app", "--binary", bridge, "--profile", "fixture",
               "--session", "codex" if mixed else "vibe"]
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 35, 200 if mixed else 155, 0, 0))
    with (
        socketserver.UnixStreamServer(str(root / "state.sock"), Fixture) as server,
        socketserver.UnixStreamServer(str(root / "upload.sock"), Upload) as upload,
        socketserver.ThreadingUnixStreamServer(str(root / "session.sock"), Terminal) as relay,
    ):
        relay.daemon_threads = True
        for service in (server, relay, upload):
            threading.Thread(target=service.serve_forever, daemon=True).start()
        client = subprocess.Popen(command, stdin=slave, stdout=slave, stderr=slave, env=env)
        os.close(slave)
        output = bytearray()

        def until(predicate):
            deadline = time.monotonic() + 6
            while not predicate():
                assert client.poll() is None and time.monotonic() < deadline, output[-500:]
                if select.select([master], [], [], 0.03)[0]:
                    output.extend(os.read(master, 65536))

        def tmux(*args):
            sock = (root / "tmux-path").read_text().strip()
            return subprocess.check_output(["tmux", "-S", sock, *args], text=True, env=env).strip()

        def pane(index=0):
            return tmux("capture-pane", "-p", "-J", "-t", f"pilot:0.{index}")

        def focus():
            return tmux("display-message", "-p", "-t", "pilot:",
                        "#{pane_index}:#{window_zoomed_flag}")

        def header():
            text = tmux("display-message", "-p", "-t", "pilot:", "#{E:status-format[0]}")
            return re.sub(r"#\[[^]]*]", "", text)

        def footer():
            return tmux("display-message", "-p", "-t", "pilot:", "#{E:pane-border-format}")

        def briefing_visible():
            view = pane(1)
            return all(part in view for part in (
                "Briefing · All contexts · 1 task", "Due today · 1 ─", "Desk delivery",
            ))

        def upload_picker(context, *, send=False):
            original = focus()
            composer = pane()
            sample = root / "Project files" / "Meeting notes.txt" if send else root / "picker-sample.txt"
            sample.parent.mkdir(exist_ok=True)
            sample.write_bytes(b"fixture\n\x00\xff")
            staged = root / "mrassistant-artifacts" / BINDING / context / "files/uploads" / sample.name
            output.clear()
            os.write(master, b"\x17U")
            until(lambda: f"Upload to {context}".encode() in output and b"Local files" in output)
            if send:
                # Complete the folder and file from Session. Retype the final
                # letter so a mere highlight of "mee" cannot pass as completion.
                os.write(master, b"pro\tmee\t\x08t\r")
            else:
                os.write(master, b"/picker-sample\r\r")
            until(lambda: b"Review 1 file" in output)
            assert not staged.exists() and not (root / "upload.json").exists()
            output.clear()
            if send:
                os.write(master, b"y")
                until(lambda: b"Uploaded" in output and (root / "upload.json").exists())
                request = json.loads((root / "upload.json").read_text())
                assert (request["context"], request["filename"]) == (context, sample.name)
                assert (root / "received").read_bytes() == sample.read_bytes()
            else:
                os.write(master, b"q")
                until(lambda: b"Local files" in output)
            output.clear()
            os.write(master, b"q")
            until(lambda: b"Ctrl-w g" in output)
            assert staged.exists() == send
            assert original == focus() and pane() == composer
            assert not (root / "submitted").exists()

        def check_action_column():
            def column(view):
                return next((row.find("Action   ") for row in view.splitlines() if "From:" in row), -1)

            # At 200 columns the action fits in both layouts, but starts
            # further left in a split. Capture just the reader's output.
            # tmux can legitimately clear the outer terminal on redraw.
            full = column(pane(1))
            assert full > 0 and focus() == "1:1"
            capture = root / "reader-output"
            done = root / "reader-drained"
            tmux("pipe-pane", "-t", "pilot:0.1", f"cat > {capture} && touch {done}")
            try:
                for _ in range(6):
                    for key, body in ((previous, "Open the studio on Tuesday"), (following, "Test delivery slot")):
                        os.write(master, key)
                        until(lambda: body in (view := pane(1)) and column(view) == full)
            finally:
                tmux("pipe-pane", "-t", "pilot:0.1")
            until(done.exists)
            data = capture.read_bytes()
            # Ratatui clears the PTY each time its viewport changes size.
            clears = re.findall(rb"\x1b\[[02]?J", data)
            assert data and not clears, clears

            # Explicitly splitting and restoring must still reflow the reader.
            os.write(master, b"\x17z")
            until(lambda: focus() == "1:0" and 0 < column(pane(1)) < full)
            os.write(master, b"\x17z")
            until(lambda: focus() == "1:1" and column(pane(1)) == full)

        try:
            until(lambda: (root / "tmux-path").exists())
            # Wait for the attach before sending keystrokes.
            until(lambda: tmux("display-message", "-p", "-t", "pilot", "#{session_attached}") == "1")
            # Startup prioritizes the first queue over the configured Task default.
            until(lambda: "Test delivery slot" in pane(1))
            assert footer().count("Sync <1m ago") == 1, footer()
            assert ("! Fetchmail" in footer()) == mixed, footer()
            assert tmux("display-message", "-p", "#{E:@pilot_modes}").count("Outbox") == 1
            top = header()
            assert "Contexts" in top and "[pilot 1M 1T]" in top, top
            assert top.index("pilot") < top.index("invoices") < top.index("studio")
            assert tmux("display-message", "-p", "#{E:@pilot_upload_available}") == ("" if mixed else "1")
            if mixed:
                os.write(master, b"\x17U")  # Pilot has a session but is absent from the allowlist.
            else:
                upload_picker("pilot")
            # The same counts and selected context stay visible while the
            # Session has focus, and when jumping directly to Briefing.
            os.write(master, b"\x1bs")
            until(lambda: focus() == "0:1")
            until(lambda: "Ready pilot vibe" in pane())
            assert footer().count("Sync <1m ago") == 1, footer()
            assert ("! Fetchmail" in footer()) == mixed, footer()
            assert header() == top
            if not mixed:
                upload_picker("pilot", send=True)
            os.write(master, b"\x1bb")
            until(lambda: focus() == "1:1" and briefing_visible())
            assert header() == top
            os.write(master, b"\x1bh")
            until(lambda: focus() == "0:1")
            os.write(master, b"\x1bl")
            until(lambda: focus() == "1:1")
            os.write(master, b"\x1bs")
            until(lambda: focus() == "0:1")
            os.write(master, b"\x17p")
            until(lambda: focus() == "1:1" and "Project name" in pane(1))
            os.write(master, b"\x1bh")
            until(lambda: "Finish or cancel the current edit first" in pane(1))
            assert focus() == "1:1" and "Project name" in pane(1)
            os.write(master, b"\x1b")
            until(lambda: "Project name" not in pane(1))
            assert not (root / "submitted").exists()
            # A similarity default alone must not block workspace exit.
            # Explicit staging and clearing change no mode or context counts.
            os.write(master, b"\x17gtria\r")
            until(lambda: "[~Ignore]" in pane(1))
            assert tmux("show-options", "-gvq", "@pilot_pending") == "0"
            # One burst wraps through studio and invoices back to pilot. Do
            # not load or start a skipped context, or lose the trailing key.
            output.clear()
            os.write(master, previous * 3 + b"A")
            until(lambda: studio["id"] in body_reads
                  or tmux("show-options", "-gvq", "@pilot_pending") == "1")
            assert studio["id"] not in body_reads, body_reads
            assert header() == top and tmux("show-options", "-gvq", "@pilot_view") == "Triage"
            until(lambda: "Confirm delivery" in pane(1))
            os.write(master, b":clear\r")
            until(lambda: tmux("show-options", "-gvq", "@pilot_pending") == "0")
            until(lambda: "Choice cleared" in pane(1))
            # capture-pane can see the final frame ahead of the attached PTY.
            while select.select([master], [], [], 0)[0] and (data := os.read(master, 65536)):
                output.extend(data)
            assert b"Studio opening" not in output and b"Open the studio" not in output
            assert connections == [("pilot", "vibe")]
            os.write(master, b"\x17gtask\r")
            until(lambda: "Desk delivery" in pane(1))
            assert connections == [("pilot", "vibe")]
            # Outbox occupies the reader in the same workspace. Approval stays
            # local and is cancelled by a switch, even when the next key is y.
            if not mixed:
                def review():
                    return pane(1)

                os.write(master, b"\x17O")
                until(lambda: "works." in review())
                assert focus() == "1:1" and outboxes == ["pilot"]
                assert tmux("show-options", "-gvq", "@pilot_view") == "Outbox"
                assert tmux("display-message", "-p", "-t", "pilot:", "#{window_index}") == "0"
                assert header() == top and "desk@example.test" in review()
                os.write(master, b"/morning\r")
                until(lambda: "Match 1 of 1" in review())
                assert "me@example.test" in review() and "Delivery" in review()
                os.write(master, b"l")
                until(lambda: "Message  1/1" in review())
                os.write(master, b"?")
                until(lambda: "Contact preferences" in review())
                os.write(master, b"y?")
                until(lambda: "Message  1/1" in review())
                assert not reviews
                os.write(master, b"h")
                until(lambda: "j/k Move" in review())
                os.write(master, b"s")
                until(lambda: "y send now" in review())
                os.write(master, b"\r\x1b[200~y\x1b[201~\x1b")
                until(lambda: "Refresh" in review())
                assert not reviews
                os.write(master, b"d")
                until(lambda: "y discard" in review())
                os.write(master, following + b"y")
                # The tmux header can change just before the reader paints.
                until(lambda: "[invoices " in header() and "No tasks here" in (view := pane(1))
                      and "Friday" not in view)
                assert not reviews and tmux("show-options", "-gvq", "@pilot_view") == "Task"
                os.write(master, previous)
                until(lambda: header() == top and "Test delivery slot" in pane(1))
                assert tmux("show-options", "-gvq", "@pilot_view") == "Triage"
                os.write(master, b"\x17gout\r")
                until(lambda: "works." in review())
                os.write(master, b"y")
                assert not reviews
                os.write(master, b"s")
                until(lambda: "y send now" in review())
                os.write(master, b"y")
                until(lambda: "Queued" in review())
                assert len(reviews) == 1
                assert reviews[0]["action"] == "send" and reviews[0]["revision"] == 7
                assert reviews[0]["id"] == outgoing["reply"]["id"]
                os.write(master, b"//desk")
                until(lambda: "// desk" in pane(1))
                os.write(master, b"\r")
                until(lambda: "Desk delivery" in pane(1) and "Global search" not in pane(1))
                assert len(reviews) == 1 and not (root / "submitted").exists()
            os.write(master, b" i")
            until(lambda: "pilot-vibe-pilot" in tmux("list-buffers"))
            staged = tmux("show-buffer", "-b", "pilot-vibe-pilot")
            assert "PILOT-1" in staged and "Desk delivery" in staged
            assert "hello" not in staged and "private" not in staged
            assert "Desk delivery" not in pane()
            if mixed:
                # Switching contexts must discard the protected staging buffer
                # before the ordinary Codex context becomes available.
                assert connections == [("pilot", "vibe")]
                assert "Vibe" in tmux("display-message", "-p", "#{E:@pilot_modes}")
                os.write(master, b"\x17gst\r")
                until(lambda: focus() == "1:1" and "Reserve the room." in pane(1))
                assert "Codex" in tmux("display-message", "-p", "#{E:@pilot_modes}")
                assert "pilot-vibe-pilot" not in tmux("list-buffers")
                upload_picker("studio")
                assert connections == [("pilot", "vibe")]
                os.write(master, b"\x1bh")
                until(lambda: "Ready studio codex" in pane())
                assert connections[-1] == ("studio", "codex")
                os.write(master, b"\x17P\x17]\x17gpi\r")
                until(lambda: focus() == "1:1" and "Test delivery slot" in pane(1))
                assert "Desk delivery" not in tmux("capture-pane", "-p", "-t", "parked-studio")
                os.write(master, b"t")
                until(lambda: "Desk delivery" in pane(1))
                os.write(master, b" i")
                until(lambda: "pilot-vibe-pilot" in tmux("list-buffers"))
            until(lambda: focus() == "0:1" and "Ready pilot vibe" in pane()
                  and tmux("show-options", "-pqv", "-t", "pilot:0.0", "@pilot_attached") == "1")
            os.write(master, b"\x17P")
            until(lambda: "Desk delivery" in pane())
            assert "private note" not in pane() and "@private" not in pane()
            assert "pilot-vibe-pilot" not in tmux("list-buffers")
            if not mixed:
                os.write(master, b"\x17gudi\r")
                output.clear()
                # No triage or history yet. The session-only draft wins
                # over Task. Opening from a split keeps the same layout.
                until(lambda: focus() == "1:1" and "Reserve the room." in review())
                assert outboxes[-1] == "studio" and "Friday" not in review()
                os.write(master, b"t\x1bs")
                until(lambda: focus() == "0:1" and "Ready studio vibe" in pane())
                assert connections[-1] == ("studio", "vibe")
                assert "Desk delivery" not in pane()
                os.write(master, b"\x17z")
                until(lambda: focus() == "0:0")
                layout = tmux("display-message", "-p", "-t", "pilot:0", "#{window_layout}")
                os.write(master, b"\x17O")
                until(lambda: focus() == "1:0" and "Reserve the room." in review())
                os.write(master, b"\x1bh")
                until(lambda: focus() == "0:0")
                os.write(master, b"\x1bl")
                until(lambda: focus() == "1:0")
                assert tmux("display-message", "-p", "-t", "pilot:0", "#{window_layout}") == layout
                os.write(master, b"\x17z")
                until(lambda: focus() == "1:1")
                os.write(master, b"\x1bs")
                until(lambda: focus() == "0:1")
            session = "pilot" if mixed else "studio"
            before = len(connections)
            tmux("send-keys", "-t", "pilot:0.0", "C-u", "C-d")
            until(lambda: "The session changed" in pane())
            if mixed:
                os.write(master, b"\x17R")
            else:
                # Alt-h also starts an exited, previously parked terminal.
                os.write(master, b"\x1bl")
                until(lambda: focus() == "1:1")
                os.write(master, b"\x1bh")
                until(lambda: focus() == "0:1")
            until(lambda: len(connections) > before and f"Ready {session} vibe" in pane())
            assert connections[-1] == (session, "vibe")
            # Move the reader and its paired session to the next queue,
            # without sending keys to either model.
            if not mixed:
                os.write(master, b"\x17gpi\r")
                until(lambda: tmux("show-options", "-gvq", "@pilot_context") == "pilot")
            studio_pane = tmux("display-message", "-p", "-t", "parked-studio", "#{pane_id}")
            pilot_pane = tmux("display-message", "-p", "-t", "pilot:0.0", "#{pane_id}")
            os.write(master, b"\x17gtria\r")
            until(lambda: "Confirm delivery" in pane(1))
            # A new message supersedes the remembered Studio view.
            studio.update(seen=False, triage_contexts=["studio"])
            state["page"]["generation"] += 1
            os.write(master, b"r")
            until(lambda: "studio 1M" in header())
            top = header()
            # Cross the invoices ledger in both directions. Hold the first
            # studio read so a mismatched heading is observable without sleeps.
            assert studio["id"] not in body_reads
            output.clear()
            release_studio.clear()
            try:
                os.write(master, previous * 2 + following)
                until(lambda: studio["id"] in body_reads)
                if "[studio " in header():
                    view = pane(1)
                    assert "Confirm delivery" not in view and "Test delivery slot" not in view
                # A shortcut already waiting on the reader's PTY when the
                # body arrives supersedes that result. Keep the following A.
                tmux("send-keys", "-t", "pilot:0.1", "C-Right" if mixed else "C-t", "A")
            finally:
                release_studio.set()
            # tmux publishes @pilot_pending before drawing the staged action.
            # Check the action and its message in the same completed frame.
            until(lambda: tmux("show-options", "-gvq", "@pilot_pending") == "1"
                  and header() == top and "Test delivery slot" in (view := pane(1))
                  and "Action   Acknowledge" in view)
            os.write(master, b":clear\r")
            until(lambda: "Choice cleared" in pane(1))
            while select.select([master], [], [], 0)[0] and (data := os.read(master, 65536)):
                output.extend(data)
            assert b"Studio opening" not in output and b"Open the studio" not in output
            os.write(master, previous * 2 + following)
            until(lambda: "[studio " in header() and "Open the studio on Tuesday" in pane(1))
            assert tmux("show-options", "-gvq", "@pilot_view") == "Triage"
            os.write(master, previous * 2)
            until(lambda: header() == top and "Test delivery slot" in pane(1))
            assert tmux("show-options", "-gvq", "@pilot_view") == "Triage"
            if mixed:
                check_action_column()
            os.write(master, b"AW")
            until(lambda: "Enter apply" in pane(1))
            assert not decisions and tmux("show-options", "-gvq", "@pilot_context") == "pilot"
            os.write(master, b"\r")
            # The workspace can resize and repaint between captures. Check
            # the selected message and its body together in a single frame.
            until(lambda: "Open the studio on Tuesday" in (view := pane(1))
                  and "Studio opening" in view and "Confirm delivery" not in view)
            assert decisions == [("pilot", slot["id"], "acknowledge")]
            assert tmux("show-options", "-gvq", "@pilot_view") == "Triage"
            assert tmux("show-options", "-gvq", "@pilot_context") == "studio"
            assert tmux("show-options", "-gvq", "@pilot_pending") == "0"
            assert tmux("display-message", "-p", "-t", "pilot:0.0", "#{pane_id}") == studio_pane
            assert tmux("display-message", "-p", "-t", "pilot:0.1", "#{pane_active}") == "1"
            provider = "Codex" if mixed else "Vibe"
            assert provider in tmux("display-message", "-p", "#{E:@pilot_modes}")
            assert ("studio", provider.lower()) in connections
            # The last Apply opens the global briefing in the same workspace.
            os.write(master, b"AW")
            until(lambda: "Enter apply" in pane(1))
            assert tmux("show-options", "-gvq", "@pilot_context") == "studio"
            os.write(master, b"\r")
            until(briefing_visible)
            assert decisions[-1] == ("studio", studio["id"], "acknowledge")
            assert tmux("show-options", "-gvq", "@pilot_view") == "Briefing"
            assert tmux("show-options", "-gvq", "@pilot_context") == "studio"
            assert tmux("display-message", "-p", "-t", "pilot:0.0", "#{pane_id}") == studio_pane
            assert tmux("display-message", "-p", "-t", "pilot:0.1", "#{pane_active}") == "1"
            # Only opening the task swaps to its own context. Esc restores
            # both the original session pane and the Briefing selection.
            os.write(master, b"l")
            until(lambda: "Esc returns to Briefing" in pane(1))
            assert tmux("show-options", "-gvq", "@pilot_context") == "pilot"
            assert tmux("display-message", "-p", "-t", "pilot:0.0", "#{pane_id}") == pilot_pane
            os.write(master, b"\x1b")
            # A pane swap resizes the reader. Check the task and heading
            # in one capture after the original session and focus return.
            until(lambda: tmux("show-options", "-gvq", "@pilot_context") == "studio"
                  and tmux("display-message", "-p", "-t", "pilot:0.0", "#{pane_id}") == studio_pane
                  and focus() == "1:1" and briefing_visible())
            # Global search from Briefing must select the task in its own
            # context without sending text to either session.
            os.write(master, b"//private note\r")
            until(lambda: "Esc returns to Briefing" in pane(1))
            assert tmux("show-options", "-gvq", "@pilot_context") == "pilot"
            assert not (root / "submitted").exists()
            os.write(master, b"\x1b")
            until(briefing_visible)
            assert tmux("show-options", "-gvq", "@pilot_context") == "studio"
            # Sessionless contexts use a parked pane for stable context ordering.
            # Enter from a split Session. Escape and layout keys keep reader focus.
            os.write(master, b"\x17o\x17z")
            until(lambda: focus() == "0:0")
            os.write(master, b"\x17ginv\r")
            until(lambda: tmux("show-options", "-gvq", "@pilot_context") == "invoices")
            until(lambda: focus() == "1:1")
            assert "Session" not in tmux("display-message", "-p", "#{E:@pilot_modes}")
            assert not tmux("display-message", "-p", "#{E:@pilot_upload_available}")
            os.write(master, b"\x17U\x1bh\x1bs\x17o\x17z\x17gstu")
            until(lambda: tmux("show-options", "-gvq", "@pilot_pick") == "Context/studio")
            os.write(master, b"\x1b")
            until(lambda: not tmux("show-options", "-gvq", "@pilot_pick"))
            assert focus() == "1:1"
            assert tmux("show-options", "-gvq", "@pilot_context") == "invoices"
            # Context shortcuts use the local order, even while typing in
            # Session. Jumping to a sessionless context restores the reader.
            os.write(master, following)
            until(lambda: tmux("show-options", "-gvq", "@pilot_context") == "studio")
            # With no triage, restore the actual foreground Session.
            until(lambda: focus() == "0:1")
            os.write(master, previous)
            until(lambda: focus() == "1:1" and tmux("show-options", "-gvq", "@pilot_context") == "invoices")
            assert all(name != "invoices" for name, _ in connections)
            if mixed:
                # The actual Add New Context action must leave the reader,
                # tmux panes and a connected terminal intact. A preparing
                # context must wait for the service before requesting a ticket.
                os.write(master, following)
                until(lambda: focus() == "0:1" and "Ready studio codex" in pane()
                      and tmux("show-options", "-pqv", "-t", "pilot:0.0", "@pilot_attached") == "1")
                os.write(master, b"\x1bl")
                until(lambda: focus() == "1:1")
                reader_pane = tmux("display-message", "-p", "-t", "pilot:0.1", "#{pane_id}")
                before = list(connections)
                os.write(master, b":config\rcontexts\r\r")
                until(lambda: "Context name" in pane(1))
                os.write(master, b"fresh\r")
                until(lambda: "Settings updated" in pane(1) and "fresh" in header())
                assert tmux("display-message", "-p", "-t", "pilot:0.1", "#{pane_id}") == reader_pane
                assert tmux("display-message", "-p", "-t", "pilot:0.0", "#{pane_id}") == studio_pane
                assert tmux("show-options", "-pqv", "-t", "pilot:0.0", "@pilot_attached") == "1"
                os.write(master, b"\x17gfre\r")
                until(lambda: tmux("show-options", "-gvq", "@pilot_context") == "fresh")
                os.write(master, b"\x1bh")
                until(lambda: "Preparing workspace" in pane())
                assert connections == before
                routes["fresh"].update(route="pod", workspace=dict(phase="ready", git="pending"))
                revision[0] += 1
                advertised.append("fresh")
                state["page"]["generation"] += 1
                until(lambda: "Ready fresh codex" in pane())
                assert connections == before + [("fresh", "codex")]
            os.write(master, b"\x17d")
            # Drain the final true-colour redraw so a full PTY cannot stall detach.
            deadline = time.monotonic() + 5
            while client.poll() is None and time.monotonic() < deadline:
                if select.select([master], [], [], 0.05)[0]:
                    try:
                        if not os.read(master, 65536):
                            break
                    except OSError:
                        break
            assert client.wait(timeout=5) == 0
            assert not (root / "submitted").exists()
        finally:
            os.close(master)
            if client.poll() is None:
                client.terminate()
                client.wait(timeout=5)
            server.shutdown()
            relay.shutdown()
            upload.shutdown()


def check_copy(tmux, root, env, host):
    """Drive an attached tmux client with SGR mouse events and real prefix keys."""
    path = root / "clipboard"
    sock = tmux("display-message", "-p", "#{socket_path}")
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 35, 135, 0, 0))
    with subprocess.Popen(
        ["tmux", "-S", sock, "attach-session", "-t", "pilot"],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=env,
    ) as client:
        os.close(slave)
        output = bytearray()

        def until(predicate):
            deadline = time.monotonic() + 5
            while not predicate():
                if select.select([master], [], [], 0.05)[0]:
                    output.extend(os.read(master, 65536))
                assert time.monotonic() < deadline, (
                    path.read_bytes()[:120] if path.exists() else "no clipboard output"
                )

        def copied(expected):
            until(lambda: path.exists() and expected in path.read_bytes())
            text = path.read_bytes()
            path.unlink()
            return text

        def layout():
            return tmux("display-message", "-p", "#{pane_index} #{window_zoomed_flag}")

        def pick():
            return tmux("show-options", "-gvq", "@pilot_pick")

        def tab_positions():
            # Ask tmux to expand the real formats, retaining spaces and
            # omitting only the style/list controls.
            def bar(name):
                text = tmux("display-message", "-p", "|#{E:" + name + "}|")
                return re.sub(r"#\[[^]]*]", "", text)

            top = bar("status-format[0]")
            bottom = bar("pane-border-format")
            return (top.index("department-00"), bottom.index("Triage"), len(top), len(bottom))

        try:
            until(lambda: tmux("display-message", "-p", "#{session_attached}") == "1")
            until(lambda: "reader Grüße screen-256color truecolor needle" in tmux("capture-pane", "-p"))
            until(lambda: b"Ctrl-w g" in output)
            assert tmux("show-options", "-gv", "prefix") == "C-w"
            for table in ("root", "pilot-select"):
                assert not re.search(r"\bF[23]\b", tmux("list-keys", "-T", table))
            assert "Contexts" in tmux("display-message", "-p", "#{E:status-format[0]}")
            assert "Modes" in tmux("display-message", "-p", "#{E:@pilot_modes}")
            # The previous prefix passes straight through, and doubling the new
            # one delivers one literal Ctrl-w, even with no gap between keys.
            received = root / "codex.reader.input"
            os.write(master, b"\x02\x17\x17")
            until(lambda: received.exists() and received.read_bytes() == b"\x02\x17")
            # Reader signals are sent only by workspace shortcuts. F6 and
            # F7 from the keyboard cannot start actions in the reader.
            os.write(master, b"\x1b[17~\x1b[18~\x17u")
            until(lambda: received.read_bytes().endswith(b"\x1b[17~"))
            assert received.read_bytes() == b"\x02\x17\x1b[17~"
            assert "#161616" in tmux("show-options", "-gv", "status-style")
            assert "#99d5ff" in tmux("show-options", "-gv", "status-format[0]")
            assert "xterm-256color:RGB" in tmux("show-options", "-sv", "terminal-features")
            os.write(master, b"\x17o")
            until(lambda: layout() == "0 1")
            composer = tmux("capture-pane", "-p")
            assert "work Grüße" in composer and "needle" not in composer
            # Opening and cancelling the local browser passes the literal
            # destination and consumes all keys outside the provider PTY.
            output.clear()
            os.write(master, b"\x17U")
            until(lambda: b"Upload to department-00-inbox" in output and host.encode() in output)
            output.clear()
            os.write(master, b"q")
            until(lambda: b"Ctrl-w g" in output)
            assert (root / "codex.work.input").read_bytes() == b"" and layout() == "0 1"
            positions = tab_positions()
            os.write(master, b"\x17gdepartment-05")
            until(lambda: pick() == "Context/department-05-inbox")
            assert tab_positions() == positions
            os.write(master, b"\x03\x17gtask")
            until(lambda: tmux("show-options", "-gvq", "@pilot_prefix") == "task" and pick() == "Mode/Task")
            os.write(master, b"\t")
            until(lambda: pick() == "Context/task")
            assert tab_positions() == positions
            os.write(master, b"\x1b")
            until(lambda: not pick())
            for name, enabled in (("orders", False), ("department-00-inbox", True)):
                tmux("set-option", "-g", "@pilot_context", name)
                output.clear()
                os.write(master, b"\x17?")
                until(lambda: b"Close workspace" in output)
                assert b"Workspace" in output and b"Ctrl-w then" in output
                assert (b"Upload local files" in output) == enabled
                # Wait for tmux to redraw after dismissing the menu. A timed
                # pause can send the next selection while help still has focus.
                output.clear()
                os.write(master, b"\x1b")
                until(lambda: b"Ctrl-w g" in output)
            os.write(master, b"\x17g07-inb")
            until(lambda: pick() == "Context/department-07-inbox")
            assert tab_positions() == positions
            os.write(master, b"\x1b")
            until(lambda: not pick())
            # An ambiguous name matches a mode before the context. Tab
            # and j/k cycle over just the matching entries across both bars.
            os.write(master, b"\x17gmai")
            until(lambda: pick() == "Mode/Mail")
            for key, expected in (
                (b"\t", "Context/mailing"), (b"k", "Mode/Mail"), (b"j", "Context/mailing")
            ):
                os.write(master, key)
                until(lambda: pick() == expected)
            os.write(master, b"\x03")
            until(lambda: not pick())
            # No Ledger in this context. Invalid Enter must stay in the
            # selector and never submit text in the active session.
            os.write(master, b"\x17gledg\r")
            until(lambda: pick() == "Context/")
            os.write(master, b"\x03")
            until(lambda: not pick())
            assert tmux("capture-pane", "-p") == composer
            os.write(master, b"\x17o")
            until(lambda: layout() == "1 1")
            assert tmux("show-options", "-gv", "mouse") == "on"
            assert tmux("show-options", "-sv", "set-clipboard") == "off"
            # The second row keeps the context strip away from the first
            # result. Short screens get the row back on resize.
            for height, rows in [(35, "2"), (24, "on"), (35, "2")]:
                fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", height, 135, 0, 0))
                client.send_signal(signal.SIGWINCH)
                until(lambda: tmux("show-options", "-gv", "status") == rows)
            # Two status rows above the pane. Even a mouse-aware TUI must
            # allow a left drag to select just the first word.
            os.write(master, b"\x1b[<0;1;3M\x1b[<32;2;3M\x1b[<32;6;3M\x1b[<0;6;3m")
            assert copied(b"reader") == b"reader"
            os.write(master, b"\x17[0vllllly")
            assert copied(b"reader") == b"reader"
            os.write(master, b"\x17Y")
            assert b"Gr\xc3\xbc\xc3\x9fe" in copied(b"reader")
            os.write(master, b"\x17z")
            until(lambda: tmux("display-message", "-p", "#{window_zoomed_flag}") == "0")
            os.write(master, b"\x1b[<0;1;3M\x1b[<32;2;3M\x1b[<32;4;3M\x1b[<0;4;3m")
            assert copied(b"work") == b"work"
            assert tmux("display-message", "-p", "#{pane_in_mode}") == "0"
            previous = layout()
            os.write(master, b"\x17o")
            until(lambda: layout() != previous)
            assert layout().endswith(" 0")
            os.write(master, b"\x17gtask\r")
            until(lambda: tmux("show-options", "-pqv", "-t", "pilot:0.1", "@pilot_choice") == "Mode/Task")
            assert not pick() and not tmux("show-options", "-gvq", "@pilot_go")

            tmux("set-option", "-g", "@pilot_pending", "1")
            os.write(master, b"\x17d")
            until(lambda: b"Discard staged triage actions" in output)
            before = layout()
            os.write(master, b"n\x17o")
            until(lambda: layout() != before)
            assert client.poll() is None
            output.clear()
            os.write(master, b"\x17d")
            until(lambda: b"Discard staged triage actions" in output)
            os.write(master, b"y")
            assert client.wait(timeout=5) == 0
        finally:
            client.terminate()
            os.close(master)


def check_settings():
    destinations = {"pilot": ("Session",), "locked": ("Mail",)}
    assert pilot.upload_destinations(None, destinations, ["pilot"]) == ()
    for bad in (None, "pilot", ["pilot", 1], ["pilot", "bad;name"], ["pilot"] * 33):
        assert pilot.upload_destinations("fixture", destinations, bad) == ()
    assert pilot.upload_destinations("fixture", destinations, ["absent", "locked", "pilot"]) == ("pilot",)
    policy = dict(name="pilot", views=["Task", "Session"], default_view="Task")
    with patch.object(subprocess, "check_output", return_value=json.dumps([policy])) as run:
        pilot.workspace_views(["cli"], {})
        assert run.call_args.args[0] == ["cli", "capabilities", "--workspace"]
    for bad in (
        {"requires": "future", "policies": [policy]},
        {"requires": "gdpr-strict", "policies": [policy]},
        [dict(policy, **{"gdpr-strict": "false"})],
        [dict(policy, gdpr_strict=True)],
    ):
        with patch.object(subprocess, "check_output", return_value=json.dumps(bad)):
            try:
                pilot.workspace_views([], {})
            except ValueError:
                continue
            raise AssertionError(bad)
    policy["gdpr-strict"] = True
    with patch.object(subprocess, "check_output", return_value=json.dumps([policy])):
        try:
            with pilot.workspace(None, []):
                raise AssertionError("Unexpected offline session")
        except ValueError as error:
            assert "Vibe" in str(error)
    # A fresh catalog needs neither the Codex executable nor access to Vibe.
    views = {"misc": ("Triage", "Mail"), "invoices": ("Ledger",), "orders": ("Ledger",)}
    for session in ("codex", "vibe"):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(pilot, "workspace_views", return_value=(views, "Triage", set())),
            patch.object(shutil, "which", return_value=None),
            pilot.workspace(Path(tmp), [sys.executable, "-c", "import time; time.sleep(20)"],
                            session=session) as (tmux, _, _),
        ):
            commands = tmux("list-panes", "-a", "-F", "#{pane_start_command}")
            assert commands.count("Session unavailable") == len(views)
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "navigation.conf"
        pilot.navigation(config, "%0", True, {"pilot": ("Task", "Session")})
        assert "fg=#" not in config.read_text() and "bg=#" not in config.read_text()
        assert "Upload local files" not in config.read_text()
    with patch.object(sys, "platform", "darwin"):
        commands = []
        pilot.configure_copy(lambda *args: commands.append(args), {}, False)
        assert ("set-option", "-s", "copy-command", "/usr/bin/pbcopy") in commands
        assert not any("mouse" in cmd for cmd in commands)
    with patch.object(sys, "platform", "linux"):
        assert pilot.clipboard_command({}) is None
        with patch.object(shutil, "which", return_value="/usr/bin/wl-copy"):
            assert pilot.clipboard_command({"WAYLAND_DISPLAY": "wayland-0"}) == "wl-copy"


def main():
    check_reader_choice()
    check_settings()
    if len(sys.argv) > 1:
        for mixed in (False, True):
            with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
                check_sessions(Path(sys.argv[1]).resolve(), Path(tmp), mixed)
    names = [f"department-{i:02}-inbox" for i in range(8)]
    standard = ("Triage", "Mail", "Task", "Briefing", "Calendar", "Session")
    views = dict.fromkeys(names, standard)
    views["orders"] = ("Mail", "Task", "Ledger", "Briefing", "Calendar", "Session")
    views["mailing"] = standard[1:]
    views["task"] = standard
    run = subprocess.check_output

    def limited(argv, **kwargs):
        if argv[0] == "tmux":
            size = sum(len(os.fsencode(arg)) + 1 for arg in argv)
            assert size < 4608, (argv[5], size)
            assert not any("needle" in arg for arg in argv)
        return run(argv, **kwargs)

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        stub = root / "codex"
        stub.write_text(r"""#!/bin/sh
if [ "$1" = terminal ]; then
    label=work
else
    label=reader
    printf '%s' "$MRASSISTANT_KEYWORDS" > "$0.terms"
fi
stty raw -echo
printf '\033[?1002h\033[?1006h%s Grüße %s %s %.6s' "$label" "$TERM" "$COLORTERM" "$MRASSISTANT_KEYWORDS"
exec cat > "$0.$label.input"
""")
        stub.chmod(0o700)
        env = dict(os.environ, HOME=tmp, PATH=tmp + os.pathsep + os.environ["PATH"])
        # A long keyword list including shell syntax, with a final tmux
        # command separator, must not become part of a tmux command line.
        keywords = ",".join(["needle" + "x" * 74] * 32 + ["$(exit 1);"])
        env.update(TERM="xterm-256color", COLORTERM="24bit", LC_ALL="C.UTF-8", MRASSISTANT_KEYWORDS=keywords)
        env.pop("NO_COLOR", None)
        env.pop("TMUX", None)
        def fixture_views(cli, env, routes, installation):
            routes.update(dict.fromkeys(views, ("codex", "vibe")))
            return views, "Triage", set()

        # Exercise multiple session batches, including their pane ID output.
        cli = [str(stub), "x" * 600]
        host = "fixture's $(echo WRONG) #{session_name}"
        with (
            patch.object(
                pilot, "clipboard_command", return_value=f"cat > {root}/clipboard"
            ),
            patch.object(pilot, "workspace_views", side_effect=fixture_views),
            patch.object(pilot, "relay_command", return_value=[str(stub), "terminal"]),
            patch.object(subprocess, "check_output", limited),
            pilot.workspace(root, cli, env, vim=True, remote=host, upload_contexts=names) as (tmux, _, _),
        ):
            check_copy(tmux, root, env, host)
            assert (root / "codex.terms").read_text() == keywords
            assert len(tmux("list-sessions").splitlines()) == len(views)
            assert "department-07-inbox" in tmux(
                "show-options", "-gv", "status-format[0]"
            )
            assert len(tmux("show-options", "-gv", "@pilot_step_j")) > 8192
            keys = tmux("list-keys", "-T", "pilot-select")
            assert "C-h" in keys and "Enter" in keys and "@pilot_match" in keys
            tmux("set-option", "-g", "@pilot_pick", "Context/")
            tmux("set-option", "-g", "@pilot_prefix", "ord")
            assert (
                tmux("display-message", "-p", "#{E:@pilot_match}") == "Context/orders"
            )


if __name__ == "__main__":
    main()
