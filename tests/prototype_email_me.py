"""Rehearse opt-in task intake with a disposable Maildir, PostgreSQL and fake broker."""

import argparse
import datetime as dt
import json
import os
import tempfile
from email.message import EmailMessage
from email.parser import BytesParser
from email.policy import default
from pathlib import Path
from unittest.mock import patch

from prototype_drafts import request
from prototype_live import (
    Adapter,
    Analysis,
    Mailbox,
    Server,
    database,
    deploy,
    ensure_source,
    read,
    run,
    serve,
    sql,
)
from broker import Broker, Failure
from mailbox_source import email_me, fields
from test_pilot_broker import caps, response

AUTH = (
    b'Authentication-Results: mx.example.test; dmarc=pass (p=QUARANTINE) header.from="emailmeapp.net";\r\n'
    b' dkim=pass header.d="amazonses.com"; dkim=pass header.d="emailmeapp.net" header.s="m1"\r\n'
)
TRACE = b"Received: by mx.example.test\r\n"
SENDER = "Email Me <info@emailmeapp.net>"
SUBJECT = "[emailme]"
TEXT = "Seminarraum bis morgen reservieren."
POLICY = """
[teaching]
description = "Seminar rooms and teaching"
[misc]
description = "Other mail"
fallback = true
"""


def check_evidence():
    def match(raw):
        return email_me(raw, fields(raw, 0)[0])

    payload = (
        f"From: {SENDER}\r\nTo: me@signup.test\r\nSubject: {SUBJECT}\r\n"
        f"Message-ID: <note@demo.test>\r\n\r\n{TEXT}"
    ).encode()
    note = AUTH + TRACE + payload
    assert match(note) == {"authserv_id": "mx.example.test", "transcript": TEXT}
    assert match(note.replace(b"[emailme]", b"[emailme] Library"))
    just_audio = EmailMessage()
    just_audio.set_content(b"synthetic recording", maintype="audio", subtype="x-m4a")
    assert (
        match(
            AUTH
            + TRACE
            + payload.split(b"\r\n\r\n")[0]
            + b"\r\n"
            + just_audio.as_bytes()
        )
        is None
    )
    for bad in (
        payload,
        TRACE + AUTH + payload,
        AUTH + payload,
        AUTH + note,
        note.replace(
            b'dkim=pass header.d="emailmeapp.net"', b"dkim=fail header.d=emailmeapp.net"
        ),
        note.replace(b"dmarc=pass", b"dmarc=fail"),
        note.replace(b"header.from=", b"header.from=evil.test reason="),
        note.replace(b"info@", b"other@"),
        note.replace(b"[emailme]", b"Re: [emailme]"),
        note.replace(b"[emailme]", b"Fwd: [emailme]"),
        note.replace(b"[emailme]", b"[emailme]x"),
        note.replace(TEXT.encode(), b""),
        note.replace(TEXT.encode(), b"> quote\n--\nsignature"),
        note.replace(b"me@signup.test", b"me@signup.test, other@example.test"),
        *(
            f"{name}: x@example.test\r\n".encode() + note
            for name in (
                "From",
                "To",
                "Cc",
                "Subject",
                "References",
                "In-Reply-To",
                "Resent-From",
            )
        ),
    ):
        assert match(bad) is None
    print("Passed receiver trace, signature, address, reply and empty-body checks")


def rehearse(root, binary, base):
    home, adapter, mailroot = [root / n for n in ("home", "adapter", "source")]
    for folder in (adapter, mailroot / "index"):
        folder.mkdir(parents=True, mode=0o700)
    cli = [binary, "prototype", "--dir", home]
    policy = root / "policy.toml"
    policy.write_text(POLICY)
    options = ["--live-policy", policy, "--adapter-dir", adapter]
    call = Adapter(adapter)
    inbox = mailroot / "maildir/INBOX"
    for folder in ("cur", "new", "tmp"):
        (inbox / folder).mkdir(parents=True)
    (inbox / ".uidvalidity").write_text("91\n1000\n")
    (mailroot / "mail-sync.lock").touch()
    (mailroot / "classify-from").write_text("2026-11-01")
    mailbox = Mailbox(mailroot, adapter)

    def put(uid, *, mid=None, body=TEXT, auth=AUTH, to=b"me@signup.test", **kwargs):
        ensure_source(
            mailroot,
            uid,
            mid or f"{uid}@demo.test",
            SUBJECT,
            body,
            sender=SENDER,
            sent=dt.datetime.fromisoformat("2026-12-30T12:00:00+01:00"),
            **kwargs,
        )
        path = next((inbox / "cur").glob(f"demo-{uid},*"))
        raw = path.read_bytes().replace(b"me@signup.test", to)
        msg = BytesParser(policy=default).parsebytes(raw)
        msg.add_attachment(
            b"synthetic recording",
            maintype="audio",
            subtype="x-m4a",
            filename="Voice.m4a",
        )
        path.write_bytes(auth + TRACE + msg.as_bytes())

    def configure(enable):
        state = request(home, {"op": "get_settings"}, version=7)["result"]
        cfg = state["config"].split("[mail.primary]")[0]
        if enable:
            cfg += '\n[mail.primary]\naddress = "me@signup.test"\nemail_me_authserv_id = "mx.example.test"\n'
        saved = request(
            home,
            {"op": "save_settings", "revision": state["revision"], "config": cfg},
            version=7,
        )
        assert "result" in saved, saved
        assert "email_me" not in call("source_settings")

    put(1, seen=True)
    env = dict(os.environ, NOTMUCH_CONFIG=str(mailbox.config))
    run(["notmuch"], "new", "--no-hooks", env=env)
    with (
        database(root, disposable=True) as (db, container),
        Server(adapter, mailbox) as source,
    ):
        db = deploy(cli, db, container, base)
        source.start()
        with serve(cli, db, *options):
            sql(
                container, "UPDATE pilot.live SET reply_senders=ARRAY['me@signup.test']"
            )
            config = call("config")
            configure(True)
            assert mailbox.scan(call, config) == 1
            configure(False)
            put(2)
            assert mailbox.scan(call, config) == 1
            configure(True)
            put(3, auth=AUTH.replace(b"mx.example.test", b"other.example.test"))
            put(4, to=b"other@signup.test")
            put(5, auth=b"")
            put(6, parent="1@demo.test")
            put(7)
            assert mailbox.scan(call, config) == 5
            assert (
                sql(
                    container,
                    "SELECT uid FROM pilot.sources WHERE headers ? 'email_me'",
                )
                == "10007"
            )
            assert (
                sql(
                    container,
                    "SELECT count(*) FROM pilot.sources WHERE headers::text LIKE '%Seminarraum%'",
                )
                == "0"
            )
            # Settle the ordinary classifications. No model can turn one
            # of them into a task by including a title in the response.
            ordinary = [
                dict(
                    id=f"{i}@demo.test",
                    revision=0,
                    contexts=["misc"],
                    summary="Regular",
                )
                for i in range(2, 6)
            ]
            try:
                call("analysis", rows=[dict(ordinary[0], task_title="Injected")])
            except ValueError:
                pass
            else:
                raise AssertionError("Unexpected task accepted")
            assert call("analysis", rows=ordinary) == 4
            print(
                "Passed history, disabled option, mismatched receiver, ordinary mail and reply checks"
            )

        with serve(cli, db, *options):
            broker = Broker(call, "https://fake", None, None)
            with patch("broker.exchange", return_value=(200, caps())):
                broker.refresh()
            analysis = Analysis(
                mailbox,
                call,
                {"teaching": "Rooms", "misc": "Other"},
                broker=broker,
                fallback="misc",
            )

            def next_note():
                rows = call("next_mail", strict_allowed=["mail_classify"])
                assert (
                    len(rows) == 1 and rows[0]["email_me"] and rows[0]["gdpr-strict"]
                ), rows
                return rows

            def answer(*args):
                data = json.loads(args[-1])
                assert data["gdpr-strict"] and data["activity"] == "mail_classify"
                records = json.loads(data["input"])["records"]
                assert len(records) == 1 and records[0]["body"] in (
                    TEXT,
                    "Check the lights.",
                )
                assert (
                    "Voice.m4a" not in data["input"]
                    and "synthetic recording" not in data["input"]
                )
                reply = response(args[-1])
                reply["result"]["results"] = [dict(index=0, **result)]
                return 200, reply

            result = dict(
                contexts=["teaching"],
                summary="Raum für den Kurs buchen.",
                task_title="Raum buchen",
            )
            job = next_note()
            assert job[0]["id"] == "7@demo.test"
            replay = dict(id=job[0]["id"], revision=0, **result)
            try:
                call("analysis", rows=[replay])
            except ValueError:
                pass
            else:
                raise AssertionError("Task created without a model receipt")
            assert not read(cli, "list")["todos"] and not call("flags")
            with patch("broker.exchange", side_effect=answer) as send:
                assert analysis.mail(job) == 1
                assert send.call_count == 1
            assert call("analysis", rows=[replay]) == 0
            assert mailbox.scan(call, config) == 0
            state = read(cli, "list")
            assert len(state["todos"]) == 1
            task = state["todos"][0]
            assert (
                task["title"] == "Raum buchen" and task["deadline"] == "2026-12-31"
            ), task
            message = next(m for m in state["messages"] if m["id"] == "7@demo.test")
            assert not message["triage_contexts"] and message["subject"] == SUBJECT, (
                message
            )
            assert (
                sql(
                    container,
                    """SELECT i.context,i.summary,i.category,m.message_note IS NULL,
                t.issue_id=i.id,m.headers->>'seen' FROM pilot.messages m JOIN pilot.threads t ON t.id=m.thread_id
                JOIN pilot.issues i ON i.id=m.issue_id WHERE m.id='7@demo.test'""",
                )
                == "teaching|Raum für den Kurs buchen.|needs-action|t|t|true"
            )
            assert [(r["uid"], r["seen"]) for r in call("flags")] == [(10007, True)]
            assert (
                sql(
                    container,
                    "SELECT count(*) FROM pilot.model_calls WHERE gdpr_strict AND ok AND activity='mail_classify' AND context IS NULL",
                )
                == "1"
            )
            print(
                "Passed restart, single strict receipt, automatic linkage, deadline, IMAP queue and replay"
            )

            put(8, body="Check the lights.")
            assert mailbox.scan(call, config) == 1
            result["contexts"] = []
            with patch("broker.exchange", side_effect=answer):
                assert analysis.mail(next_note()) == 1
            assert (
                sql(container, "SELECT deadline FROM pilot.issues WHERE context='misc'")
                == "2027-01-02"
            )
            # A syntactically valid but unusable response must never create
            # a task or an IMAP operation, even after three scheduled retries.
            put(9)
            assert mailbox.scan(call, config) == 1
            result["task_title"] = ""
            for attempt in range(3):
                if attempt:
                    sql(
                        container,
                        "UPDATE pilot.sources SET retry_at=now() WHERE uid=10009",
                    )
                with patch("broker.exchange", side_effect=answer) as send:
                    try:
                        assert not analysis.mail(next_note())
                    except Failure as error:
                        assert error.code == "invalid_output"
                    assert send.call_count == 1
            assert (
                sql(
                    container,
                    """SELECT attempts,retry_at='infinity',routed
                        FROM pilot.sources WHERE uid=10009""",
                )
                == "3|t|f"
            )
            assert len(call("flags")) == 2
            print("Passed retry budget and no read or task on failed classification")
            result["task_title"] = "Raum buchen"
            put(10)
            assert mailbox.scan(call, config) == 1

            def disable(*args):
                configure(False)
                return answer(*args)

            with patch("broker.exchange", side_effect=disable):
                assert not analysis.mail(next_note())
            assert sql(container, "SELECT count(*) FROM pilot.issues") == "2"
            assert len(call("flags")) == 2
            configure(True)
            put(11, mid="7@demo.test")
            assert mailbox.scan(call, config) == 1
            assert (
                sql(
                    container,
                    "SELECT count(*) FROM pilot.sources WHERE uid=10011 AND headers ? 'email_me'",
                )
                == "0"
            )
            assert sql(container, "SELECT count(*) FROM pilot.drafts") == "0"
            print(
                "Passed catch-all, default deadline, in-flight opt-out and duplicate delivery checks"
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--deployment-base", type=Path)
    args = parser.parse_args()
    check_evidence()
    with tempfile.TemporaryDirectory(prefix="mra-note-") as tmp:
        rehearse(Path(tmp), args.binary.resolve(), args.deployment_base)
