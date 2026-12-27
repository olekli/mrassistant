#!/usr/bin/env python3
"""Use real tmux, a local reader fixture and an unrelated, untrusted terminal."""

import contextlib
import fcntl
import json
import os
import pty
import select
import socketserver
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "examples" / p) for p in ("prototype", "pilot")]
import pilot
import context_session as ui


def key():
    return str(uuid.uuid4())


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


CATALOG = [
    {
        "name": "demo",
        "default_view": "Triage",
        "views": ["Triage", "Mail", "Task"],
        "session_route": "pod",
        "session_providers": ["codex", "vibe"],
    },
    {
        "name": "second",
        "default_view": "Mail",
        "views": ["Mail", "Task"],
        "session_route": "pod",
        "session_providers": ["vibe"],
    },
]


class State:
    def __init__(self):
        self.items = {}
        self.tickets = {}
        self.input = []
        self.size = []
        self.opens = []
        self.receipts = []
        self.row = dict(
            id=key(),
            kind="git",
            provider="codex",
            created="2026-01-01",
            state="pending",
            sha256="2" * 64,
            details=dict(diff="+one\n+two\n", summary="Synthetic change"),
        )
        self.lock = threading.Lock()

    def apply(self, args):
        name = args["context"]
        item = self.items.setdefault(
            name, dict(state="idle", providers=["codex", "vibe"], route="pod")
        )
        op = args["op"]
        if op == "inspect":
            return item
        if op == "reviews":
            return {"items": [self.row]}
        if op == "detail":
            assert args["id"] == self.row["id"]
            return self.row
        if op == "review":
            assert args["id"] == self.row["id"] and args["sha256"] == self.row["sha256"]
            self.receipts.append(args)
            self.row["state"] = "approved" if args["approve"] else "rejected"
            return self.row
        if op == "stop":
            assert args["lease"] == item["lease"]
            item.update(state="closed", connected=False)
            return item
        assert op == "open"
        self.opens.append(args)
        if args["provider"] != item.get("provider", args["provider"]):
            assert item["state"] == "closed" and args["switch_from"] == item["lease"]
        if item["state"] != "running":
            item.update(lease=key(), provider=args["provider"], state="running", connected=False)
            item["expires"] = stamp(time.time() + (255 if args["provider"] == "codex" else 3600))
        if item.get("connected"):
            assert args["takeover"] == item["connection"]
        ticket = key()
        self.tickets[ticket] = name
        return dict(item, ticket=ticket)


class Reader(socketserver.StreamRequestHandler):
    def handle(self):
        message = json.loads(self.rfile.readline())
        assert message["version"] == 7 and message["request"]["op"] == "session_control"
        with self.server.state.lock:
            data = self.server.state.apply(message["request"]["operation"])
            self.wfile.write(json.dumps(dict(version=7, result=data)).encode() + b"\n")


class Untrusted(socketserver.StreamRequestHandler):
    def handle(self):
        state = self.server.state
        data = self.rfile.read(41)
        assert data[:5] == b"MRA1 "
        with state.lock:
            context = state.tickets.pop(data[5:].decode())
            item = state.items[context]
            handle = key()
            item.update(connection=handle, connected=True)
            engine = item["provider"]
        try:
            self.wfile.write(b"OK\n")
            self.wfile.write(b"\x1b]52;c;forbidden\x07\x1bPtmux;forbidden\x1b\\")
            self.wfile.write(f"Ready {context} {engine}".encode())
            while True:
                data = self.rfile.read(5)
                if not data:
                    return
                kind, size = struct.unpack("!cI", data)
                raw = self.rfile.read(size)
                if kind == b"I":
                    state.input.append(raw)
                else:
                    assert kind == b"R"
                    state.size.append(struct.unpack("!HH", raw))
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            with state.lock:
                if item["connection"] == handle:
                    item.update(connected=False, connection=None)


class Fixture(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


@contextlib.contextmanager
def serve(path, service, state):
    with Fixture(str(path), service) as server:
        server.state = state
        thread = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join(2)


class Client(unittest.TestCase):
    def test_automatic_pushes_show_progress_without_a_reader_decision(self):
        row = State().row
        row["details"]["authorization"] = "automatic"
        self.assertIn("Auto-push", ui.workspace_status({"workspace": {
            "phase": "ready", "git": "ready", "push_policy": "automatic",
        }}))
        for state, label in (("approved", "queued"), ("claimed", "pushing"), ("complete", "complete")):
            row["state"] = state
            self.assertEqual(ui.display_state(row), label)
            self.assertIn(f"Git auto-push   {label}", next(ui.details(row)))
            self.assertNotIn("approv", ui.review_hint(row).lower())
        self.assertIn("confirmed", ui.review_hint(row))
        self.assertEqual(ui.request_name(dict(row, kind="export")), "File export")

    def test_review_explains_pending_and_historical_requests(self):
        row = State().row
        self.assertIn("checkpoint", ui.review_hint(row))
        expired = dict(row, state="expired")
        self.assertIn("No action needed", ui.review_hint(expired))
        self.assertNotIn("Approval pushes", "\n".join(ui.details(expired)))
        export = dict(row, kind="export")
        self.assertIn("all clients", ui.review_hint(export))
        self.assertIn("files/exports/", ui.review_hint(dict(export, state="complete")))

    def test_only_an_existing_connection_can_run_behind_the_reader(self):
        with patch.object(ui, "tmux") as tmux:
            tmux.return_value = "pilot|demo|1|0|codex|a|1"
            self.assertEqual(ui.visibility("demo"), (False, "codex", "a"))
            self.assertEqual(ui.visibility("demo", connected=True), (True, "codex", "a"))
            for other in (
                "parked-demo|demo|1|0|codex|a|1",
                "pilot|second|1|0|codex|a|1",
                "pilot|demo|1|0|codex|a|0",
            ):
                tmux.return_value = other
                self.assertFalse(ui.visibility("demo", connected=True)[0])

    def test_live_launcher_refuses_shared_sessions(self):
        old = dict(name="old", default_view="Task", views=["Task", "Session"])
        with (
            patch.object(subprocess, "check_output", return_value=json.dumps([old])),
            patch.object(
                pilot.shutil, "which", side_effect=AssertionError("local CLI lookup")
            ),
        ):
            for provider in ("codex", "vibe"):
                with self.assertRaisesRegex(ValueError, "Shared sessions have retired"):
                    with pilot.workspace(
                        None, ["stub"], remote="fixture", session=provider
                    ):
                        self.fail("Started an unscoped terminal")
        for entry in (old, dict(old, transition_shared=True)):
            with self.assertRaises(ValueError):
                pilot.validated_views(
                    [
                        dict(
                            entry, catalog_revision=[2, 2], workspace={"phase": "ready"}
                        )
                    ],
                    {},
                )

    def test_maximum_live_catalog(self):
        names = [f"department-{i:02}-" + "x" * 18 for i in range(31)]
        catalog = [
            dict(
                name=name,
                views=["Mail", "Task"],
                default_view="Task",
                session_route="pod",
                session_providers=["codex", "vibe"],
                catalog_revision=[31, 1],
                workspace=dict(phase="ready"),
            )
            for name in names
        ]

        def loaded(cli, env, routes, installation):
            return pilot.validated_views(catalog, routes, installation)

        with (
            tempfile.TemporaryDirectory(dir="/tmp") as tmp,
            patch.object(pilot, "workspace_views", side_effect=loaded),
            pilot.workspace(
                Path(tmp),
                [sys.executable, "-c", "import time; time.sleep(20)"],
                remote="fixture",
                upload_contexts=names,
            ) as (tmux, _, _),
        ):
            self.assertEqual(len(tmux("list-sessions").splitlines()), len(names))
            tmux("set-option", "-g", "@pilot_context", names[-1])
            tmux("set-option", "-g", "@pilot_engine_" + names[-1], "vibe")
            tmux("set-option", "-g", "@pilot_pick", "Context/")
            tmux("set-option", "-g", "@pilot_prefix", "department-30")
            self.assertEqual(
                tmux("display-message", "-p", "#{E:@pilot_match}"),
                "Context/" + names[-1],
            )
            self.assertIn("Vibe", tmux("display-message", "-p", "#{E:@pilot_modes}"))
            self.assertEqual(
                tmux("display-message", "-p", "#{E:@pilot_upload_available}"), "1"
            )

    def test_expiry_timing(self):
        now = 1767225600
        self.assertEqual(ui.timestamp("2026-01-01T01:00:00.72011+01:00"), now)
        self.assertEqual(ui.timestamp("2026-01-01T00:00:00Z"), now)
        self.assertIsNone(ui.timestamp("2026-01-01T00:00:00"))
        self.assertIsNone(ui.timestamp("invalid"))
        info = dict(
            context="demo",
            provider="codex",
            state="running",
            connected=False,
            model="working",
            expires=stamp(now),
            detached=stamp(now - 31000),
        )
        self.assertIn("model working", ui.slot_status(info, now))
        self.assertNotIn("eligible", ui.slot_status(info, now))
        info.update(model="idle", idle_since=stamp(now-1800), eligible=True)
        self.assertIn("30m · eligible if needed", ui.slot_status(info, now))
        self.assertNotIn("eligible", ui.slot_status(dict(info, connected=True), now))
        self.assertNotIn("eligible", ui.slot_status(dict(info, model="unknown"), now))

    def test_cancel_during_setup(self):
        reader = Mock(context="demo")
        info = dict(route="disabled",workspace=dict(phase="preparing"))
        with patch.object(ui,"show"),patch.object(ui.time,"sleep"),patch.object(
                ui,"visibility",return_value=(False,"codex","")):
            self.assertIsNone(ui.prepare(reader,info,(True,"codex","")))
            reader.request.assert_not_called()
        self.assertIn("Git setup pending",ui.workspace_status(dict(workspace=dict(phase="ready",git="pending"))))

    def test_terminal_filter(self):
        stream = ui.ScreenFilter()
        payload = "Köln \x1b[32m€\x1b[m\x1b]0;title\x1b\\\x1b[6n\x1b[?25l\x1bPclipboard\x1b\\\r\n".encode()
        out = b"".join(stream.feed(bytes([b])) for b in payload)
        self.assertEqual(out, "Köln \x1b[32m€\x1b[m\x1b[?25l\r\n".encode())
        self.assertNotIn(b"secret", stream.feed(b"\x1b]52;c;secret\x07"))

    def test_invalid_routes(self):
        for extra in (
            {"session_providers": []},
            {"session_providers": ["vibe", "other"]},
            {"session_route": "future"},
            {"views": ["Triage", "Session"]},
            {"gdpr-strict": True},
        ):
            with patch.object(
                subprocess, "check_output", return_value=json.dumps([dict(CATALOG[0], **extra)])
            ):
                self.assertRaises(ValueError, pilot.workspace_views, [], {}, {})

    def test_controls(self):
        with tempfile.TemporaryDirectory(prefix="mra-client-") as directory:
            self.exercise(Path(directory))

    def exercise(self, root):
        state = State()
        live = [dict(p, catalog_revision=[2,2], workspace={"phase":"ready"}) for p in CATALOG]
        stub = root / "fixture"
        stub.write_text(
            '#!/bin/sh\nif [ "$1" = capabilities ]; then echo \''
            + json.dumps(live)
            + "'; exit 0; fi\nstty raw -echo\nprintf Reader\nexec cat > /dev/null\n"
        )
        stub.chmod(0o700)
        home = root / "home"
        home.mkdir()
        env = dict(os.environ, TERM="xterm-256color")
        env.pop("TMUX", None)
        with (
            serve(home / "state.sock", Reader, state),
            serve(home / "session.sock", Untrusted, state),
            pilot.workspace(root, [str(stub)], env, remote="fixture") as (tmux, work, reader),
        ):
            sock = tmux("display-message", "-p", "#{socket_path}")
            master, slave = pty.openpty()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 34, 130, 0, 0))
            client = subprocess.Popen(
                ["tmux", "-S", sock, "attach-session", "-t", "pilot"],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                env=env,
            )
            os.close(slave)
            output = bytearray()

            def pane():
                return tmux("capture-pane", "-p", "-t", work)

            def until(check):
                deadline = time.monotonic() + 7
                while not check():
                    if select.select([master], [], [], 0.04)[0]:
                        output.extend(os.read(master, 65536))
                    self.assertLess(
                        time.monotonic(),
                        deadline,
                        (pane(), output[-260:], state.opens, state.input),
                    )

            def send(data):
                output.clear()
                os.write(master, data)

            try:
                until(lambda: b"Reader" in output)
                time.sleep(0.5)
                self.assertEqual(state.opens, [])
                send(b"\x17o")
                until(lambda: "Ready demo codex" in pane() and state.size)
                self.assertNotIn(b"Session ends", output)
                self.assertNotIn(b"forbidden", output)
                send(b"hello")
                until(lambda: b"hello" in b"".join(state.input))
                layout = Path(sock).parent / "panes.json"
                prior = json.loads(layout.read_text())
                active = state.items["demo"]["connection"]
                live.append(dict(live[0],name="fresh",session_route="disabled",workspace={"phase":"preparing"}))
                for phase in ("preparing", "ready"):
                    live[-1].update(workspace={"phase":phase},session_route="disabled" if phase=="preparing" else "pod")
                    payload=dict(catalog=live,uploads=["fresh"] if phase=="ready" else [])
                    output_map=json.loads(subprocess.check_output(
                        [sys.executable,"-IB",pilot.__file__,"--reload-layout"],
                        input=json.dumps(payload).encode(),
                        env=dict(env,TMUX=sock+",1,0",TMUX_PANE=reader,MRASSISTANT_FLEET_LAYOUT=str(layout))))
                    self.assertEqual(output_map["demo"],prior["panes"]["demo"])
                    self.assertIn("fresh",output_map)
                    self.assertIn("fresh",tmux("show-options","-gqv","status-format[0]"))
                    self.assertEqual(state.items["demo"]["connection"],active)
                    self.assertEqual(len(state.opens),1)
                send(b" kept")
                until(lambda:b"hello kept" in b"".join(state.input))
                send(b"\x17S")
                until(lambda: b"Session controls" in output)
                until(lambda: b"1 pending" in output and b"Git push" in output)
                until(lambda: b"saved /work checkpoint" in output)
                send(b"\r")
                until(lambda: b"approve" in output)
                send(b"A")
                until(lambda: b"YES" in output)
                self.assertFalse(state.receipts)
                send(b"YES\r")
                until(lambda: state.receipts)
                self.assertTrue(state.receipts[0]["approve"])
                self.assertNotIn(b"YES", b"".join(state.input))
                tmux("set-buffer", "-b", "pilot-vibe-demo", "stale")
                send(b"v")
                until(lambda: b"YES" in output)
                send(b"YES\r")
                until(lambda: "Ready demo vibe" in pane())
                self.assertEqual(tmux("show-options", "-gqv", "@pilot_time_demo"), "")
                self.assertNotIn("pilot-vibe-demo", tmux("list-buffers"))
                self.assertIn("Vibe", tmux("display-message", "-p", "#{E:@pilot_modes}"))
                tmux("set-buffer", "-b", "pilot-vibe-demo", "staged")
                send(b"\x17P")
                until(lambda: b"staged" in b"".join(state.input))
                self.assertNotIn("pilot-vibe-demo", tmux("list-buffers"))
                # Hiding a connected terminal within one context keeps its
                # transport. Wait longer than two visibility polls.
                connection = state.items["demo"]["connection"]
                send(b"\x1bl")
                until(lambda: tmux("display-message", "-p", "#{pane_id}") == reader)
                time.sleep(0.8)
                self.assertEqual(state.items["demo"]["connection"], connection)
                send(b"\x17o")
                until(lambda: tmux("display-message", "-p", "#{pane_id}") == work)
                send(b"warm")
                until(lambda: b"warm" in b"".join(state.input))
                self.assertEqual(state.items["demo"]["connection"], connection)
                self.assertEqual(len(state.opens), 2)
                # The fixture reader has no context picker. Change the
                # active context directly while the reader is full screen.
                send(b"\x1bl")
                until(lambda: tmux("display-message", "-p", "#{pane_id}") == reader)
                tmux("set-option", "-g", "@pilot_context", "second")
                until(lambda: not state.items["demo"]["connected"])
                tmux("set-option", "-g", "@pilot_context", "demo")
                time.sleep(0.6)
                self.assertEqual(len(state.opens), 2)
                send(b"\x17o")
                until(lambda: len(state.opens) == 3 and state.items["demo"]["connected"])
                send(b"\x17R")
                until(lambda: len(state.opens) == 4 and state.items["demo"]["connected"])
                self.assertTrue(all(call["context"] == "demo" for call in state.opens))
            finally:
                tmux("detach-client", "-s", "pilot")
                client.wait(timeout=4)
                os.close(master)


if __name__ == "__main__":
    unittest.main()
