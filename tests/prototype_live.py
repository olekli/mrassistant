#!/usr/bin/env python3
"""Rehearse the live path with real PostgreSQL, Maildir, notmuch and a simulated provider."""

import argparse
import datetime as dt
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
from contextlib import contextmanager, nullcontext
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from prototype import (
    DATABASE,
    DB_ENV,
    ROOT,
    ReaderPane,
    database,
    read,
    run,
    serve,
    sql,
    wait_for,
    workspace,
)

sys.path[:0] = [str(ROOT / "examples/pilot"), str(ROOT / "src")]
from flags import Flags, apply, observed
from icloud import events
from worker import Adapter, Analysis, Mailbox, Server, registers

POLICIES = ROOT / "tests/fixture-policy.toml"
NOW = dt.datetime.now(ZoneInfo("Europe/Berlin"))
TODAY = NOW.date().isoformat()
TOMORROW = (NOW.date() + dt.timedelta(days=1)).isoformat()
ORDERS = "bestellungen"


def ensure_source(
    root,
    uid,
    mid,
    subject,
    body,
    *,
    sender="Demo <offer+sales@sender.test>",
    parent=None,
    seen=False,
    old=False,
    sent=None,
):
    inbox = root / "maildir/INBOX"
    msg = EmailMessage()
    msg["Message-ID"] = f"<{mid}>"
    if parent:
        msg["In-Reply-To"] = f"<{parent}>"
    msg["From"] = sender
    msg["To"] = "Somebody <me@signup.test>"
    msg["Date"] = sent or (NOW - dt.timedelta(days=365 if old else 0)) + dt.timedelta(
        seconds=uid
    )
    msg["Subject"] = subject
    msg.set_content(body)
    if mid == "root@demo.test":
        msg.add_alternative(
            '<h1>HTML pump details</h1><a href="https://parts.example/test">Service code</a>'
            '<script>danger()</script><img src="https://tracking.example/">',
            subtype="html",
        )
    (inbox / "cur" / f"demo-{uid},U={uid}:2,{'S' if seen else ''}").write_bytes(
        msg.as_bytes()
    )
    # Local and remote IDs in isync need not coincide.
    (inbox / ".mbsyncstate").write_text(
        f"FarUidValidity 500\nNearUidValidity 91\nMaxPulledUid {10000 + uid}\nMaxPushedUid 0\n\n"
        + "".join(f"{10000 + i} {i} S\n" for i in range(1, uid + 1))
    )


class IMAP:
    def __init__(self):
        self.stores = []
        self.lookups = []
        self.duplicate = False
        self.seen = False
        self.validity = b"500"
        self.lose_reply = False

    def login(self, user, password):
        assert (user, password) == ("fixture", "test-only")

    def sync(self, flags, call):
        auth = {"host": "imap.invalid", "user": "fixture", "pass": "test-only"}
        with (
            patch("flags.account", return_value=auth),
            patch("flags.imaplib.IMAP4_SSL", return_value=nullcontext(self)),
        ):
            return flags.sync(call)

    def select(self, box, readonly=False):
        assert box == "INBOX"
        return "OK", []

    def response(self, name):
        assert name == "UIDVALIDITY"
        return name, [self.validity]

    def uid(self, op, *args):
        if op == "SEARCH":
            if args[1] == "UNSEEN":
                return "OK", [b"" if self.seen else b"10001"]
            if args[1] == "UID":
                return "OK", [b"10001 10002 10090"]
            self.lookups.append(args[-1])
            if args[-1] == '"<old7@demo.test>"':
                # The second copy has not been pulled into the Maildir yet.
                return "OK", [b"10007 20007"]
            return "OK", [b"10001 10002" if self.duplicate else b"10001"]
        if op == "FETCH" and "PEEK" in args[1]:
            if args[0] in (b"10007", b"20007"):
                return "OK", [(b"1 FETCH", b"Message-ID: <old7@demo.test>\r\n\r\n")]
            return "OK", [(b"1 FETCH", b"Message-ID: <root@demo.test>\r\n\r\n")]
        if op == "STORE":
            assert args[0] == b"10001" and args[2] == r"(\Seen)"
            assert args[1] in ("+FLAGS.SILENT", "-FLAGS.SILENT")
            self.stores.append(args)
            self.seen = args[1].startswith("+")
            if self.lose_reply:
                self.lose_reply = False
                raise OSError("Connection lost after STORE")
            return "OK", []
        if op == "FETCH":
            state = rb"\Seen" if self.seen else b""
            return "OK", [b"1 (UID 10001 FLAGS (" + state + b"))"]
        raise AssertionError(op)


def flag_details(home):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(8)
        sock.connect(str(home / "state.sock"))
        sock.sendall(b'{"version":7,"request":{"op":"sync_details"}}\n')
        with sock.makefile() as reader:
            result = json.loads(reader.readline())["result"]
    assert result["problem"] is None
    return result["live"]["flag_details"]


def seed_legacy_flags(container):
    # The older service left local duplicates and missing IDs on verification
    # backoff. UID 10007 is unique locally, but ambiguous on the IMAP server.
    sql(
        container,
        """UPDATE pilot.sources SET external_id='old4@demo.test' WHERE uid=10005;
           UPDATE pilot.sources SET external_id=NULL WHERE uid=10006;
           INSERT INTO pilot.flag_queue(message_id,revision,seen,attempts,failure)
           SELECT m.id,m.revision,true,CASE WHEN s.uid=10007 THEN 0 ELSE 3 END,
                  CASE WHEN s.uid<>10007 THEN 'verification' END
           FROM pilot.messages m JOIN pilot.sources s ON s.message_id=m.id
           WHERE s.uid IN (10004,10006,10007);""",
    )


def blocked_flags(home, cli, call, container, imap, flags):
    """Startup must block ambiguous legacy rows before the first worker poll."""
    startup = read(cli, "status")["live"]
    assert startup["blocked_flags"] == startup["pending_flags"] == 2
    assert startup["failed_flags"] == 0
    assert {row["uid"] for row in call("flags")} == {10001, 10007}
    imap.sync(flags, call)
    assert sorted(imap.lookups) == ['"<old7@demo.test>"', '"<root@demo.test>"']
    assert len(imap.stores) == 1 and imap.stores[0][0] == b"10001"
    assert not call("flags")
    status = read(cli, "status")
    assert status["problem"] is None
    live = status["live"]
    assert live["pending_flags"] == live["failed_flags"] == 0
    assert "flag_details" not in live
    assert "flag_details" not in read(cli, "list")["status"]["live"]
    blocked = flag_details(home)
    assert live["blocked_flags"] == len(blocked) == 3
    details = {row["uid"]: row for row in blocked}
    for uid, reason, attempts in (
        (10004, "duplicate", 3),
        (10006, "missing", 3),
        (10007, "duplicate", 1),
    ):
        row = details[uid]
        assert row["reason"] == reason and row["attempts"] == attempts, row
        assert row["subject"] == f"Old mail {uid - 10000}" and row["date"]
        assert row["contexts"] == ["spare-bin"]
        assert row["seen"] is True and row["retry_at"] is None
    assert sql(
        container, "SELECT count(*) FROM pilot.flag_queue WHERE retry_at='infinity'"
    ) == "3"

    # Neither a contradictory IMAP poll nor a forced retry can undo the
    # original decision or cause another lookup or STORE.
    call("seen", rows=[{"uid": uid, "seen": False} for uid in details])
    assert sql(
        container,
        """SELECT count(*) FROM pilot.flag_queue q JOIN pilot.messages m ON m.id=q.message_id
           WHERE q.revision=m.revision AND q.seen AND (m.headers->>'seen')::boolean""",
    ) == "3"
    sql(container, "UPDATE pilot.flag_queue SET retry_at=now()")
    assert not call("flags")
    assert imap.sync(flags, call) is False
    assert len(imap.lookups) == 2 and len(imap.stores) == 1
    assert flag_details(home) == blocked
    sql(
        container,
        "UPDATE pilot.flag_queue SET retry_at='infinity' WHERE failure IN ('duplicate','missing')",
    )
    print("Passed local and remote duplicate IMAP guards, missing IDs and preserved intent")


@contextmanager
def vim_reader(root, cli, *options):
    env = dict(os.environ, HOME=str(root), TERM="xterm-256color", LC_ALL="C.UTF-8")
    for key in ("TMUX", "TMUX_PANE", "MRASSISTANT_PROTOTYPE_WORK_PANES"):
        env.pop(key, None)

    def tmux(*args):
        return run(
            ["tmux", "-f", "/dev/null", "-S", root / "pager.sock"], *args, env=env
        )

    def expect(body):
        return wait_for(lambda: tmux("capture-pane", "-p", "-t", "pilot"), body)

    def keys(*args):
        tmux("send-keys", "-t", "pilot", *args)

    reader = ReaderPane(root, tmux, cli, *options)
    reader.start("--vim")
    try:
        yield keys, expect
        keys(":q", "Enter")
        reader.exited()
    finally:
        tmux("kill-server")
    assert not list((root / "home").glob("mra-reader-*"))


def reading_views(root, cli, *options):
    stub = root / "fake-browser"
    stub.mkdir(exist_ok=True)
    opener = stub / ("open" if sys.platform == "darwin" else "xdg-open")
    result = stub / "opened"
    opener.write_text('#!/bin/sh\nprintf "%s" "$1" > "' + str(result) + '"\n')
    opener.chmod(0o700)
    with (
        patch.dict(os.environ, PATH=str(stub) + os.pathsep + os.environ["PATH"]),
        vim_reader(root, cli, *options) as (keys, expect),
    ):
        expect("The test case is a pump.")
        keys("H")
        assert "Service code [1]" in expect("HTML pump details")
        keys("H")
        expect("The test case is a pump.")
        keys("U")
        expect("Web links")
        keys("Service")
        expect("parts.example/test")
        keys("Enter")
        expect("The test case is a pump.")
        assert result.read_text() == "https://parts.example/test"
        keys("B")
        wait_for(lambda: result.read_text(), ".html")
        page = Path(result.read_text())
        assert page.stat().st_mode & 0o077 == 0
        data = page.read_text()
        assert "Content-Security-Policy" in data and "<h1>HTML pump details" in data
        assert "tracking.example" not in data and "danger()" not in data
        expect("The test case is a pump.")
    assert not page.exists()


def search_archive(root, cli):
    with vim_reader(root, cli) as (keys, expect):
        expect("The test case is a pump.")
        # Body-only match outside the first page. Cancel must preserve the
        # triage queue, and submitting before the debounce must also work.
        keys("//findme")
        assert "Global search   1/1" in expect("1 in Mail")
        keys("Escape")
        expect("The test case is a pump.")
        keys("//findme", "Enter")
        view = expect("Mail · spare-bin  1/1")
        assert "findme" in view and "/findme" in view
        keys("Escape")
        expect("/87")
        keys("//zzunmatchedphrase", "Enter")
        assert "No matches" in expect("0 in Mail")
        keys("C-u", "Wärme")
        expect("1 in Mail")
        keys("Enter")
        expect("The test case is a pump.")
    print("Passed global search beyond the first archive page, cancellation and Unicode")


def pager(root, cli):
    with vim_reader(root, cli, "--neomutt") as (keys, expect):
        assert "NeoMutt" in expect("The test case is a pump.")
        keys("a")
        assert "AB-4857" not in expect("Mail · prints")
        keys("Space", "c", "spa", "Enter")
        expect("[Task]")
        keys("m")
        expect("Mail · spare-bin")
        keys("g", "g")
        expect("Archive text number 89.")
        keys("G")
        expect("Archive text number 10.")
        keys("k")
        expect("Archive text number 11.")
        keys(":older", "Enter")
        expect("81-87/87")
        keys("G")
        expect("findme")
        keys(":newer", "Enter")
        expect("1-80/87")
        keys("g", "g")
        expect("Archive text number 89.")
        keys(":thread", "Enter")
        expect("1-1/1")
        keys("Escape")
        expect("1-80/87")
        keys("/findme", "Enter")
        expect("1-1/1")
        expect("findme")
        keys("Escape")
        expect("1-80/87")
    print("Passed lazy NeoMutt body display, archive navigation, thread and clean exit")


def session_project(root, cli):
    """Use the actual session editor without a live SSH or model connection."""
    fake = root / "interactive"
    fake.mkdir()
    program = fake / "codex"
    program.write_text(
        "#!/bin/sh\nprintf 'Fixture session ready\\n'\nread -r line && touch submitted\n"
    )
    program.chmod(0o700)
    env = dict(
        os.environ,
        PATH=str(fake) + os.pathsep + os.environ["PATH"],
        TERM="xterm-256color",
    )
    with workspace(root, cli, env, vim=True) as (tmux, work, reader):

        def display():
            return tmux("capture-pane", "-p", "-t", reader)

        def keys(*args):
            tmux("send-keys", "-t", reader, *args)

        wait_for(
            lambda: tmux("capture-pane", "-p", "-t", work), "Fixture session ready"
        )
        wait_for(display, "Triage")
        keys("F7")
        wait_for(display, "Project name")
        keys("HeatingX", "C-h", "Enter")
        wait_for(display, "Project · Heating")
        assert [p["name"] for p in read(cli, "list")["projects"]] == ["Heating"]
        keys("Space", "m", "ta", "Enter")
        wait_for(display, "Tasks  1/1")
        keys(":subtask Pending confirmation", "Enter")
        wait_for(display, "Create child of")
        assert len(read(cli, "list")["todos"]) == 1
        keys("Escape")
        wait_for(display, "Tasks  1/1")
        assert len(read(cli, "list")["todos"]) == 1
        for action, field, expected in (
            ("priority P3", "priority", 3),
            ("deadline " + TOMORROW, "deadline", TOMORROW),
            ("schedule " + TODAY, "scheduled", TODAY),
        ):
            keys(":" + action, "Enter")
            wait_for(
                lambda field=field: [read(cli, "list")["todos"][0][field]], expected
            )
        keys("Space", "m", "br", "Enter")
        wait_for(display, "Briefing · All contexts")
        wait_for(display, "Wärmepumpe")
        wait_for(display, "IMAP · 1 queued · 3 skipped   :sync")
        assert "waiting for verification" not in display()
        keys(":syn", "Tab", "Enter")
        wait_for(display, "Mail sync · All contexts")
        wait_for(display, "Skipped · Duplicate Message-ID")
        wait_for(display, "Skipped · Missing Message-ID")
        assert "Old mail 4" in display() and "UID 10004" in display()
        keys("r", "Escape")
        wait_for(display, "Briefing · All contexts")
        wait_for(display, "Wärmepumpe")
        keys("l")
        wait_for(display, "Tasks  1/1")
        assert not list((root / "home/worker/contexts").glob("*/submitted"))
    print(
        "Passed project dialog, Ctrl-h, cancelled subtask, task date and priority editing, Briefing round trip"
    )


def scheduled_worker(root, cli, policies, mailroot, adapter):
    """Exercise the same daemon used by the deployment with an offline CLI."""
    checked = int(dt.datetime.now().timestamp())
    report = dict(checked_at=checked, ok=False, last_success=checked - 130, interval_seconds=120)
    (mailroot / "index/mrassistant-mail-sync.json").write_text(json.dumps(report))
    for policy in policies:
        context = mailroot / "contexts" / policy["name"]
        context.mkdir(exist_ok=True, parents=True)
        (context / "description").write_text("Fixture description")
    fake = root / "model"
    fake.mkdir()
    program = fake / "codex"
    program.write_text("""#!/usr/bin/env python3
import json,sys
from pathlib import Path
assert "--ephemeral" in sys.argv and "read-only" in sys.argv and "shell_tool" in sys.argv
assert "--ignore-user-config" in sys.argv and "apps" in sys.argv
inputs=json.loads(sys.stdin.read().split("\\n",1)[1])
assert "contexts" not in inputs
record,=inputs["records"]
assert record["task_note"] in ("Daily note", "Checklist: call caretaker")
assert not record["messages"]  # The linked sender was explicitly suppressed.
result=dict(index=0,summary="Daily note processed",project=None,priority=None,scheduled=None,deadline=None)
if record["task_note"].startswith("Checklist"):
 result.update(summary="Immediate note processed",checklist=["Call caretaker"])
Path(sys.argv[sys.argv.index("--output-last-message")+1]).write_text(json.dumps({"results":[result]}))
assert "--json" in sys.argv
print(json.dumps({"type":"mrassistant.model","model":"offline-test"}))
print(json.dumps({"type":"turn.completed","usage":{"input_tokens":11,"cached_input_tokens":3,"output_tokens":5}}))
""")
    program.chmod(0o700)
    env = {
        "PATH": str(fake) + os.pathsep + os.environ["PATH"],
        "HOME": str(fake),
        "LANG": "C.UTF-8",
    }
    daemon = subprocess.Popen(
        [
            sys.executable,
            "-IBu",
            ROOT / "examples/pilot/worker.py",
            "--root",
            mailroot,
            "--adapter",
            adapter,
            "--model",
            "--model-interval",
            "1",
            "--register",
        ],
        env=env,
    )
    try:
        wait_for(lambda: json.dumps(read(cli, "list")["todos"]), "Daily note processed")
        # A successful archive scan should never clear the runtime's failure.
        wait_for(lambda: json.dumps(read(cli, "status")["live"]), '"mail_sync":')
        assert read(cli, "status")["live"]["mail_sync"] == report
        wait_for(
            lambda: json.dumps(read(cli, "status")["live"]["contexts"]["prints"]),
            '"pending": false',
        )
        live = read(cli, "status")["live"]
        assert live["inference"]["blocked"]["mail_classify"] == "denied"
        assert live["pending_analysis"] == 1
        assert live["contexts"]["prints"]["notes"] == 3
        # No update request or clock change. Use the actual background poller.
        task = next(t for t in read(cli, "list")["todos"] if t["summary"] == "Daily note processed")
        read(cli, "edit", task["key"], "--revision", str(task["revision"]),
             "--request-id", str(uuid4()), "note Checklist: call caretaker")
        wait_for(lambda: json.dumps(read(cli, "list")["todos"]), "Immediate note processed")
        assert any(t["key"] == task["key"] and t["checklist"][-1]["text"] == "Call caretaker"
                   for t in read(cli, "list")["todos"])
        live_context = read(cli, "status")["live"]["contexts"]["prints"]
        assert not live_context["pending"] and live_context["notes"] == 4
        print("Passed immediate task instructions with no daily or manual request")
    finally:
        daemon.terminate()
        daemon.wait(timeout=10)
    assert daemon.returncode == 0
    usage = read(cli, "usage", "--since", "24h")
    totals = usage["totals"]
    assert totals["calls"] == totals["measured"] == 2
    assert totals["total_tokens"] == 16 * totals["calls"]
    assert totals["cached_input_tokens"] == 3 * totals["calls"]
    assert [row["activity"] for row in usage["activities"]] == ["task_update"]
    assert all(r["gdpr-strict"] is False for r in usage["routes"])
    assert all(row["model"] == "offline-test" for row in usage["groups"])


def receipt_retries(cli, call):
    """A lost acknowledgement never double-counts a provider attempt."""
    identifier = str(uuid4())
    job, = call("next_mail")
    assert job["id"] == "follow-up@demo.test" and job["contexts"] == ["prints"]
    assert job["gdpr-strict"] is False
    target = dict(identity=job["id"], revision=job["revision"])
    start = dict(
        id=identifier, activity="mail_summary", context="prints", items=1,
        targets=[target], **{"gdpr-strict": False},
    )
    finish = dict(id=identifier, ok=False, model=None, usage=None)
    # Invalid starts must leave both the live job and the receipt untouched.
    for fields in (
        {"targets": []},
        {"targets": [dict(target, revision=job["revision"] + 1)]},
        {"activity": "mail_classify"},
        {"gdpr-strict": True},
    ):
        try:
            call("usage_start", **(start | fields))
        except ValueError:
            continue
        raise AssertionError("Invalid model receipt accepted")
    assert not read(cli, "usage")["totals"]["incomplete"]
    for _ in range(2):
        assert call("usage_start", **start) is True
    assert read(cli, "usage")["totals"]["incomplete"] == 1
    for _ in range(2):
        assert call("usage_finish", **finish) is True
    for op, args in [
        ("usage_start", dict(start, items=2)),
        ("usage_finish", dict(finish, ok=True)),
        ("usage_finish", dict(finish, id=str(uuid4()))),
        ("usage_start", dict(start, id=str(uuid4()), activity="invalid")),
    ]:
        try:
            call(op, **args)
        except ValueError:
            continue
        raise AssertionError(f"Unexpected acknowledgement of {op}")
    report = read(cli, "usage")
    row, = [r for r in report["groups"] if r["activity"] == "mail_summary"]
    assert row["calls"] == row["missing"] == row["failed"] == 1
    assert row["total_tokens"] is None and not row["incomplete"]
    assert report["totals"]["total_tokens"] == 16 * report["totals"]["measured"]


def deploy(cli, db, container, base, *, before_migrate=None):
    """Optionally use the operator's role bootstrap and grants in the disposable DB."""
    migrator = db
    if base:
        owner, runtime = secrets.token_hex(24), secrets.token_hex(24)
        uri = db[DB_ENV].partition("@")[2]
        script = (
            (base / "roles.sql")
            .read_text()
            .replace("mrassistant_prototype_live", DATABASE)
        )
        script = script.replace(
            r"\getenv owner_password MIGRATOR", rf"\set owner_password {owner}"
        )
        script = script.replace(
            r"\getenv runtime_password RUNTIME", rf"\set runtime_password {runtime}"
        )
        for _ in range(2):
            sql(container, script)
        migrator = {DB_ENV: f"postgresql://pilot_owner:{owner}@{uri}"}
        db = {DB_ENV: f"postgresql://pilot_runtime:{runtime}@{uri}"}
    if before_migrate:
        before_migrate()
    for _ in range(2):
        run(cli, "migrate", env=migrator)
        if base:
            sql(
                container,
                "SET ROLE pilot_owner;\n" + (base / "permissions.sql").read_text(),
            )
    if base:
        assert (
            sql(
                container,
                """SELECT has_table_privilege('pilot_runtime','pilot.installation','UPDATE'),
                has_table_privilege('pilot_runtime','pilot.outbox','INSERT'),
                has_schema_privilege('pilot_runtime','pilot','CREATE')""",
            )
            == "f|f|f"
        )
        print(
            "Passed role bootstrap, repeated migrations and restricted runtime privileges"
        )
    return db


def rehearse(root, binary, deployment_base=None):
    home = root / "home"
    mailroot = root / "source"
    adapter = root / "adapter"
    adapter.mkdir(mode=0o700)
    cli = [binary, "prototype", "--dir", home]
    options = ["--live-policy", POLICIES, "--adapter-dir", adapter]
    call = Adapter(adapter)
    for folder in ("cur", "new", "tmp"):
        (mailroot / "maildir/INBOX" / folder).mkdir(parents=True)
    (mailroot / "maildir/INBOX/.uidvalidity").write_text("91\n1000\n")
    (mailroot / "mail-sync.lock").touch()
    cutoff = dt.datetime.combine(
        NOW.date() - dt.timedelta(days=10), dt.time(), tzinfo=dt.timezone.utc
    )
    (mailroot / "classify-from").write_text(cutoff.date().isoformat())
    (mailroot / "index").mkdir()
    mailbox = Mailbox(mailroot, adapter)
    ensure_source(
        mailroot,
        1,
        "root@demo.test",
        "Wärmepumpe",
        "The test case is a pump.\n> private quote",
    )
    ensure_source(mailroot, 2, "order@demo.test", "Order 4857", "AB-4857", seen=True)
    ensure_source(mailroot, 3, "old@demo.test", "Old mail", "findme", old=True)
    for i in range(4, 90):
        ensure_source(
            mailroot,
            i,
            f"old{i}@demo.test",
            f"Old mail {i}",
            f"Archive text number {i}.",
            old=True,
            seen=True,
            sent=cutoff + dt.timedelta(seconds=i - 89) if i >= 87 else None,
        )
    env = dict(os.environ, NOTMUCH_CONFIG=str(mailbox.config))
    run(["notmuch"], "new", "--no-hooks", env=env)
    run(["notmuch"], "tag", "+ctx-prints", "--", "id:root@demo.test", env=env)
    run(["notmuch"], "tag", "+ctx-bestellungen", "--", "id:order@demo.test", env=env)
    source = Server(adapter, mailbox)
    source.start()

    def state():
        return read(cli, "list")

    def get(mid):
        return next(m for m in state()["messages"] if m["id"] == mid)

    def review(mid, line, context="prints"):
        args = [
            "review",
            mid,
            "--context",
            context,
            "--request-id",
            str(uuid4()),
            "--revision",
            str(get(mid)["revision"]),
            line,
        ]
        result = read(cli, *args)
        assert result == read(cli, *args)
        return result

    def edit(key, action):
        tasks = [t for t in state()["todos"] if t["key"] == key]
        revision = tasks[0]["revision"] if tasks else 0
        args = [
            "edit",
            key,
            "--request-id",
            str(uuid4()),
            "--revision",
            str(revision),
            action,
        ]
        value = read(cli, *args)
        assert read(cli, *args) == value
        return value["issue"]

    with database(root, disposable=True) as (db, container):
        db = deploy(cli, db, container, deployment_base)
        with serve(cli, db, *options):
            config = call("config")
            assert config == read(cli, "capabilities")
            assert len(config) == 10 and state()["projects"] == []
            assert all(p["name"] != "briefing" and "Briefing" in p["views"] for p in config)
            assert "briefing" not in read(cli, "status")["live"]["contexts"]
            call("check", component="worker", ok=True)
            assert call("feeds") == {
                "calendar": True,
                "registered": False,
                "imported": False,
            }
            assert mailbox.scan(call, config) == 89
            assert mailbox.scan(call, config) == 0
            flags_sql = """SELECT string_agg(archive_only::int::text, '' ORDER BY uid)
                FROM pilot.sources WHERE uid BETWEEN 10087 AND 10089"""
            assert sql(container, flags_sql) == "110"
            # Rehearse a v8 installation using Berlin midnight. An edited
            # message in the affected hour must retain the user's choice.
            sql(
                container,
                """UPDATE pilot.live SET classify_from=NULL;
                   UPDATE pilot.sources SET archive_only=false WHERE uid IN (10087,10088);
                   UPDATE pilot.messages SET revision=revision+1 WHERE id='old87@demo.test';""",
            )
            assert mailbox.scan(call, config) == 0
            assert sql(container, flags_sql) == "010"
            changed_cutoff = call(
                "inventory", max_uid=20000, validity=500, classify_from="2000-01-01"
            )
            assert changed_cutoff["boundary"] == 10089
            assert (
                read(cli, "status")["live"]["classify_from"]
                == cutoff.date().isoformat()
            )
            print(
                "Passed inclusive UTC cutoff, upgrade protection and frozen UID boundary"
            )
            assert call("feeds")["imported"]
            assert read(cli, "status")["live"]["messages"] == 89
            assert read(cli, "status")["live"]["pending_analysis"] == 2
            assert state()["ledger"]["unresolved"][0]["state"] == "pending"
            reading_views(root, cli)
            search_archive(root, cli)
            assert not call("flags")
            if shutil.which("neomutt"):
                reading_views(root, cli, "--neomutt")
                pager(root, cli)
                assert not call("flags")
            assert get("root@demo.test")["triage_contexts"] == ["prints"]
            assert "pump" in read(cli, "list", "--read", "root@demo.test")["body"]
            assert get("order@demo.test")["triage_contexts"] == []
            assert state()["page"]["compact"]
            assert len(state()["page"]["ids"]) == 80
            def scoped(name, *args):
                page = read(cli, "archive", "--context", name, *args)["page"]
                assert page["context_filter"] and page["context"] == name
                return page
            assert scoped("prints")["ids"] == ["root@demo.test"]
            assert scoped("bestellungen")["ids"] == ["order@demo.test"]
            assert scoped("spare-bin")["total"] == 87
            assert len(scoped("spare-bin", "--offset", "80")["ids"]) == 7
            assert scoped("prints", "--query", "findme")["total"] == 0
            assert scoped("spare-bin", "--query", "findme")["ids"] == ["old@demo.test"]
            thread = "thread:" + get("root@demo.test")["thread"]
            assert scoped("prints", "--query", thread)["ids"] == ["root@demo.test"]
            assert scoped("bestellungen", "--query", thread)["ids"] == []
            assert len(read(cli, "archive", "--offset", "80")["page"]["ids"]) == 9
            assert read(cli, "archive", "--query", "findme")["page"]["ids"] == [
                "old@demo.test"
            ]
            assert all(
                not m["triage_contexts"]
                for m in read(cli, "archive", "--query", "findme")["messages"]
                if m["id"] == "old@demo.test"
            )
            assert read(cli, "archive", "--query", "Wärme")["page"]["ids"] == [
                "root@demo.test"
            ]
            print(
                "Passed two history imports, cutoff, pages, body projection, search and live policies"
            )
            assert call("next_tasks") == []
            assert not state()["todos"]
            assert read(cli, "status")["pending"] == 0
            messages = []

            def model(prompt, batch, schema):
                messages.append((prompt, batch))
                results = []
                for r in batch["records"]:
                    assert "private quote" not in json.dumps(r)
                    result = {"index": r["index"], "summary": "Test state"}
                    if "facts" in schema["properties"]:
                        result["facts"] = {
                            "references": ["AB-4857"],
                            "merchant": "Demo",
                            "items": [
                                {"name": "Winter gloves", "amount": "EUR 12"},
                                {"name": "Wool socks", "amount": "EUR 6"},
                            ],
                            # The delivery is confirmed in the register. A bad
                            # estimate cannot strand the rest of the evidence.
                            "expected": "end of next week",
                            "payment": "paid",
                            "instructions": "Use the label",
                            "total": "",
                            "attention": "",
                        }
                    if "contexts" in schema["properties"]:
                        result["contexts"] = [
                            "prints" if r["subject"] == "Another" else "studio-class"
                        ]
                        if r["subject"] == "Re: other":
                            result["contexts"].append("prints")  # old worker returning several
                    results.append(result)
                return results

            model.gdpr_strict = True
            analysis = Analysis(
                mailbox,
                call,
                {"prints": "Personal", "studio-class": "Teaching"},
                model,
            )
            baseline = root / "register"
            baseline.mkdir()
            (baseline / "orders.tsv").write_text(
                "key\titem\tstatus\texpected_date\tstreet\tsource\n"
                "demo:AB-4857:a\tGloves\tdelivered\t\tMain St\torder@demo.test\n"
                f"demo:AB-4857:b\tSocks\tshipped\t{TODAY}\tPark Lane\torder@demo.test\n"
            )
            (baseline / "order-returns.tsv").write_text(
                "key\titem\tstatus\treceived_on\treturn_by\tperiod_days\tsource\n"
                f"demo:AB-4857:a\tGloves\topen\t{NOW.date().isoformat()}\t\t1\torder@demo.test\n"
            )
            (baseline / "order-documents.tsv").write_text(
                "order_key\tdocument_type\tsource\tattachment\n"
                "demo:AB-4857\tinvoice\torder@demo.test\tproof.pdf\n"
            )
            rows = registers(baseline)
            assert call("register", rows=rows)["inserted"] == 4
            assert call("register", rows=rows)["inserted"] == 0
            assert analysis.step() == "mail"
            assert analysis.step() == "mail"
            assert analysis.step() is None
            assert read(cli, "status")["live"]["pending_analysis"] == 0
            ledger = state()["ledger"]
            order = ledger["orders"][0]
            assert (
                order["payment"] == "paid" and order["instructions"] == "Use the label"
            ), order
            assert order["attention"] == [f"Return Gloves by {TOMORROW} (estimate)"], (
                order
            )
            assert len(order["items"]) == 2 and order["delivery"] == "partial"
            assert [(i["name"], i["street"]) for i in order["items"]] == [
                ("Gloves", "Main St"),
                ("Socks", "Park Lane"),
            ]
            update = read(cli, "update", "--context", ORDERS)
            arrivals = update["ledger"]["deliveries_today"]
            assert len(arrivals) == 1 and arrivals[0].endswith("Socks · Park Lane")
            assert order["messages"] == ["order@demo.test"]
            assert order["invoices"] == ["order@demo.test"]
            assert sum(bool(item.get("reminder")) for item in order["items"]) == 1
            assert call("flags") == []
            review("order@demo.test", "ack-reminder AB-4857", ORDERS)
            assert not state()["ledger"]["orders"][0]["attention"]
            print(
                "Passed real register formats, multi-item grouping, return math, reminder and invoice reference"
            )
            review("root@demo.test", "add-context studio-budget")
            assert get("root@demo.test")["triage_contexts"] == [
                "prints",
                "studio-budget",
            ]
            assert not call("flags")[0]["seen"]
            review("root@demo.test", "acknowledge", "studio-budget")
            assert not call("flags")[0]["seen"]
            imap = IMAP()
            flags = Flags(mailbox)
            imap.sync(flags, call)
            assert not imap.stores and call("flags")
            seed_legacy_flags(container)
        with serve(cli, db, *options):
            flags.writable = True
            blocked_flags(home, cli, call, container, imap, flags)
            assert not call("flags") and not imap.seen
            assert imap.stores.pop()[1] == "-FLAGS.SILENT"
            key = review("root@demo.test", "needs-reply Use the service entrance")[
                "issue"
            ]
            assert read(cli, "status")["pending"] == 0
            (job,) = call("next_tasks", original_sources=True)
            assert job["key"] == key and job["summary"] is None
            assert job["messages"][0]["notes"] == [0]
            assert not call("next_tasks", allowed=["task_update"])  # Old worker, no locators
            queued = call("flags")
            assert len(queued) == 1 and queued[0]["seen"]
            assert observed(imap, mailbox.validity, {10001, 10002, 10003}) == {
                10001: False,
                10002: True,
            }
            for change in ("duplicate", "epoch", "uid", "fingerprint"):
                imap.duplicate = change == "duplicate"
                imap.validity = b"501" if change == "epoch" else b"500"
                entry = queued[0].copy()
                if change == "uid":
                    entry["uid"] = 10002
                if change == "fingerprint":
                    entry["fingerprint"] = "0" * 64
                try:
                    apply(imap, mailbox, entry)
                except ValueError:
                    pass
                else:
                    raise AssertionError(f"Unsafe flag write after {change}")
                assert not imap.stores
            imap.lose_reply = True
            imap.sync(flags, call)
            assert imap.seen and len(imap.stores) == 1
            status = read(cli, "status")
            assert status["problem"] is None
            health = status["live"]
            assert health["failed_flags"] == health["pending_flags"] == 1
            assert health["blocked_flags"] == 3
            assert "flag_details" not in health
            retry, *blocked = flag_details(home)
            assert len(blocked) == 3 and retry["reason"] == "verification"
            assert retry["uid"] == 10001 and retry["seen"] is True
            assert retry["subject"] == "Wärmepumpe" and retry["date"]
            assert retry["contexts"] == ["prints", "studio-budget"]
            assert retry["attempts"] == 1 and retry["retry_at"]
            assert imap.sync(flags, call) is False  # backoff
            sql(
                container,
                "UPDATE pilot.flag_queue SET retry_at=now() WHERE failure='verification'",
            )
            imap.sync(flags, call)
            assert not call("flags") and imap.seen
            assert len(imap.stores) == 2 and imap.stores[0] == imap.stores[1]
            health = read(cli, "status")["live"]
            assert health["failed_flags"] == health["pending_flags"] == 0
            assert flag_details(home) == blocked
            imap.seen = False
            flags.next_pull = 0
            imap.sync(flags, call)
            assert not get("root@demo.test")["seen"]
            assert len(imap.stores) == 2
            print(
                "Passed shared review, IMAP identity guards, read and unread writes, lost receipt, retry and inbound change"
            )
            # A shared historical thread keeps both labels. The task is in
            # its second context, which must be the new reply's only label.
            sql(container, """UPDATE pilot.threads SET contexts=ARRAY['studio-budget','prints']
                WHERE id=(SELECT thread_id FROM pilot.messages WHERE id='root@demo.test')""")
            ensure_source(
                mailroot,
                90,
                "child@demo.test",
                "Re: Wärmepumpe",
                "Body",
                parent="root@demo.test",
            )
            ensure_source(mailroot, 91, "new@demo.test", "Re: other", "New case")

            def poll_during_capture(op, **kwargs):
                if op == "capture":
                    # The remote client already read the reply. A poll can
                    # finish in the gap between discovery and the insert.
                    flags.next_pull = 0
                    imap.sync(flags, call)
                return call(op, **kwargs)

            assert mailbox.scan(poll_during_capture, config) == 2
            assert not get("child@demo.test")["seen"]
            flags.next_pull = 0
            imap.sync(flags, call)
            assert get("child@demo.test")["seen"]
            assert len(imap.stores) == 2
            print("Passed IMAP poll between message discovery and capture")
            assert get("child@demo.test")["issue"] == key
            assert get("root@demo.test")["contexts"] == ["prints", "studio-budget"]
            assert get("child@demo.test")["contexts"] == ["prints"]
            assert not get("child@demo.test")["triage_contexts"]
            assert analysis.step(skip_tasks=True) == "mail"
            assert analysis.step(skip_tasks=True) == "mail"
            assert "contexts" in messages[-2][1] and "contexts" not in messages[-1][1]
            assert analysis.step(skip_tasks=True) == "thread"
            thread = get("child@demo.test")["thread"]
            assert get("child@demo.test")["thread_summaries"]
            assert (
                read(cli, "archive", "--query", f"thread:{thread}")["page"]["total"]
                == 2
            )
            new_mail = get("new@demo.test")
            assert new_mail["contexts"] == new_mail["triage_contexts"] == ["studio-class"]
            # Even a late import of the previous service's order register
            # cannot add another context to a post-import delivery.
            late = dict(kind="order", key="demo:AB-4857:c", number="AB-4857",
                        data=dict(source="new@demo.test", item="Hat", status="ordered"))
            assert call("register", rows=[late])["added_membership"] == 0
            assert get("new@demo.test")["contexts"] == ["studio-class"]
            assert get("new@demo.test")["revision"] == new_mail["revision"]
            review("new@demo.test", "wrong-context prints", "studio-class")
            assert get("new@demo.test")["triage_contexts"] == ["prints"]
            assert not call("flags")[0]["seen"]
            assert len(state()["todos"]) == 1
            print(
                "Passed model classification, task and context inheritance, thread summary and correction"
            )
            session_project(root, cli)
            assert not read(cli, "session-project", "--context", "prints", "heating")[
                "created"
            ]
            assignment = call("next_tasks", original_sources=True)[0]
            assert assignment["choices"] == ["Heating"]
            assert assignment["notes"][0]["note"] == "Use the service entrance"
            assert assignment["messages"][0]["subject"] == "Wärmepumpe"
            assert not call("task", result=dict(key=key,digest=job["digest"],summary="Outdated"))
            assert call(
                "task",
                result={
                    "key": key,
                    "project": "Heating",
                    "summary": "Use the service entrance",
                    "digest": assignment["digest"],
                },
            )
            assert not call("next_tasks", original_sources=True)
            edit(key, "priority P1")
            edit(key, "deadline " + TOMORROW)
            edit(key, "schedule " + TODAY)
            edit(key, "note Use external lift")
            assert call("next_tasks", original_sources=True)[0]["task_note"] == "Use external lift"
            with vim_reader(root, cli) as (keys, expect):
                expect("Triage")
                keys("Space", "u")
                expect("Update requested · prints")
                assert read(cli, "status")["live"]["contexts"]["prints"]["pending"]
                keys("Escape")
                expect("Triage")
            update = read(cli, "update", "--context", "prints")
            assert update["queued"] and update["open"][0]["pending_notes"] == 1
            item = call("next_tasks", original_sources=True)[0]
            assert item["task_note"] and not item["notes"] and item["summary"] == "Use the service entrance"
            proposal = {
                "key": key,
                "summary": "Use lift and service entrance",
                "priority": 3,
                "digest": item["digest"],
                "deadline": "2027-01-30",
            }
            edit(key, "priority P2")
            assert call("task", result=proposal) is False
            proposal["digest"] = call("next_tasks", original_sources=True)[0]["digest"]
            assert call("task", result=proposal)
            assert not call("task", result=proposal)
            assert not call("next_tasks")
            t = state()["todos"][0]
            assert (
                t["priority"] == 2
                and t["deadline"] == TOMORROW
                and not t["notes"]
                and t["project"] == "Heating"
            )
            assert state()["planning"]["briefing"][0]["key"] == key
            assert read(cli, "status")["live"]["contexts"]["prints"]["notes"] == 2
            assert get("root@demo.test")["note"] == "Use the service entrance"
            assert read(cli, "archive", "--query", "service entrance")["page"][
                "ids"
            ] == ["root@demo.test"]
            edit(key, "unproject")
            assert not call("next_tasks")
            with vim_reader(root, cli) as (keys, expect):
                expect("Triage")
                keys("Space", "m", "ta", "Enter")
                expect("Tasks  1/1")
                keys(":subtask Arrange lift", "Enter")
                expect("Create child of")
                assert len(state()["todos"]) == 1
                keys("Enter")
                expect("Arrange lift")
                wait_for(lambda: [len(state()["todos"])], 2)
            children = [t for t in state()["todos"] if t["parent"] == key]
            assert [t["title"] for t in children] == ["Arrange lift"]
            subtask = children[0]["key"]
            edit(key, "schedule clear")
            edit(key, "deadline clear")
            edit(subtask, "unproject")
            print(
                "Passed project workflow, note isolation, stale result rejection, manual overrides and Briefing"
            )
            appointments = [
                {
                    "id": "test.ics",
                    "ical": "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nDTSTART:20261222T100000Z\r\n"
                    "DTEND:20261222T110000Z\r\nSUMMARY:An ap\r\n pointment\r\nEND:VEVENT\r\n"
                    "BEGIN:VEVENT\r\nDTSTART:20261222T100000Z\r\nRRULE:FREQ=DAILY\r\nEND:VEVENT\r\nEND:VCALENDAR",
                }
            ]
            imported = list(
                events(appointments, ZoneInfo("Europe/Berlin"), dt.date(2026, 12, 21))
            )
            assert len(imported) == 1 and imported[0]["start"] == "2026-12-22T11:00"
            offset = appointments[0]["ical"].replace(
                ":20261222T100000Z", ";TZID=GMT+0200:20261222T120000"
            )
            assert (
                list(
                    events(
                        [{"id": "test.ics", "ical": offset}],
                        ZoneInfo("Europe/Berlin"),
                        dt.date(2026, 12, 21),
                    )
                )
                == imported
            )
            for value in (imported, imported):
                call("calendar", context="prints", name="default", events=value)
            call("check", component="calendar", ok=True)
            assert not call("feeds")["calendar"]
            with vim_reader(root, cli) as (keys, expect):
                expect("Triage")
                keys("Space", "m", "ca", "Enter")
                expect("Calendar")
                keys(":date 2026-12-22", "Enter")
                expect("An appointment")
                keys(":refresh", "Enter")
                wait_for(lambda: [call("feeds")["calendar"]], True)
            call("calendar", context="prints", name="default", events=None)
            call("check", component="calendar", ok=False)
            assert call("feeds")["calendar"]
            plan = state()["planning"]
            assert (
                len(plan["events"]) == 1
                and plan["events"][0]["title"] == "An appointment"
            )
            assert (
                plan["calendars"][0]["stale"] and not plan["calendars"][0]["writable"]
            )
            assert len(plan["calendars"][0]["contexts"]) == 9
            print(
                "Passed calendar import, local display time, recurring exclusion, outage retention"
            )
            review("new@demo.test", "ignore-sender")
            assert read(cli, "ignored-senders") == ["offer+sales@sender.test"]
            ensure_source(mailroot, 92, "ignored@demo.test", "Ignore this", "Ignore")
            ensure_source(
                mailroot,
                93,
                "different@demo.test",
                "Another",
                "Another",
                sender="offer@sender.test",
            )
            assert mailbox.scan(call, config) == 2
            assert not call("next_mail")
            awaiting, = call("next_mail", strict_allowed=["mail_classify"])
            assert awaiting["id"] == "different@demo.test"
            assert awaiting["gdpr-strict"] is True and not awaiting["contexts"]
            assert not state()["ledger"]["orders"]
            assert not get_if_present(state(), "root@demo.test")
            assert len(state()["todos"]) == 2
            assert read(cli, "status")["live"]["captured"] == 93
            with vim_reader(root, cli) as (keys, expect):
                expect("Briefing · All contexts")
                keys("Space", "c", "pri", "Enter", "u")
                expect("No unread mail without a task")
                keys(":allow-sender", "Enter")
                expect("offer+sales@sender.test")
                keys("Enter")
                expect("Allow future mail")
                keys("Escape")
                expect("Triage")
                assert read(cli, "ignored-senders") == ["offer+sales@sender.test"]
            undo = [
                "allow-sender",
                "offer+sales@sender.test",
                "--request-id",
                str(uuid4()),
            ]
            assert read(cli, *undo)["removed"] and read(cli, *undo)["removed"]
            assert read(cli, "ignored-senders") == []
            assert not get_if_present(state(), "ignored@demo.test")
            assert not sql(
                container, "SELECT digest FROM pilot.thread_summaries LIMIT 1"
            )
            print(
                "Passed exact sender suppression, delayed extraction guards and no automated tasks"
            )
            edit(key, "note Daily note")
            assert call("next_tasks", original_sources=True)
            # A pre-upgrade primary note remains eligible for daily catch-up.
            sql(container, "UPDATE pilot.issues SET note_origin=NULL WHERE note_pending")
            assert not call("next_tasks", original_sources=True)
        source.shutdown()
        source.server_close()
        schedule = root / "scheduled.toml"
        schedule.write_text(POLICIES.read_text().replace("06:00", "00:00", 1))
        options[1] = schedule
        sql(
            container,
            "UPDATE pilot.contexts SET last_day=date '2000-01-01' WHERE name='prints'",
        )
        with serve(cli, db, *options) as service:
            assert read(cli, "status")["live"]["captured"] == 93
            assert len(state()["todos"]) == 2
            assert "unavailable" in run(cli, "calendar-samples", ok=False)
            assert read(cli, "status")["live"]["contexts"]["prints"]["pending"]
            scheduled_worker(root, cli, config, mailroot, adapter)
            # The scheduled Codex daemon had no route for this unassigned
            # message. Only the opted-in, offline classifier may pick it up.
            assert not call("next_mail")
            assert call("next_mail", strict_allowed=["mail_classify"]) == [awaiting]
            assert analysis.step() == "mail"
            assert get("different@demo.test")["triage_contexts"] == ["prints"]
            review("different@demo.test", "acknowledge")
            entry = call("flags")[0]
            assert entry["seen"]
            call(
                "flag_result", id=entry["id"], revision=entry["revision"], verified=True
            )
            call("seen", rows=[{"uid": 10093, "seen": False}])
            assert get("different@demo.test")["triage_contexts"] == ["prints"]
            ensure_source(
                mailroot, 94, "follow-up@demo.test", "Re: Another", "Follow-up",
                parent="different@demo.test", sender="offer@sender.test",
            )
            assert mailbox.scan(call, config) == 1
            receipt_retries(cli, call)
        assert service.returncode == 0
        with serve(cli, db, *options):
            assert not read(cli, "status")["live"]["contexts"]["prints"]["pending"]
            assert not call("next_tasks")
            assert len(state()["todos"]) == 2
        print(
            "Passed daily catch-up, daemon restart, externally reopened mail and no duplicate processing"
        )


def get_if_present(state, mid):
    return next((m for m in state["messages"] if m["id"] == mid), None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--deployment-base", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="mra-live-") as tmp:
        rehearse(Path(tmp), args.binary.resolve(), args.deployment_base)
