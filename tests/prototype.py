#!/usr/bin/env python3
"""Exercise real PostgreSQL, Maildir/notmuch, Rust service and tmux without external calls."""

import argparse
import concurrent.futures
import contextlib
import hashlib
import json
import os
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "examples/prototype"))
from fixture_db import DATABASE, DB_ENV, database, serve, workspace

FIRST = "desk-417@oak.example"
REPLY = "desk-417-friday@oak.example"
NOTE = "Confirm Friday after 11"
ACTION = "needs-reply " + NOTE
PROJECT = "pilot-project"


class FakeBroker(socketserver.StreamRequestHandler):
    """Simulate the broker wire protocol and Todoist command deduplication."""

    def handle(self):
        try:
            request = json.loads(self.rfile.readline())
            assert request["token"] == "fake-token"
            assert request["context"] == "sample"
            url = request["url"]
            assert url.startswith("https://api.todoist.com/api/v1/")
            path = url.split("/api/v1/")[1]
            form = parse_qs(self.rfile.read(request["body_len"] or 0).decode())
            self.server.requests.append((path, form))
            if not self.server.release.is_set():
                self.server.waiting.set()
                assert self.server.release.wait(timeout=15), "provider stall was not released"
            if self.server.cooldown:
                # The shared FIFO may report a provider delay longer than 15 minutes.
                self.wfile.write(b'{"Error":"Todoist returned HTTP 429; retry in 1279s"}\n')
                return
            reply = self.respond(path, form)
            if reply is None:
                return
            body = json.dumps(reply).encode()
            self.wfile.write(json.dumps({"Ok": len(body)}).encode() + b"\n" + body)
        except Exception as exc:  # noqa: BLE001
            self.server.errors.append(exc)

    def respond(self, path, form):
        state = self.server
        if path == "user":
            return {"id": state.account}
        assert path == "sync", path
        if "commands" in form:
            statuses = {}
            mappings = {}
            for command in json.loads(form["commands"][0]):
                key = command["uuid"]
                assert command["temp_id"] == key
                if key in state.commands:
                    assert command == state.commands[key], "changed replay payload"
                state.commands[key] = command
                args = command["args"]
                if command["type"] == "project_add":
                    state.name = args["name"]
                    mappings[key] = PROJECT
                else:
                    assert command["type"] == "item_add" and args["project_id"] == PROJECT
                    assert NOTE not in json.dumps(args)
                    assert "mira@oak.example" not in json.dumps(args)
                    assert "Can we deliver" not in json.dumps(args)
                    assert args["priority"] == 1
                    if state.reject and state.reject in args["content"]:
                        statuses[key] = {"http_code": state.error_code}
                        continue
                    if key not in state.created:
                        remote = "task-" + str(len(state.created) + 1)
                        state.created[key] = remote
                        state.events.append(dict(id=remote, checked=False, **args))
                    mappings[key] = state.created[key]
                statuses[key] = "ok"
            if state.drop and mappings and PROJECT not in mappings.values():
                state.drop = False
                return None
            return {"sync_status": statuses, "temp_id_mapping": mappings}
        types = json.loads(form["resource_types"][0])
        assert types in (["projects"], ["projects", "items"])
        projects = [
            {"id": PROJECT, "name": state.name, "shared": state.shared},
            {"id": "foreign-project", "name": "Other", "shared": True},
        ]
        if types == ["projects"]:
            return {"projects": projects, "full_sync": True}
        cursor = form["sync_token"][0]
        if state.reset:
            state.reset = False
            return {
                "sync_token": f"cursor-{len(state.events)}",
                "full_sync": True,
                "items": [],
                "projects": projects,
            }
        if cursor == "*":
            start = 0
        else:
            assert cursor.startswith("cursor-")
            start = int(cursor[7:])
        return {
            "sync_token": f"cursor-{len(state.events)}",
            "full_sync": cursor == "*",
            "projects": projects,
            "items": state.events[start:]
            + [{"id": "foreign-task", "project_id": "another-project"}],
        }


@contextlib.contextmanager
def broker(root):
    data = root / "account"
    (data / "contexts/sample").mkdir(parents=True)
    (data / "contexts/sample/todoist.json").write_text(json.dumps({"token": "fake-token"}))
    (data / ".todoist-api").mkdir()
    with socketserver.UnixStreamServer(
        str(data / ".todoist-api/broker.sock"), FakeBroker
    ) as server:
        server.requests = []
        server.commands = {}
        server.created = {}
        server.errors = []
        server.events = []
        server.name = ""
        server.account = "pilot-user"
        server.error_code = 429
        server.cooldown = False
        server.waiting = threading.Event()
        server.release = threading.Event()
        server.release.set()
        server.shared = server.drop = server.reject = server.reset = False
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            binding = root / "binding.json"
            for _ in range(2):
                subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        ROOT / "src/prototype/broker.py",
                        "--broker-dir",
                        data,
                        "--context",
                        "sample",
                        "--output",
                        binding,
                    ],
                    check=True,
                    stdout=subprocess.DEVNULL,
                )
            assert len(server.commands) == 1 and "fake-token" not in binding.read_text()
            yield server, binding
            assert not server.errors, server.errors
        finally:
            server.shutdown()
            worker.join(timeout=3)


def run(cli, *args, ok=True, env=None, timeout=25):
    completed = subprocess.run(
        [*cli, *args], check=False, text=True, capture_output=True, timeout=timeout, env=env
    )
    if ok:
        assert completed.returncode == 0, (args, completed.stderr)
        return completed.stdout
    assert completed.returncode, (args, "expected failure")
    return completed.stderr


def read(cli, *args, **kwargs):
    return json.loads(run(cli, *args, **kwargs))


def stable(snapshot):
    """Exclude the moving clock when checking that a command did not mutate state."""
    plan = snapshot["planning"]
    return {**snapshot, "planning": {key: value for key, value in plan.items() if key != "now"}}


def wait_for(check, expected):
    deadline = time.monotonic() + 12
    while True:
        actual = check()
        if expected in actual:
            return actual
        if time.monotonic() >= deadline:
            raise TimeoutError((expected, actual))
        time.sleep(0.1)


class ReaderPane:
    """Run the actual reader in tmux, verifying its exit after every launch."""

    def __init__(self, root, tmux, cli, *options):
        self.tmux = tmux
        self.status = root / "reader.status"
        self.reader = [*cli, "ui", *options]

    def command(self, *options):
        # tmux 3.2a can report pane_dead=1 without retaining pane_dead_status.
        # Capture the subprocess result independently of tmux. A killed shell
        # cannot accidentally reuse a previous launch's successful result.
        self.status.unlink(missing_ok=True)
        return [
            "/bin/sh",
            "-c",
            '"$@"; result=$?; printf "%s\\n" "$result" > "$0"; exit "$result"',
            self.status,
            *self.reader,
            *options,
        ]

    def start(self, *options, width=135, height=35):
        self.tmux(
            "new-session", "-d", "-x", str(width), "-y", str(height),
            "-s", "pilot", "--", *self.command(*options),
        )
        self.tmux("set-option", "-w", "remain-on-exit", "on")

    def respawn(self, *options):
        self.tmux("respawn-pane", "-t", "pilot", "--", *self.command(*options))

    def exited(self):
        wait_for(lambda: self.tmux("display-message", "-p", "#{pane_dead}"), "1")
        status = self.status.read_text().strip()
        assert status == "0", (status, self.tmux("capture-pane", "-p")[-400:])


@contextlib.contextmanager
def reader_session(root, cli):
    env = dict(os.environ, XDG_CONFIG_HOME=str(root / ".config"))

    def tmux(*args):
        return run(["tmux", "-f", "/dev/null", "-S", root / "ui.sock"], *args, env=env)

    def screen():
        return tmux("capture-pane", "-p", "-t", "pilot")

    tmux("new-session", "-d", "-x", "135", "-y", "32", "-s", "pilot", "--", *cli, "ui")
    try:
        yield tmux, screen
    finally:
        tmux("kill-server")


def terminal(root, cli):
    with reader_session(root, cli) as (tmux, screen):

        def keys(*args):
            tmux("send-keys", "-t", "pilot", *args)

        # Only Mira is unread. The seen first message is in the archive.
        assert "Oak Studio" not in wait_for(screen, "Mira Klein")
        assert "Thursday noon." in screen() and "Triage  1/1" in screen()
        keys("Space", "m", "Down", "Enter")
        assert "Mira Klein" in wait_for(screen, "Oak Studio")
        keys("k", "Enter")
        wait_for(screen, "arrange a delivery time.")
        keys("Escape")
        wait_for(screen, "Mail · pilot")
        keys("Space", "m", "k", "Enter", ":", "Tab", "Tab")
        wait_for(screen, ": needs-action")
        keys("Escape")
        wait_for(screen, "Space u preview")
        keys(":", "needs-r", "Tab", NOTE)
        assert "mira@oak.example" in wait_for(screen, ACTION)
        assert not read(cli, "list")["todos"], "merely editing created a task"
        keys("Enter")
        wait_for(screen, "Staged needs-reply")
        assert not read(cli, "list")["todos"], "staging created a task"
        keys(":apply", "Enter")
        assert NOTE in wait_for(screen, "Enter apply")
        keys("Enter")
        finished = wait_for(screen, "Applied 1 choice")
        assert "queued" in finished and "Briefing · All contexts" in finished, finished
        keys("Space", "m", "task", "Enter")
        assert NOTE in wait_for(screen, "Correspondence  2/2")
        keys("Space", "u")
        # The leader hint also says "Update preview" while the task pane
        # still contains the note. Wait for content unique to the new view.
        preview = wait_for(screen, "notes remain pending")
        assert (
            "Update preview" in preview
            and "1 open" in preview
            and "PILOT-1" in preview
            and "1 pending" in preview
            and NOTE not in preview
        )
        keys("Escape")
        wait_for(screen, "Correspondence  2/2")
        keys("Tab", "k")
        assert "packed and ready" in wait_for(screen, "Correspondence  1/2")
        keys("j", "m")
        assert "mira@oak.example" in wait_for(screen, "Linked task")
        tmux("resize-window", "-t", "pilot", "-x", "62", "-y", "22")
        assert "Mira Klein" in wait_for(screen, "Mail · pilot")
        keys("Enter")
        detail = wait_for(screen, "Cc:")
        assert "Subject:" in detail and "Mail · pilot" not in detail
        keys("Escape")
        wait_for(screen, "Mail · pilot")
        keys("t", "Enter")
        # Both views show the status and correspondence. Wait for the
        # actual mode transition before sending another terminal escape.
        assert "Correspondence" in wait_for(screen, "Esc back")
        keys("Escape")
        assert "Open  P4" in wait_for(screen, "Tab mail")
        keys("Tab")
        assert "Mira Klein" in wait_for(screen, "Tab tasks")
        keys("Escape")
        wait_for(screen, "Tasks  1/1")


def reviewed_threads(root, cli):
    with reader_session(root, cli) as (tmux, screen):
        wait_for(screen, "Briefing · All contexts")
        tmux("send-keys", "-t", "pilot", "Space", "m", "task", "Enter")
        wait_for(screen, "Tasks  1/1")
        tmux("send-keys", "-t", "pilot", "m")
        returned = wait_for(screen, "Mail · pilot")
        assert "Oak Studio" in returned and "Mira Klein" in returned
        tmux("send-keys", "-t", "pilot", "u")
        empty = wait_for(screen, "No unread mail")
        assert "Oak Studio" not in empty
    print("Passed explicit mail navigation and empty triage")


def split_terminal(root, cli, *, vim=False):
    import fcntl
    import struct
    import termios

    folder = root / ("fake-interactive-vim" if vim else "fake-interactive")
    folder.mkdir()
    program = folder / "codex"
    program.write_text("""#!/usr/bin/env python3
import os,sys
from pathlib import Path
assert Path.cwd().name in ("pilot","studio","personal","bestellungen")
assert "MRASSISTANT_PROTOTYPE_DATABASE_URL" not in os.environ
assert len(sys.argv) == 1
print("Session " + Path.cwd().name + " ready",flush=True)
for line in sys.stdin:
    Path(__file__).with_name("submitted").touch()
""")
    program.chmod(0o700)
    env = {
        **os.environ,
        "PATH": str(folder) + os.pathsep + os.environ["PATH"],
        "XDG_CONFIG_HOME": str(root / ".config"),
        "TERM": "xterm-256color",
        DB_ENV: "no-forward",
    }
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    with workspace(root, cli, env, vim=vim) as (tmux, work, reader):
        assert 0 < int(tmux("show-options", "-sv", "escape-time")) <= 30
        assert tmux("display-message", "-p", "#{window_zoomed_flag}") == "1"

        sock = tmux("display-message", "-p", "#{socket_path}")

        def display(pane):
            # The control helper strips the first visible row's left margin.
            # Keep the actual terminal cells when measuring the divider.
            return run(["tmux", "-S", sock], "capture-pane", "-p", "-J", "-t", pane)

        wait_for(lambda: display(work), "Session pilot ready")
        wait_for(lambda: display(reader), "Briefing · All contexts")
        assert tmux("show-options", "-gv", "@pilot_context") == "pilot"
        # send-keys bypasses tmux's global shortcuts. Use an attached terminal
        # to exercise the selection key table over a real unsent draft.
        master, slave = os.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 35, 160, 0, 0))
        client = subprocess.Popen(
            ["tmux", "-S", sock, "attach-session", "-t", "pilot"],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=env,
        )
        os.close(slave)
        output = bytearray()

        def drain():
            try:
                while data := os.read(master, 65536):
                    output.extend(data)
            except OSError:
                pass  # The PTY closes with the attached client.

        def cursor():
            return tmux("show-options", "-gvq", "@pilot_pick")

        def reader_cursor():
            return tmux("show-options", "-gvq", "@pilot_reader_pick")

        def header():
            return tmux("display-message", "-p", tmux("show-options", "-gv", "status-format[0]"))

        def footer():
            return tmux("display-message", "-p", tmux("show-options", "-gwv", "pane-border-format"))

        def pick(selector, current, keys):
            os.write(master, b" c" if selector == "Context" else b" m")
            wait_for(reader_cursor, selector + "/" + current)
            assert not cursor()
            os.write(master, keys + b"\r")
            wait_for(lambda: reader_cursor() or "closed", "closed")

        def go(current, keys, target):
            os.write(master, jump)
            wait_for(cursor, "Context/" + current)
            os.write(master, keys)
            wait_for(cursor, target)
            os.write(master, b"\r")
            wait_for(lambda: cursor() or "closed", "closed")

        thread = threading.Thread(target=drain, daemon=True)
        thread.start()
        jump = b"\x17g"  # Ctrl-w g, also available while typing in Session.
        try:
            assert tmux("show-options", "-gv", "status-position") == "top"
            assert tmux("show-options", "-gwv", "pane-border-status") == "bottom"
            wait_for(lambda: output, b"Contexts")
            wait_for(lambda: output, b"Modes")
            pick("Mode", "Briefing", b"tri")
            # Attaching the 160-column client resizes the initial 150-column
            # workspace. Wait for the resized frame before measuring the bar.
            width = int(tmux("display-message", "-p", "-t", reader, "#{window_width}"))

            def full_width_rows():
                return "\n".join(line for line in display(reader).splitlines()
                                 if len(line.rstrip()) >= width - 2)

            wait_for(full_width_rows, "Triage  0/0")
            wait_for(lambda: display(reader), "No unread mail")
            # The mode bar follows the context even when its first visit
            # falls back to Task instead of the configured Ledger.
            bottom = footer()
            assert "Triage" in bottom and "Ledger" not in bottom and "Outbox" in bottom
            pick("Context", "pilot", b"be\t")
            bottom = wait_for(footer, "[Task]")
            assert "Triage" not in bottom and "Mail" in bottom and "Ledger 0" in bottom
            assert "Outbox" in bottom
            os.write(master, b" mtr\r")
            wait_for(footer, "tr?")
            assert reader_cursor() == "Mode/"
            os.write(master, b"\x1b")
            wait_for(lambda: reader_cursor() or "closed", "closed")
            os.write(master, b" mle\t")
            wait_for(footer, "ledger")
            os.write(master, b"\r")
            wait_for(lambda: reader_cursor() or "closed", "closed")
            wait_for(lambda: display(reader), "Orders  0/0")
            wait_for(footer, "[Ledger 0]")
            # An explicitly opened Triage remains a valid last view when empty.
            pick("Context", "bestellungen", b"j")
            wait_for(lambda: tmux("show-options", "-gv", "@pilot_view"), "Triage")
            wait_for(lambda: display(reader), "Triage  0/0")
            assert "Ledger" not in wait_for(footer, "[Triage]")
            # Space selects through the reader without activating tmux's key table.
            for keys, name in ((b"st", "studio"), (b"pi", "pilot")):
                os.write(master, b" c" + keys + b"\t")
                wait_for(lambda: header().split("│", 1)[0], name)
                assert not cursor()
                os.write(master, b"\r")
                wait_for(lambda: tmux("show-options", "-gv", "@pilot_context"), name)
                if name == "studio":
                    wait_for(footer, "[Task]")
                    os.write(master, b"\x17O")
                    wait_for(footer, "[Outbox]")
                    wait_for(lambda: display(reader), "No outgoing messages")
                else:
                    wait_for(footer, "[Triage]")
            os.write(master, b" mma\t")
            wait_for(footer, "mail")
            assert not cursor()
            # Go to takes precedence. Cancelling restores the pending reader choice.
            os.write(master, jump + b"st")
            wait_for(cursor, "Context/studio")
            assert "Modes" in footer()
            os.write(master, b"\x1b")
            wait_for(footer, "mail")
            os.write(master, b"\r")
            wait_for(lambda: tmux("show-options", "-gv", "@pilot_view"), "Mail")
            pick("Mode", "Mail", b"j")
            wait_for(lambda: tmux("show-options", "-gv", "@pilot_view"), "Task")
            wait_for(lambda: display(reader), "PILOT-1")
            os.write(master, b" i" if vim else b"i")
            composer = wait_for(lambda: display(work), "PILOT-1")
            assert "Desk delivery" in composer and NOTE not in composer, composer
            assert tmux("display-message", "-p", "#{pane_id}") == work
            # The reader's Space commands and :q must be ordinary text in
            # Session, even when a draft spans multiple terminal lines.
            draft = b" c m s i u ? :q gg G za jkl"
            os.write(master, draft)
            composer = wait_for(lambda: display(work), draft.decode())
            assert not cursor()
            top, bottom = header(), footer()
            assert "Contexts" in top and "Modes" not in top and "Session" not in top
            assert "Modes" in bottom and "[Session]" in bottom and "pilot" not in bottom
            assert "Outbox" in bottom

            # Type while a draft is visible. An invalid Enter stays in the
            # selector. Tab cycles between ambiguous names or fills one match.
            os.write(master, jump + b"PX\r")
            wait_for(lambda: tmux("show-options", "-gvq", "@pilot_prefix"), "px")
            assert cursor() == "Context/"
            top = header()
            assert "px?" in footer() and "[pilot 0M 1T]" in top
            # Terminals can send either Ctrl-h (BS) or DEL for Backspace.
            os.write(master, b"\x08\t" if vim else b"\x7f\t")
            wait_for(cursor, "Context/personal")
            os.write(master, b"\x1b[Z")
            wait_for(cursor, "Context/pilot")
            os.write(master, b"e\t")
            wait_for(lambda: tmux("show-options", "-gvq", "@pilot_prefix"), "personal")
            assert cursor() == "Context/personal"
            os.write(master, b"\x1b")
            wait_for(lambda: cursor() or "closed", "closed")
            os.write(master, jump + b"task")
            wait_for(lambda: tmux("show-options", "-gvq", "@pilot_prefix"), "task")
            assert cursor() == "Mode/Task"
            os.write(master, b"\x1b")
            wait_for(lambda: cursor() or "closed", "closed")
            assert display(work) == composer
            os.write(master, jump + b"zj")
            wait_for(cursor, "Context/studio")
            assert tmux("show-options", "-gv", "@pilot_context") == "pilot"
            os.write(master, b"\x1b")
            wait_for(lambda: cursor() or "closed", "closed")
            assert display(work) == composer
            # Each context restores its own foreground view. Visiting a
            # fresh context from Session must focus Task in its reader.
            previous = "pilot"
            for name, keys, view in (
                ("studio", b"stu\t", "Outbox"),
                ("personal", b"p\t", "Task"),
                ("bestellungen", b"j", "Ledger 0"),
                ("pilot", b"pi\t", "Session"),
            ):
                go(previous, keys, "Context/" + name)
                pane = wait_for(lambda: display("pilot:0.0"), f"Session {name} ready")
                assert ("PILOT-1" in pane) == (name == "pilot")
                assert tmux("show-options", "-gv", "@pilot_context") == name
                bottom = wait_for(footer, f"[{view}]")
                expected = "0 1" if view == "Session" else "1 1"
                assert tmux("display-message", "-p", "#{pane_index} #{window_zoomed_flag}") == expected
                if name == "bestellungen":
                    assert "Triage" not in bottom and "Ledger" in bottom
                    pick("Mode", "Ledger", b"sess")
                    wait_for(lambda: tmux("display-message", "-p", "#{pane_index}"), "0")
                previous = name
            go("pilot", b"Ma\t", "Mode/Mail")
            assert "Oak Studio" in wait_for(lambda: display(reader), "Mail · pilot")
            assert tmux("display-message", "-p", "#{pane_id}") == reader
            wait_for(lambda: tmux("show-options", "-gv", "@pilot_view"), "Mail")
            os.write(master, b" s" if vim else b"\x17z")
            wait_for(lambda: tmux("display-message", "-p", "#{window_zoomed_flag}"), "0")
            pick("Mode", "Mail", b"\x1b[C\x1b[C")
            wait_for(lambda: display(reader), "Briefing ·")
            pick("Mode", "Briefing", b"c")
            wait_for(lambda: display(reader), "Calendar ·")
            pick("Mode", "Calendar", b"j")
            wait_for(lambda: display(reader), "No outgoing messages")
            pick("Mode", "Outbox", b"j")
            wait_for(lambda: tmux("display-message", "-p", "#{pane_id}"), work)
            assert tmux("display-message", "-p", "#{window_zoomed_flag}") == "0"
            # Resizing the split can move part of the long draft offscreen.
            restored = tmux("capture-pane", "-p", "-J", "-S", "-", "-t", work)
            assert "PILOT-1" in restored and draft.decode() in restored, restored
            assert not (folder / "submitted").exists()
            if vim:
                os.write(master, b"\x1bl")  # Alt+l returns to the reader.
                wait_for(lambda: tmux("display-message", "-p", "#{pane_id}"), reader)
                os.write(master, b":q\r")
            else:
                os.write(master, b"\x17d")  # Ctrl+w d remains the workspace exit.
            assert client.wait(timeout=5) == 0
            assert not (folder / "submitted").exists()
        finally:
            client.terminate()
            client.wait(timeout=5)
            os.close(master)
            thread.join(timeout=3)
    profile = "Vim" if vim else "default"
    print(f"Passed {profile} workspace selection, isolated drafts and clean exit")


def sql(container, script, name=DATABASE):
    return subprocess.check_output(
        [
            "docker",
            "exec",
            "-i",
            container,
            "psql",
            "-X",
            "-U",
            "postgres",
            "-d",
            name,
            "-v",
            "ON_ERROR_STOP=1",
            "-Atq",
        ],
        text=True,
        input=script,
        timeout=15,
    ).strip()


def upgrade(root, cli, db, container):
    # Install the exact v1 schema with data before running the new migration.
    name = DATABASE + "_upgrade"
    sql(container, f"CREATE DATABASE {name}")
    env = {**os.environ, DB_ENV: db[DB_ENV] + "_upgrade"}
    home = root / "upgrade"
    home.mkdir(mode=0o700)
    identity = str(uuid.uuid4())
    (home / ".prototype").write_text(identity + "\n")
    schema = (ROOT / "src/prototype/001.sql").read_text()
    checksum = hashlib.sha256(schema.encode()).hexdigest()
    sql(
        container,
        f"""
        CREATE SCHEMA pilot;
        CREATE TABLE pilot.installation (version integer PRIMARY KEY, checksum text NOT NULL, home uuid NOT NULL UNIQUE);
        INSERT INTO pilot.installation VALUES (1,'{checksum}','{identity}');
        {schema}
        INSERT INTO pilot.issues(id,title,summary,category) VALUES (gen_random_uuid(),'Test','Keep me','needs-action');
        -- Terminate this disposable migration between the DDL and transaction commit.
        CREATE FUNCTION interrupt_upgrade() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.version = 29 THEN
            PERFORM pg_terminate_backend(pg_backend_pid());
          END IF;
          RETURN NEW;
        END; $$;
        CREATE TRIGGER lose_connection BEFORE UPDATE ON pilot.installation
            FOR EACH ROW EXECUTE FUNCTION interrupt_upgrade();
    """,
        name,
    )
    run(cli[:-1] + [home], "migrate", env=env, ok=False)
    assert sql(container, """
        SELECT version,summary,to_regclass('pilot.live') IS NULL
          FROM pilot.installation,pilot.issues;
    """, name) == "1|Keep me|t"
    sql(container, "DROP TRIGGER lose_connection ON pilot.installation", name)
    for _ in range(2):
        run(cli[:-1] + [home], "migrate", env=env)
    latest = max(int(p.stem) for p in (ROOT / "src/prototype").glob("[0-9][0-9][0-9].sql"))
    assert (
        sql(
            container,
            "SELECT version,summary,remote_problem IS NULL FROM pilot.installation,pilot.issues",
            name,
        )
        == f"{latest}|Keep me|t"
    )
    sql(container, "UPDATE pilot.installation SET checksum='changed'", name)
    assert "Incompatible" in run(cli[:-1] + [home], "migrate", ok=False, env=env)
    print("Passed interrupted upgrade with existing issue, migration replay and checksum guard")


def retire_briefing(root, cli, db, container):
    """Upgrade a v21 installation with mail held only by the legacy context."""
    name = DATABASE + "_briefing"
    sql(container, f"CREATE DATABASE {name}")
    env = {DB_ENV: db[DB_ENV] + "_briefing"}
    home, adapter = root / "legacy", root / "adapter"
    home.mkdir(mode=0o700)
    adapter.mkdir(mode=0o700)
    cli = cli[:-1] + [home]
    identity = str(uuid.uuid4())
    (home / ".prototype").write_text(identity + "\n")
    schema = "".join((ROOT / f"src/prototype/{n:03}.sql").read_text() for n in range(1, 22))
    checksum = hashlib.sha256(schema.encode()).hexdigest()
    sql(container, f"""
        CREATE SCHEMA pilot;
        CREATE TABLE pilot.installation (version integer PRIMARY KEY, checksum text NOT NULL, home uuid NOT NULL UNIQUE);
        INSERT INTO pilot.installation VALUES (21,'{checksum}','{identity}');
        {schema}
        INSERT INTO pilot.live(context_document,settings_revision) VALUES (
            E'# Contexts appear in section order. Remove to archive, re-add the same ID to restore.\n# Changes to the header require reopening the workspace. Briefing is fixed.\n[contexts.pilot]\ndescription="Briefing is fixed."',
            7);
        INSERT INTO pilot.contexts(name,requested_at,triage_enabled) VALUES ('briefing',now(),false);
        INSERT INTO pilot.contexts(name,managed,archived) VALUES ('removed',true,true);
        INSERT INTO pilot.threads(id,contexts)
            SELECT gen_random_uuid(),ARRAY[name] FROM pilot.contexts WHERE name IN ('briefing','removed');
        INSERT INTO pilot.messages(id,fingerprint,thread_id,route,headers,sent_at,contexts)
            SELECT contexts[1],'abc',id,'classified',
                jsonb_build_object('id',contexts[1],'fingerprint','abc','timestamp',0,'from','Test',
                    'to','Me','cc','','subject','History','date','','summary','','seen',true),0,contexts
            FROM pilot.threads;
    """, name)
    policy = root / "legacy.toml"
    policy.write_text("[pilot]\nfallback=true\n[studio]\n[personal]\n[bestellungen]\n")
    options = ["--live-policy", policy, "--adapter-dir", adapter]
    for _ in range(2):
        run(cli, "migrate", env={**os.environ, **env})
        with serve(cli, env, *options):
            snapshot = read(cli, "list")
            assert "briefing" not in snapshot["status"]["live"]["contexts"]
            assert [p["name"] for p in snapshot["policies"]] == ["pilot", "studio", "personal", "bestellungen"]
            message, = snapshot["messages"]
            assert message["id"] == "briefing" and message["seen"] and not message["triage_contexts"]
            history = read(cli, "archive", "--query", "thread:" + message["thread"])
            assert history["page"]["ids"] == ["briefing"]
    assert sql(container, """SELECT archived,requested_at IS NULL,settings_revision,
        position('workspace. Briefing' in context_document)=0,
        context_document LIKE '%description="Briefing is fixed."'
        FROM pilot.contexts,pilot.live WHERE name='briefing'""", name) == "t|t|8|t|t"
    policy.write_text("[pilot]\nfallback=true\n")
    assert "Refusing to orphan work" in run(
        cli, "state-serve", *options, env={**os.environ, **env}, ok=False
    )
    print("Passed Briefing retirement, preserved mail, settings and missing-context guard")


def classification(root, cli, db, container):
    name = DATABASE + "_retry"
    sql(container, f"CREATE DATABASE {name}")
    env = {**os.environ, DB_ENV: db[DB_ENV] + "_retry"}
    cli = cli[:-1] + [root / "retry"]
    run(cli, "migrate", env=env)
    worker = os.environ.copy()
    worker.pop(DB_ENV, None)
    folder = root / "indexer"
    folder.mkdir()
    worker["REAL_NOTMUCH"] = shutil.which("notmuch")
    # Lose the first projection after the routing transaction commits.
    indexer = folder / "notmuch"
    indexer.write_text("""#!/bin/sh
set -eu
if [ "$1" = tag ] && [ ! -e "$0.failed" ]; then
    touch "$0.failed"
    exit 1
fi
exec "$REAL_NOTMUCH" "$@"
""")
    indexer.chmod(0o700)
    worker["PATH"] = str(folder) + os.pathsep + worker["PATH"]
    with serve(cli, {DB_ENV: env[DB_ENV]}):
        assert "notmuch tag failed" in run(cli, "seed", env=worker, ok=False)
        assert "visibility changed" in run(cli, "list", "--read", FIRST, ok=False)
        routes = read(cli, "seed", env=worker, timeout=600)
        assert [r["route"] for r in routes] == ["classified", "thread"]
        assert all(r["known"] for r in read(cli, "ingest", env=worker))
        view = read(cli, "list")
        assert len(view["messages"]) == 2 and all(m["summary"] for m in view["messages"])
        assert not view["todos"]
        assert all(m["contexts"] == ["pilot"] for m in view["messages"])
        (root / "retry/worker/index").rename(root / "old-index")
        assert all(r["known"] for r in read(cli, "ingest", env=worker))
        assert "ready to ship" in read(cli, "list", "--read", FIRST)["body"]
        with concurrent.futures.ThreadPoolExecutor(2) as threads:
            decisions = list(
                threads.map(
                    lambda mid: read(
                        cli, "review", mid, "--revision", "1", "needs-reply " + mid
                    ),
                    [FIRST, REPLY],
                )
            )
        assert sum(r["created"] for r in decisions) == 1
        assert {r["issue"] for r in decisions} == {"PILOT-1"}
        view = read(cli, "list")
        assert view["status"]["pending"] == 1 and len(view["todos"]) == 1
        assert set(view["todos"][0]["notes"]) == {FIRST, REPLY}
        print("Passed retry after a failed tag, index rebuild and concurrent first decisions")


def test(root, cli, db, container):
    env = {**os.environ, **db}
    for _ in range(2):
        run(cli, "migrate", env=env)
    assert "dedicated database" in run(
        cli, "migrate", env={**env, DB_ENV: "postgresql://localhost/postgres"}, ok=False
    )
    other = cli[:-1] + [root / "other"]
    assert "do not match" in run(other, "migrate", env=env, ok=False)
    with broker(root) as (provider, binding):
        options = ["--todoist", binding, "--manual-sync"]
        with serve(cli, db):
            initial = read(cli, "seed")
            assert [r["route"] for r in initial] == ["classified", "thread"]
            assert all(r["known"] for r in read(cli, "seed"))
            state = read(cli, "list", "--read", REPLY)
            first, reply = state["messages"]
            assert first["thread"] == reply["thread"] and first["seen"] and not reply["seen"]
            assert not first["reviewed"] and not reply["reviewed"]
            assert "Can we deliver" in state["body"]
            assert not state["todos"]
            assert "Choose" in run(cli, "review", REPLY, "--revision", "1", "send", ok=False)
            terminal(root, cli)
            split_terminal(root, cli)
            split_terminal(root, cli, vim=True)
            state = read(cli, "list")
            assert state["messages"][1]["reviewed"] and not state["messages"][0]["reviewed"]
            assert state["todos"][0]["notes"] == [NOTE]
            assert state["status"]["pending"] == 1
            assert "Already reviewed" in run(
                cli, "review", REPLY, "--revision", "1", ACTION, ok=False
            )
            assert read(cli, "update")["open"][0]["pending_notes"] == 1
            assert not provider.created
            database_outage(cli, container)
            duplicate = root / "home/worker/maildir/INBOX/new/duplicate"
            duplicate.write_text(
                (ROOT / "src/prototype/first.eml").read_text().replace("Your desk", "Another order")
            )
            assert "ambiguous" in run(cli, "ingest", ok=False)
            assert "ambiguous" in run(cli, "list", "--read", FIRST, ok=False)
            duplicate.unlink()
            assert all(r["known"] for r in read(cli, "ingest"))
            print(
                "Passed migrations, mail routing, read/review independence, tmux action, offline queue and preview"
            )
        with serve(cli, db, *options) as service:
            provider.account = "different"
            assert "Account changed" in run(cli, "sync", ok=False)
            provider.account = "pilot-user"
            provider.shared = True
            assert "Private pilot project" in run(cli, "sync", ok=False)
            assert not provider.created
            provider.shared = False
            provider.events.append(
                {"id": "orphan", "project_id": PROJECT, "content": "PILOT-1 · Another database"}
            )
            assert "original database" in run(cli, "sync", ok=False)
            assert not provider.created and read(cli, "status")["pending"] == 1
            provider.events.clear()
            provider.drop = True
            provider.release.clear()
            with concurrent.futures.ThreadPoolExecutor(1) as threads:
                running = threads.submit(run, cli, "sync", ok=False)
                try:
                    assert provider.waiting.wait(timeout=8)
                    assert read(cli, "list")["todos"][0]["notes"] == [NOTE]
                    assert "already running" in run(cli, "sync", ok=False)
                finally:
                    provider.release.set()
                assert running.result(timeout=20)
            assert len(provider.created) == 1
            assert "deadline" not in provider.events[0]  # needs-reply
            audit = read([sys.executable, "-I", ROOT / "src/prototype/broker.py"], "audit", binding)
            assert audit["open_tasks"] == 1 and audit["pilot_ids"] == ["task-1"]
            assert read(cli, "status")["pending"] == 1
            # A device completes before the create receipt has even been recovered.
            provider.events.append(
                dict(
                    provider.events[0],
                    checked=True,
                    priority=4,
                    content="Phone edit",
                    deadline={"date": "2026-12-18"},
                    due={"date": "2026-12-17"},
                )
            )
            service.kill()
            service.wait(timeout=5)
        with serve(cli, db, *options):
            assert read(cli, "sync") == {"submitted": 1, "updated": 1}
            assert read(cli, "sync") == {"submitted": 0, "updated": 0}
            assert len(provider.created) == 1
            (task,) = read(cli, "list")["todos"]
            assert task["remote_id"] == "task-1" and task["completed"]
            assert (
                task["priority"] == 1 and task["title"] == "Phone edit" and task["notes"] == [NOTE]
            )
            assert task["deadline"] == "2026-12-18" and task["scheduled"] == "2026-12-17"
            assert read(cli, "update") == {"preview": True, "open": []}
            assert read(cli, "status")["pending"] == 0
            assert "complete" in run(cli, "review", FIRST, "--revision", "1", ACTION, ok=False)
            provider.events.append(dict(provider.events[-1], checked=False))
            assert read(cli, "sync")["updated"] == 1
            calls = len(provider.requests)
            args = [
                "review",
                FIRST,
                "--revision",
                "1",
                "--request-id",
                str(uuid.uuid4()),
                "needs-action  Another note",
            ]
            with concurrent.futures.ThreadPoolExecutor(4) as threads:
                replies = list(threads.map(lambda _: read(cli, *args), range(8)))
            assert all(
                r == replies[0] and r["issue"] == "PILOT-1" and not r["created"] for r in replies
            )
            assert "different input" in run(cli, *args[:-1], "acknowledge", ok=False)
            assert read(cli, "list")["todos"][0]["notes"] == [NOTE, " Another note"]
            reviewed_threads(root, cli)
            assert len(provider.requests) == calls, "browsing and reviewing must be local"
            print(
                "Passed privacy check, lost receipt, hard restart, phone changes, concurrent review and idempotent retry"
            )
            reopened = provider.events[-1]
            provider.events.append(
                dict(
                    reopened,
                    due={"date": "2026-12-17T11:00:00", "timezone": "Europe/Berlin"},
                    deadline=None,
                )
            )
            assert read(cli, "sync")["updated"] == 1
            task = read(cli, "list")["todos"][0]
            assert (
                task["scheduled"] == "2026-12-17T11:00:00 Europe/Berlin"
                and task["deadline"] is None
            )
            provider.events.append(dict(reopened, due=None, deadline=None))
            assert read(cli, "sync")["updated"] == 1
            assert read(cli, "list")["todos"][0]["scheduled"] is None
            provider.events.append(reopened)
            assert read(cli, "sync")["updated"] == 1
            for event in (
                dict(reopened, project_id="other"),
                dict(reopened, is_deleted=True),
                None,
            ):
                if event:
                    provider.events.append(event)
                else:
                    provider.reset = True
                assert read(cli, "sync")["updated"] == 1
                view = read(cli, "list")
                assert view["status"]["held"] == 1
                assert view["todos"][0]["sync"].startswith("reconcile")
                assert (
                    view["todos"][0]["remote_id"] == "task-1" and not view["todos"][0]["completed"]
                )
                provider.events.append(reopened)
                assert read(cli, "sync")["updated"] == 1 and read(cli, "status")["held"] == 0
                assert len(provider.created) == 1
            print("Passed moved and deleted tasks, cursor reset and recovery of the original link")

            maildir = root / "home/worker/maildir/INBOX/new"
            template = (ROOT / "src/prototype/first.eml").read_text()
            for n in (1, 2):
                (maildir / f"test-{n}").write_text(
                    template.replace("desk-417@", f"additional-{n}@").replace(
                        "Desk delivery", f"Separate matter {n}"
                    )
                )
            read(cli, "ingest")
            assert (
                read(cli, "review", "additional-1@oak.example", "--revision", "1", "acknowledge")[
                    "issue"
                ]
                is None
            )
            read(cli, "review", "additional-2@oak.example", "--revision", "1", "needs-action")
            assert "Discarded create receipt" in run(
                cli, "sync", "--discard-create-receipt", ok=False
            )
            assert len(provider.created) == 2 and read(cli, "status")["pending"] == 1
            # The message was sent on December 15. The provider echoes this
            # date on the first pull after replaying the lost create receipt.
            assert provider.events[-1]["deadline"] == {"date": "2026-12-18"}
            assert "due" not in provider.events[-1]
        with serve(cli, db, "--todoist", binding, "--poll-seconds", "10"):
            wait_for(lambda: str(read(cli, "status")["pending"]), "0")
            assert len(provider.created) == 2
            todos = read(cli, "list")["todos"]
            assert len(todos) == 2
            task = next(t for t in todos if t["key"] == "PILOT-2")
            assert task["deadline"] == "2026-12-18" and task["scheduled"] is None
        with serve(cli, db, *options):
            for n in (3, 4, 5, 6):
                (maildir / f"test-{n}").write_text(
                    template.replace("desk-417@", f"additional-{n}@").replace(
                        "Desk delivery", f"Separate matter {n}"
                    )
                )
            read(cli, "ingest")
            for n in (3, 4):
                read(
                    cli, "review", f"additional-{n}@oak.example", "--revision", "1", "needs-action"
                )
            # One accepted create and one rate-limited command in the same response.
            provider.reject = "PILOT-4 "
            assert "cooldown" in run(cli, "sync", ok=False)
            assert len(provider.created) == 3
            assert read(cli, "status")["pending"] == 1
            assert "cooldown" in run(cli, "sync", ok=False)
        with serve(cli, db, *options):
            requests = len(provider.requests)
            assert "cooldown" in run(cli, "sync", ok=False)
            assert len(provider.requests) == requests
            sql(container, "UPDATE pilot.provider SET retry_after=now()-interval '1 minute'")
            provider.reject = False
            assert read(cli, "sync")["submitted"] == 1 and len(provider.created) == 4
            read(cli, "review", "additional-5@oak.example", "--revision", "1", "needs-action")
            provider.reject = "PILOT-5 "
            provider.error_code = 400
            assert "Unconfirmed" in run(cli, "sync", ok=False)
            assert read(cli, "status")["held"] == 1
            read(cli, "review", "additional-6@oak.example", "--revision", "1", "needs-action")
            provider.reject = False
            assert "Discarded" in run(cli, "sync", "--discard-create-receipt", ok=False)
            sql(
                container,
                "UPDATE pilot.outbox SET first_attempt=now()-interval '14 days' WHERE delivered_at IS NULL",
            )
            assert read(cli, "sync")["submitted"] == 0
            assert read(cli, "status")["held"] == 2
            assert len(provider.created) == 5
            bulk_sync(root, cli, provider)
            sample_history(cli)
            provider.cooldown = True
            assert "1279 seconds" in run(cli, "sync", ok=False)
            provider.cooldown = False
            assert read(cli, "status")["retry_after"]
            assert (
                sql(
                    container,
                    "SELECT retry_after > now()+interval '20 minutes' FROM pilot.provider",
                )
                == "t"
            )
            print(
                "Passed mixed receipts, durable cooldown, permanent rejection and expired replay guard"
            )
        wrong = root / "wrong.json"
        wrong.write_text(json.dumps(dict(json.loads(binding.read_text()), project_id="other")))
        assert "switch the pilot" in run(cli, "state-serve", "--todoist", wrong, ok=False, env=env)
        print(
            "Passed explicit acknowledgement, replay rehearsal, automatic sync and project fencing"
        )


def sample_history(cli):
    before = read(cli, "list")
    assert read(cli, "samples") == {"threads": 14, "messages": 32, "reviews_restored": 18}
    loaded = read(cli, "list", "--read", "sample-winter-proof-3@pilot.example")
    assert "https://proofs.foldline.example" in loaded["body"]
    samples = [m for m in loaded["messages"] if m["id"].endswith("@pilot.example")]
    assert len(samples) == 32 and len({m["thread"] for m in samples}) == 14
    assert sum(not m["reviewed"] for m in samples) == 14
    assert sum(m["route"] == "classified" for m in samples) == 14
    assert [m for m in loaded["messages"] if m not in samples] == before["messages"]
    tasks = [t for t in loaded["todos"] if t["sync"] == "local only"]
    assert len(tasks) == 7 and sum(t["completed"] for t in tasks) == 1
    assert all(t["remote_id"] is None for t in tasks)
    assert tasks[0]["priority"] == 1 and tasks[0]["scheduled"] and tasks[0]["deadline"]
    assert [t for t in loaded["todos"] if t not in tasks] == before["todos"]
    assert loaded["status"] == before["status"]
    reply = next(m for m in samples if not m["reviewed"] and m["issue"] == tasks[0]["key"])
    read(cli, "review", reply["id"], "--revision", "1", "needs-reply Use the darker blue.")
    after = read(cli, "list")
    assert read(cli, "samples")["reviews_restored"] == 0
    assert stable(read(cli, "list")) == stable(after)
    assert read(cli, "sync")["submitted"] == 0
    print("Passed optional sample history, repeat import, preserved decisions and zero exports")


def database_outage(cli, container):
    """Revoke connections to the disposable test DB while the service is running."""
    snapshot = read(cli, "list")
    try:
        sql(
            container,
            f"""
            ALTER DATABASE {DATABASE} WITH ALLOW_CONNECTIONS false;
            SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname='{DATABASE}';
        """,
            "postgres",
        )
        assert run(cli, "review", FIRST, "--revision", "1", "needs-reply", ok=False)
    finally:
        sql(container, f"ALTER DATABASE {DATABASE} WITH ALLOW_CONNECTIONS true", "postgres")
    assert stable(read(cli, "list")) == stable(snapshot)
    print("Passed temporary PostgreSQL loss, rejected unconfirmed review and reconnection")


def bulk_sync(root, cli, provider):
    """Use the actual worker and review protocol to test the 100-command boundary."""
    template = (ROOT / "src/prototype/first.eml").read_text()
    maildir = root / "home/worker/maildir/INBOX/new"
    ids = [f"bulk-{n}@oak.example" for n in range(120)]
    for n, message_id in enumerate(ids):
        (maildir / f"bulk-{n}").write_text(
            template.replace(FIRST, message_id).replace("Desk delivery", f"Bulk case {n}")
        )
    before = len(provider.requests)
    initial_count = len(read(cli, "list")["todos"])
    read(cli, "ingest", timeout=180)
    assert len(read(cli, "list")["todos"]) == initial_count
    with concurrent.futures.ThreadPoolExecutor(4) as threads:
        receipts = list(
            threads.map(
                lambda message_id: read(
                    cli, "review", message_id, "--revision", "1", "needs-action"
                ),
                ids,
            )
        )
    assert len({r["issue"] for r in receipts}) == len(ids)
    assert len(provider.requests) == before
    assert read(cli, "status")["pending"] == 120
    assert read(cli, "sync")["submitted"] == 100
    assert read(cli, "sync")["submitted"] == 20
    batches = [
        json.loads(form["commands"][0])
        for _, form in provider.requests[before:]
        if "commands" in form
    ]
    assert [len(batch) for batch in batches] == [100, 20]
    assert len(read(cli, "list")["todos"]) == initial_count + 120
    assert read(cli, "status")["pending"] == 0
    # One unchanged refresh and 19 independent mobile edits both cost a single
    # incremental pull (plus the broker's cached identity check).
    for count in (0, 19):
        before = len(provider.requests)
        if count:
            for row in provider.events[-count:]:
                provider.events.append(dict(row, priority=4, checked=True))
        assert read(cli, "sync") == {"submitted": 0, "updated": count}
        assert [p for p, _ in provider.requests[before:]] == ["user", "sync"]
        assert provider.requests[-1][1]["sync_token"] != ["*"]
    assert len([t for t in read(cli, "list")["todos"] if t["completed"]]) == 19
    print("Passed 120 new reviews in batches of 100 and 20, unchanged poll and 19 device edits")


def workflows(root, cli, db, container):
    name = DATABASE + "_workflows"
    sql(container, f"CREATE DATABASE {name}")
    env = {DB_ENV: db[DB_ENV] + "_workflows"}
    cli = cli[:-1] + [root / "workflows"]
    run(cli, "migrate", env={**os.environ, **env})

    def task(key):
        return next(t for t in read(cli, "list")["todos"] if t["key"] == key)

    def message(mid):
        return next(m for m in read(cli, "list")["messages"] if m["id"] == mid)

    def review(mid, line, context):
        return read(
            cli,
            "review",
            mid,
            "--revision",
            str(message(mid)["revision"]),
            "--context",
            context,
            line,
        )

    def edit(key, line):
        return read(cli, "edit", key, "--revision", str(task(key)["revision"]), line)

    gallery = "sample-gallery-walk-1@pilot.example"
    winter = "sample-winter-proof-1@pilot.example"
    with serve(cli, env):
        read(cli, "samples")
        state = read(cli, "list")
        assert {t["context"] for t in state["todos"]} == {"pilot", "personal", "studio"}
        proof = message(winter)["issue"]
        assert task(proof)["project"] == "Winter catalogue"
        assert task(proof)["notes"] == [message(winter)["note"]]
        with reader_session(root, cli) as (tmux, screen):

            def keys(*args):
                tmux("send-keys", "-t", "pilot", *args)

            wait_for(screen, "Triage  1/2")
            keys("Space", "c", "Down", "Enter")
            view = wait_for(screen, "Triage  1/1")
            assert "gallery walkthrough" in view and "Winter catalogue" not in view
            keys("p")
            wait_for(screen, "3 open tasks")
            keys("p", ":", "assign-task", "Enter", "bearing")
            assert "Winter catalogue" not in wait_for(screen, "Find bearing")
            keys("Escape")
            wait_for(screen, "Triage  1/1")
            assert message(gallery)["issue"] is None
            keys("m", "/", "last bench", "Enter")
            view = wait_for(screen, "Mail · studio  1/1")
            assert "studio" in view and "gallery walkthrough" in view
            keys("Escape")
            wait_for(screen, "/11 ")
            keys("/", "blue door", "Enter")
            wait_for(screen, "Mail · studio  1/1  /blue door")
            keys("Escape")
            wait_for(screen, "/11 ")
            keys("Space", "m", "k", "Enter", ":", "assign-task", "Enter", "catalogue", "Enter")
            wait_for(screen, "Staged assign-task")
            assert message(gallery)["issue"] is None
            keys(":apply", "Enter")
            assert proof in wait_for(screen, "Enter apply")
            keys("Enter")
            moved = wait_for(screen, "Applied 1 choice in studio")
            assert "[personal 2M 1T]" in moved and "Triage  1/2" in moved, moved
            keys("Space", "c", "k", "Enter")
            wait_for(screen, "No unread mail")
            assert message(gallery)["issue"] == proof
            keys("Space", "m", "j", "j", "Enter")
            wait_for(screen, "Correspondence  5/5")
            keys(":", "project", "Enter", "frame", "Enter")
            wait_for(screen, "Project:   Frame loan")
            assert task(proof)["project"] == "Frame loan"
            keys("e", "Check paper stock", "Enter")
            wait_for(screen, "Note:      Check paper stock")
            wait_for(lambda: str(task(proof)["note"]), "Check paper stock")
            keys("x")
            wait_for(screen, "✓ Done")
            assert task(proof)["completed"]
            keys("x")
            wait_for(screen, "○ Open")
            keys("Tab", "e", "Remember the caption", "Enter")
            wait_for(screen, "Message note saved")
            assert "Remember the caption" in task(proof)["notes"]
            keys(":", "reassign-task", "Enter", "bearing", "Enter")
            wait_for(screen, "Correspondence  4/4")
            assert "Remember the caption" not in task(proof)["notes"]
            keys("Space", "m", "k", "k", "Enter", "Space", "c", "j", "Enter")
            wait_for(screen, "[personal 2M 1T]")
            keys(":", "wrong-context", "Enter", "studio", "Enter")
            wait_for(screen, "Staged wrong-context")
            keys(":apply", "Enter")
            assert "wrong-context studio" in wait_for(screen, "Enter apply")
            keys("Enter")
            moved = wait_for(screen, "Applied 1 choice in personal")
            assert "[pilot 2M 2T]" in moved and "Triage  1/2" in moved, moved
        note = next(m for m in read(cli, "list")["messages"] if m["note"] == "Remember the caption")
        assert note["issue"] != proof and note["note"] in task(note["issue"])["notes"]
        review(note["id"], "unlink-task", "studio")
        assert (
            message(note["id"])["issue"] is None
            and note["note"] not in task(note["issue"])["notes"]
        )
        review(note["id"], "assign-task " + proof, "studio")
        assert note["note"] in task(proof)["notes"]
        edit(proof, "unproject")
        assert not task(proof)["project"]
        assert "project" in run(
            cli,
            "edit",
            proof,
            "--revision",
            str(task(proof)["revision"]),
            "project Garden",
            ok=False,
        )
        version = str(task(proof)["revision"])
        command = [
            "edit",
            proof,
            "--revision",
            version,
            "--request-id",
            str(uuid.uuid4()),
            "subtask Compare paper",
        ]
        child = read(cli, *command)["issue"]
        assert read(cli, *command)["issue"] == child
        assert task(child)["parent"] == proof
        edit(child, "item First sheet")
        edit(child, "check 1")
        assert task(child)["checklist"] == [{"text": "First sheet", "done": True}]
        edit(child, "remove-item 1")
        assert "cycle" in run(
            cli,
            "edit",
            proof,
            "--revision",
            str(task(proof)["revision"]),
            "parent " + child,
            ok=False,
        )
        edit(child, "unparent")
        assert not task(child)["parent"] and not task(child)["checklist"]
        edit(child, "parent " + proof)
        assert "changed" in run(cli, "edit", child, "--revision", "1", "done", ok=False)
        other = read(cli, "edit", "personal", "--revision", "0", "new-task Pack supplies")["issue"]
        assert task(other)["context"] == "personal"
        assert all(t["issue"] != other for t in read(cli, "update", "--context", "studio")["open"])
        assert task(proof)["note"] == "Check paper stock"
        read(cli, "samples")
        assert task(proof)["project"] is None
        assert read(cli, "status")["pending"] == 0

        # A reply inherits the task even if its own recipient would route elsewhere.
        maildir = root / "workflows/worker/maildir/INBOX/new"
        template = (ROOT / "src/prototype/first.eml").read_text()
        reply = (ROOT / "src/prototype/reply.eml").read_text()
        (maildir / "late").write_text(reply.replace(FIRST, winter))
        (maildir / "standalone").write_text(template)
        read(cli, "ingest")
        assert message(REPLY)["issue"] == proof and message(REPLY)["contexts"] == ["studio"]
        assert not message(REPLY)["seen"] and not message(REPLY)["reviewed"]
        review(FIRST, "add-context studio", "pilot")
        review(FIRST, "acknowledge", "pilot")
        assert message(FIRST)["reviewed_contexts"] == ["pilot"] and not message(FIRST)["reviewed"]
        review(FIRST, "wrong-context personal", "studio")
        assert message(FIRST)["contexts"] == ["pilot", "personal"] and not message(FIRST)["seen"]
        review(FIRST, "ignore-sender", "personal")
        assert all(m["id"] != FIRST for m in read(cli, "list")["messages"])
        (maildir / "blocked").write_text(template.replace(FIRST, "blocked@oak.example"))
        (maildir / "different").write_text(
            template.replace(FIRST, "different@oak.example").replace("studio@", "studio+press@")
        )
        routes = read(cli, "ingest")
        assert (
            next(r["route"] for r in routes if r["id"] == "blocked@oak.example") == "ignore-sender"
        )
        review("different@oak.example", "ignore", "pilot")
        assert (
            message("different@oak.example")["ignored"]
            and not message("different@oak.example")["summary"]
        )
        final = read(cli, "list")
    with serve(cli, env):
        assert read(cli, "list") == final
    print(
        "Passed context triage, full text search, message links and notes, projects, task hierarchy, checklist, sender suppression and restart"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    args = parser.parse_args()
    binary = args.binary.resolve()
    with tempfile.TemporaryDirectory(prefix="mra-test-", dir="/tmp") as directory:
        root = Path(directory)
        cli = [binary, "prototype", "--dir", root / "home"]
        with database(root, disposable=True) as (db, container):
            classification(root, cli, db, container)
            upgrade(root, cli, db, container)
            retire_briefing(root, cli, db, container)
            workflows(root, cli, db, container)
            test(root, cli, db, container)


if __name__ == "__main__":
    main()
