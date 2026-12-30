#!/usr/bin/env python3
"""Exercise the actual pilot sockets, task reader and persistence without SMTP or Codex."""

import argparse
import json
import os
import shlex
import socket
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from email.parser import BytesParser
from email.policy import SMTP
from email.utils import parsedate_to_datetime
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from prototype_live import (
    POLICIES,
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
    vim_reader,
)
from submission import Sender
from test_pilot_submission import fake_msmtp

NOTE = "Please confirm Friday"
TEXT = "Hallo,\n\nFreitag passt."
EDIT = "Hallo,\n\nSamstag wäre besser."
CONTACT = "Lisa <team+replies@sender.test>"
HISTORY = """Hallo Somebody,
Danke dir für die Unterlagen.

Am Freitag schrieb Somebody <me@signup.test>:
> Liebe Lisa,
> kannst du diese vertraulichen Zahlen prüfen?
> Viele Grüße
> Somebody
"""
STYLE = {
    "salutation": "Moin Lisa,",
    "formality": "du",
    "closing": "Beste Grüße",
    "signature": "Sam",
}


def request(home, req, version=6):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(8)
        sock.connect(str(home / "state.sock"))
        sock.sendall(json.dumps({"version": version, "request": req}).encode() + b"\n")
        return json.loads(sock.makefile().readline())


def rehearse(root, binary, base):
    home, adapter, transport = root / "home", root / "adapter", root / "transport"
    cli = [binary, "prototype", "--dir", home]
    policy = root / "policy.toml"
    policy.write_text(
        POLICIES.read_text().replace("[studio-class]", "[studio-class]\ngdpr-strict=true")
    )
    options = [
        "--live-policy",
        policy,
        "--adapter-dir",
        adapter,
        "--sender-dir",
        transport,
    ]
    mailroot = root / "source"
    for folder in ("cur", "new", "tmp"):
        (mailroot / "maildir/INBOX" / folder).mkdir(parents=True)
    (mailroot / "maildir/INBOX/.uidvalidity").write_text("91\n1000\n")
    (mailroot / "mail-sync.lock").touch()
    (mailroot / "classify-from").write_text("2000-01-01")
    for folder in [adapter, transport, mailroot / "index"]:
        folder.mkdir(mode=0o700)
    mailbox = Mailbox(mailroot, adapter)
    call = Adapter(adapter)
    sender = Sender(transport, fake_msmtp(transport))
    submit_log = transport / "submitted.jsonl"
    model_contexts = {}

    def step():
        with patch.dict(os.environ, PATH=str(transport)):
            return sender.step()

    def model(prompt, batch, schema):
        (record,) = batch["records"]
        assert set(record) == {"index", "mail", "note", "reply_context"}
        assert "summary" not in record["mail"]
        assert "stored-only" not in json.dumps(batch) and "stored-only" not in prompt
        model_contexts[record["mail"]["subject"]] = record["reply_context"]
        assert record["note"] == NOTE and "Freitag?" in record["mail"]["body"]
        assert set(schema["properties"]) == {"body", "index"}
        return [{"body": TEXT, "index": 0}]

    model.gdpr_strict = True
    analysis = Analysis(mailbox, call, {}, model)

    def state():
        return read(cli, "list")

    def get(mid):
        return next(m for m in state()["messages"] if m["id"] == mid)

    def todo(key):
        return next(t for t in state()["todos"] if t["key"] == key)

    def review(mid, line="needs-reply " + NOTE):
        args = [
            "review",
            mid,
            "--revision",
            str(get(mid)["revision"]),
            "--request-id",
            str(uuid4()),
            line,
        ]
        value = read(cli, *args)
        assert read(cli, *args) == value
        return value

    def draft(mid):
        return next(
            m for m in state()["messages"] if m.get("reply", {}).get("source") == mid
        )

    def action(row, name, body=None):
        return {
            "op": "draft",
            "request_id": str(uuid4()),
            "id": row["reply"]["id"],
            "revision": row["revision"],
            "action": name,
            "body": body,
        }

    def change(row, name, body=None):
        command = action(row, name, body)
        result = request(home, command)
        assert "result" in result and result == request(home, command), result
        return result["result"]["state"]

    def add(uid, parent=None, body="Freitag?", **options):
        mid = f"test{uid}@demo.test"
        ensure_source(
            mailroot, uid, mid, "Plan " + str(uid), body, parent=parent, **options
        )
        return mid

    first = add(1)
    original = next((mailroot / "maildir/INBOX/cur").iterdir())
    original.write_bytes(f"Reply-To: {CONTACT}\n".encode() + original.read_bytes())
    add(2, body=HISTORY, sender=CONTACT, old=True)
    for i in range(3, 6):
        add(i)
    add(6, sender=CONTACT)
    env = dict(os.environ, NOTMUCH_CONFIG=str(mailbox.config))
    run(["notmuch"], "new", "--no-hooks", env=env)
    run(["notmuch"], "tag", "+ctx-prints", "--", "*", env=env)
    run(
        ["notmuch"], "tag", "-ctx-prints", "+ctx-studio-class",
        "--", "id:test5@demo.test", env=env,
    )
    source = Server(adapter, mailbox)
    source.start()
    try:
        with database(root, disposable=True) as (db, container):
            db = deploy(cli, db, container, base)
            db["MRASSISTANT_PROTOTYPE_TZ"] = "Europe/Berlin"
            with serve(cli, db, *options):
                assert mailbox.scan(call, call("config")) == 6
                assert not step() and read(cli, "status")["live"]["sender_online"]
                assert not analysis.draft()
                tone = "## Tone\nLongstanding colleague. Friendly, no small talk."
                saved = request(home, {
                    "op": "save_recipient_notes", "context": "prints",
                    "recipient": "team+replies@sender.test", "version": None,
                    "request_id": str(uuid4()), "text": tone,
                }, 7)
                assert saved["result"]["saved"]
                receipt = review(first)
                # Exercise a generated task and mail summary already in storage.
                # Neither belongs in a needs-reply generation request.
                assert sql(container, """
                    UPDATE pilot.messages SET headers = headers || '{"summary":"stored-only mail"}'
                    WHERE id='test1@demo.test';
                    UPDATE pilot.issues SET summary='stored-only task'
                    WHERE id=(SELECT issue_id FROM pilot.messages WHERE id='test1@demo.test')
                    RETURNING summary;
                """) == "stored-only task"
                pending = draft(first)
                assert pending["reply"]["id"] == receipt["draft"]
                assert pending["reply"]["state"] == "pending"
                assert (
                    pending["issue"] == receipt["issue"]
                    and not pending["triage_contexts"]
                )
                assert pending["id"] not in state()["page"]["ids"]
                assert len(request(home, {"op": "list"}, 5)["result"]["messages"]) == 6
                assert not step() and not submit_log.exists()
                assert analysis.draft() and not analysis.draft()
                ready = draft(first)
                assert ready["to"] == "team+replies@sender.test"
                assert ready["from"] == "me@signup.test"
                assert ready["subject"] == "Re: Plan 1"
                assert ready["reply"].get("bcc") is None
                assert "error" in request(
                    home, dict(action(ready, "send"), bcc="extra@demo.test"), version=7
                )
                evidence = model_contexts["Plan 1"]
                assert evidence["recipient_notes"] == tone
                assert tone not in str(ready)
                assert evidence["recipient_name"] == "Lisa"
                assert evidence["confirmed_style"] is None
                assert evidence["suggestion"]["salutation"] == "Liebe Lisa,"
                assert evidence["suggestion"]["formality"] == "du"
                assert [e["source"] for e in evidence["examples"]] == [
                    "quoted",
                    "received",
                ]
                assert "vertraulichen" not in str(evidence) and "@" not in str(evidence)
                confirm = {
                    "op": "contact_edit",
                    "request_id": str(uuid4()),
                    "context": "prints",
                    "id": ready["reply"]["id"],
                    "revision": ready["revision"],
                    "version": None,
                    "style": STYLE,
                }
                assert request(home, confirm)["result"]["confirmed"]
                assert read(cli, "list", "--read", ready["id"])["body"] == TEXT
                assert get(first)["note"] == NOTE
                assert not step() and not submit_log.exists()
                print(
                    "Passed deduplicated review, automatic draft, Reply-To and virtual message isolation"
                )
                for bad in [
                    action(ready, "edit", "\n"),
                    action(ready, "send", "unreviewed"),
                    action(ready, "from", "unconfigured@demo.test"),
                    action(ready, "task", ""),
                ]:
                    assert "error" in request(home, bad)
                try:
                    call("next_submission", senders=sender.senders)
                except ValueError:
                    pass
                else:
                    raise AssertionError("Model worker claimed a submission")

                # A session may have created new mail before the task existed.
                # The reader offers only its header until it has been linked.
                loose = str(uuid4())
                sql(container, f"""
                    INSERT INTO pilot.drafts(id,state,session_context,recipient,subject,body)
                    VALUES('{loose}','ready','prints','desk@demo.test',
                           'Unassigned draft','Unsent original body');
                """)
                choices = {"op": "attach_drafts", "context": "prints"}
                assert request(home, choices)["result"] == [{
                    "id": loose, "revision": 1, "to": "desk@demo.test", "subject": "Unassigned draft"
                }]
                loose_id = f"<reply:{loose}>"
                assert all(m["id"] != loose_id for m in state()["messages"])
                with vim_reader(root, cli) as (keys, expect):
                    expect("Triage")
                    keys("Space", "m", "ta", "Enter", ":attach", "Enter")
                    expect("Unassigned draft")
                    keys("Unassigned", "Enter", "l")
                    expect("Unsent original body")
                    linked = get(loose_id)
                    assert linked["issue"] == receipt["issue"]
                    assert request(home, choices)["result"] == []
                    keys(":unlink-task", "Enter")
                    expect("Freitag passt")
                assert all(m["id"] != loose_id for m in state()["messages"])
                assert "error" in request(home, action(linked, "task", receipt["issue"]))
                orphan = next(m for m in request(home, dict(choices, op="outbox"))["result"]
                              if m["id"] == loose_id)
                assert orphan["issue"] is None and orphan["reply"]["body"] == "Unsent original body"
                assert change(orphan, "discard") == "discarded"
                assert not step() and not submit_log.exists()
                print("Passed attaching and unlinking an unassigned draft from the task reader")

                editor = root / "fake editor"
                editor.write_text(
                    "#!/bin/sh\nset -eu\n"
                    'test "$1" = "draft editor"\nshift\n'
                    'case "$1" in */recipient.md)\n'
                    '    grep -q "Longstanding colleague" "$1"\n'
                    '    printf "\\nKeep paragraphs short.\\n" >> "$1"\n'
                    '    exit 0 ;;\n'
                    '*/cc.txt)\n'
                    '    grep -qx "old@demo.test" "$1"\n'
                    '    : > "$1"\n'
                    '    exit 0 ;;\n'
                    'esac\n'
                    'grep -q "Freitag passt" "$1"\n'
                    'printf "Hallo,\\r\\n\\r\\nSamstag wäre besser.\\r\\n" > "$1"\n'
                )
                editor.chmod(0o700)
                with (
                    patch.dict(
                        os.environ,
                        EDITOR=shlex.join([str(editor), "draft editor"]),
                        VISUAL="/bin/false",
                    ),
                    vim_reader(root, cli) as (keys, expect),
                ):
                    expect("Triage")
                    keys("Space", "m", "ou", "Enter")
                    expect("Freitag passt")
                    keys("R")
                    expect("Recipient files")
                    keys("Enter")
                    expect("Keep paragraphs short.")
                    query = dict(op="recipient_notes", context="prints", recipient=ready["to"])
                    assert request(home, query, 7)["result"]["text"] == tone
                    keys("Escape")
                    expect("Freitag passt")
                    keys("P")
                    expect("Keep paragraphs short.")
                    keys("y")
                    expect("Recipient notes saved")
                    assert "Keep paragraphs short." in request(home, query, 7)["result"]["text"]
                    assert draft(first)["revision"] == ready["revision"] and not submit_log.exists()
                    print("Passed Outbox recipient directory, $EDITOR, cancellation and explicit save")
                    keys("Space", "m", "ta", "Enter", "l")
                    expect("Draft · not sent")
                    keys("i")
                    expect("Samstag wäre besser.")
                    assert draft(first)["reply"]["body"] == EDIT
                    keys(":draft-from", "Enter")
                    expect("2 choices")
                    keys("Down", "Enter")
                    expect("team@signup.test")
                    keys(":draft-cc old@demo.test", "Enter")
                    expect("Cc saved")
                    assert draft(first)["cc"] == "old@demo.test"
                    keys(":draft-cc", "Enter")
                    expect("Cc cleared")
                    assert draft(first)["cc"] == ""
                    copies = "alex@demo.test, info@demo.test"
                    keys(":draft-cc " + copies, "Enter")
                    expect("Cc saved")
                    copied = draft(first)
                    assert copied["cc"] == copies and copied["reply"]["body"] == EDIT
                    # A client which did not acknowledge the copies cannot send.
                    assert "error" in request(home, action(copied, "send"))
                    keys(":discard-draft", "Enter")
                    expect("y discard")
                    keys("Escape")
                    expect("Samstag wäre besser.")
                    keys(":send-draft", "Enter", "Enter")
                    assert copies in expect("y send now")
                    assert not step() and not submit_log.exists()
                    assert "error" in request(home, action(ready, "send"))
                    keys("y")
                    expect("Queued")
                    assert step() and not step()
                    keys("r")
                    expect("Sent reply")
                assert not list(home.glob("mra-edit-*"))
                sent = draft(first)
                assert (
                    sent["reply"]["state"] == "sent"
                    and sent["from"] == "team@signup.test"
                )
                assert "error" in request(home, action(sent, "send"))
                mail = BytesParser(policy=SMTP).parsebytes(
                    (transport / "submitted.eml").read_bytes()
                )
                assert mail["To"] == ready["to"] and mail["From"] == sent["from"]
                assert sent["cc"] == copies == str(mail["Cc"])
                assert mail["Bcc"] is None
                assert mail.get_content().replace("\r\n", "\n") == EDIT
                assert mail["In-Reply-To"] == "<" + first + ">"
                outgoing = str(mail["Message-ID"])[1:-1]
                # The real inbox copy may arrive before the next reply.
                # It belongs in Mail, not alongside the virtual task reply.
                ensure_source(
                    mailroot, 7, outgoing, "Re: Plan 1", EDIT,
                    sender="Team <team@SIGNUP.TEST>", parent=first,
                )
                follow = add(8, outgoing)
                assert mailbox.scan(call, call("config")) == 2
                copy = get(outgoing)
                assert outgoing in state()["page"]["ids"]
                assert copy["route"] == "sent-copy"
                assert copy["thread"] == sent["thread"] and copy["issue"] is None
                assert not copy["triage_contexts"] and not copy["seen"]
                assert EDIT in read(cli, "list", "--read", outgoing)["body"]
                assert sql(container, f"""
                    SELECT count(*) FROM pilot.mail_work(true) WHERE message_id='{outgoing}';
                    SELECT count(*) FROM pilot.flag_queue WHERE message_id='{outgoing}';
                """).splitlines() == ["0", "0"]
                assert get(follow)["issue"] == receipt["issue"]
                print(
                    "Passed task editor, From picker, explicit confirmation, one submission and reply inheritance"
                )

                # The follow-up inherits a reply task. A second review must
                # never give an existing task a fresh action deadline.
                reused = review(follow, "needs-action")
                assert not reused["created"] and reused["issue"] == receipt["issue"]
                assert todo(reused["issue"])["deadline"] is None
                reply = review("test3@demo.test", "needs-reply")
                assert "draft" not in reply and todo(reply["issue"])["deadline"] is None

                # Use historical mail so accidentally counting from review
                # time (or a later context update) cannot pass this test.
                mid = "test2@demo.test"
                created = review(mid, "needs-action Check the documents")
                assert "draft" not in created and created["created"]
                assert not analysis.draft()
                key = created["issue"]
                sent_day = parsedate_to_datetime(get(mid)["date"]).date()
                expected = (sent_day + timedelta(days=3)).isoformat()
                assert todo(key)["deadline"] == expected

                def process_note(deadline):
                    job = next(t for t in call("next_tasks", original_sources=True) if t["key"] == key)
                    (note,) = job["notes"]
                    result = dict(
                        key=key,
                        digest=job["digest"],
                        summary="Check documents",
                        deadline=deadline,
                    )
                    if "candidates" in job:
                        result.update(relation="independent", target=None, clarification=None, combined_summary=None)
                    assert call("task", result=result)
                    return note["written_on"]

                # Relative instructions use the local day of the note.
                sql(
                    container,
                    "UPDATE pilot.instructions SET created_at='2025-12-31 23:30:00+00' "
                    "WHERE message_id='test2@demo.test' AND consumed_at IS NULL",
                )
                sql(container, "INSERT INTO pilot.projects VALUES ('prints','Unrelated')")
                assert process_note(None) == "2026-01-01"
                assert not any(t["key"] == key for t in call("next_tasks", original_sources=True))
                sql(container, "DELETE FROM pilot.projects WHERE name='Unrelated'")
                assert todo(key)["deadline"] == expected
                review(mid, "message-note Finish by the end of January 2027")
                (proposal,) = [t for t in call("next_tasks", original_sources=True) if t["key"] == key]
                assert proposal["deadline_dates"] == ["2027-01-31"]
                process_note("2027-01-31")
                assert todo(key)["deadline"] == "2027-01-31"
                # An explicit date is protected from inference, but a later
                # explicit instruction can replace or remove it.
                review(mid, "message-note Finish by 2027-02-02")
                process_note("2027-02-02")
                assert todo(key)["deadline"] == "2027-02-02"
                review(mid, "message-note Remove the time limit")
                process_note("clear")
                assert todo(key)["deadline"] is None
                review(mid, "message-note Finish in February instead")
                revision = str(todo(key)["revision"])
                read(cli, "edit", key, "--revision", revision, "deadline 2027-02-12")
                process_note("2027-02-28")
                assert todo(key)["deadline"] == "2027-02-12"
                print("Passed action deadlines, task reuse and immediate note overrides")

                review("test4@demo.test")
                job = call("next_draft")
                assert job["gdpr-strict"] is False
                assert not call("next_draft")
                review("test4@demo.test", "message-note Confirm Saturday")
                assert not call(
                    "draft_result", id=job["id"], revision=job["revision"], result=None
                )
                job = call("next_draft")
                assert job["note"] == "Confirm Saturday"
                assert change(draft("test4@demo.test"), "discard") == "discarded"
                assert not call(
                    "draft_result", id=job["id"], revision=job["revision"], result=None
                )
                assert not any(
                    m.get("reply", {}).get("id") == job["id"]
                    for m in state()["messages"]
                )
                mid = "test5@demo.test"
                review(mid)
                # An ordinary worker cannot even lease a strict draft.
                assert not call("next_draft")
                assert not call("next_draft", strict_allowed=["task_update"])
                assert not Analysis(mailbox, call, {}, lambda *_: []).draft()
                job = call("next_draft", strict_allowed=["reply_draft"])
                assert job["gdpr-strict"] is True and job["context"] == "studio-class"
                assert call(
                    "draft_result", id=job["id"], revision=job["revision"], result=None
                )
                assert change(draft(mid), "retry") == "pending"
                assert analysis.draft()
                assert model_contexts["Plan 5"]["confirmed_style"] is None
                assert change(draft(mid), "discard") == "discarded"
                assert get(mid)["issue"] and get(mid)["note"] == NOTE
                print(
                    "Passed exclusions, failed generation, retry, late result rejection and discard"
                )

                mid = "test6@demo.test"
                review(mid)
                assert analysis.draft()
                evidence = model_contexts["Plan 6"]
                assert evidence["confirmed_style"] == STYLE
                assert not evidence["examples"] and not evidence["suggestion"]
                print(
                    "Passed background reply evidence and confirmed contact preferences"
                )
                # The sender has advertised both identities. Enable blind copies
                # for just one of them, independently of incoming accounts.
                assert not step()
                descriptions = {p["name"]: p["name"] for p in call("config")}
                call("seed_settings", descriptions=descriptions)
                settings = {"op": "get_settings"}
                original_config = request(home, settings, version=7)["result"]["config"]
                identity = draft(mid)["from"]
                assert identity == "me@signup.test"

                def set_bcc(address):
                    config = original_config + (
                        f'\n[mail.archive]\naddress = "{identity}"\nalways_bcc = "{address}"\n'
                    )
                    revision = request(home, settings, version=7)["result"]["revision"]
                    save = {"op": "save_settings", "revision": revision, "config": config}
                    result = request(home, save, version=7)
                    assert "result" in result, result

                set_bcc(draft(mid)["to"])
                assert draft(mid)["reply"].get("bcc") is None
                archive = "archive@demo.test"
                set_bcc(archive)
                assert draft(mid)["reply"]["bcc"] == archive
                intake = call("source_settings")
                assert "always_bcc" not in intake and "archive" not in intake["mail"]
                assert change(draft(mid), "from", "team@signup.test") == "ready"
                assert draft(mid)["reply"].get("bcc") is None
                assert change(draft(mid), "from", identity) == "ready"
                for copies, expected_bcc in [([archive], None), ([], archive)]:
                    edit = dict(action(draft(mid), "cc"), cc=copies)
                    assert request(home, edit, version=7)["result"]["state"] == "ready"
                    assert draft(mid)["reply"].get("bcc") == expected_bcc

                # Reject stale, missing (old client), and forged approvals.
                stale = dict(action(draft(mid), "send"), bcc=archive)
                approved = "records@demo.test"
                set_bcc(approved)
                assert "error" in request(home, stale, version=7)
                row = draft(mid)
                assert row["reply"]["bcc"] == approved
                assert "error" in request(home, action(row, "send"))
                for blind in [None, "extra@demo.test"]:
                    assert "error" in request(
                        home, dict(action(row, "send"), bcc=blind), version=7
                    )

                sql(container, "UPDATE pilot.live SET sender_checked=NULL")
                offline = dict(action(row, "send"), bcc=approved)
                assert "error" in request(home, offline, version=7)
                assert not step()
                commands = [dict(action(row, "send"), bcc=approved) for _ in range(2)]
                with ThreadPoolExecutor(2) as pool:
                    results = list(
                        pool.map(lambda cmd: request(home, cmd, version=7), commands)
                    )
                assert sum("result" in r for r in results) == 1
                winner = next(i for i, r in enumerate(results) if "result" in r)
                set_bcc(archive)
                assert request(home, commands[winner], version=7) == results[winner]
                assert draft(mid)["reply"]["bcc"] == approved
                claim = sender.call("next_submission", senders=sender.senders)
                assert claim["id"] == row["reply"]["id"]
                assert claim["bcc"] == approved
                print("Passed per-identity blind copies, deduplication and approval checks")
                assert not step()
                sql(
                    container,
                    "UPDATE pilot.drafts SET changed_at=now()-interval '10 minutes' WHERE state='sending'",
                )
            with serve(cli, db, *options):
                assert not step()
                assert draft(mid)["reply"]["state"] == "unknown"
                assert draft(mid)["reply"]["bcc"] == approved
                assert "error" in request(home, action(draft(mid), "send"))
                assert len(submit_log.read_text().splitlines()) == 1
                assert draft(first)["reply"]["body"] == EDIT
                print(
                    "Passed stale/offline guards, concurrent send, lost receipt, restart and no automatic retry"
                )

                # A session message with no source can arrive and be routed
                # before its positive SMTP receipt. It stays unread in Mail.
                original_id = str(uuid4())
                original_mid = f"reply.{original_id}@signup.test"
                sql(container, f"""
                    INSERT INTO pilot.drafts(id,state,session_context,sender,recipient,subject,body)
                    VALUES('{original_id}','sending','prints','me@signup.test',
                           'desk@demo.test','Original','Sent text');
                """)
                unknown = f"reply.{claim['id']}@signup.test"
                ensure_source(mailroot, 9, original_mid, "Original", "Sent text", sender=identity)
                ensure_source(mailroot, 10, unknown, "Uncertain", TEXT, sender=identity)
                own_note = add(11, sender=identity)
                assert mailbox.scan(call, call("config")) == 3
                assert call("analysis", rows=[
                    dict(id=source_id, revision=0, contexts=["prints"], summary="Fixture")
                    for source_id in [original_mid, unknown, own_note]
                ]) == 3
                assert get(original_mid)["triage_contexts"] == ["prints"]
                assert sender.call("submission_result", id=original_id, revision=1, outcome="sent")
                assert not get(original_mid)["triage_contexts"] and not get(original_mid)["seen"]
                assert get(unknown)["triage_contexts"] == ["prints"]
                assert get(own_note)["triage_contexts"] == ["prints"]
                assert get(unknown)["route"] != "sent-copy"
                assert get(own_note)["route"] != "sent-copy"
                response = add(12, original_mid)
                assert mailbox.scan(call, call("config")) == 1
                assert get(response)["thread"] == original_id
                assert get(response)["triage_contexts"] == ["prints"]
                review(response, "assign-task " + receipt["issue"])
                sent_id = f"<reply:{original_id}>"
                assert get(sent_id)["issue"] == receipt["issue"]
                assert get(original_mid)["route"] == "sent-copy"
                assert get(original_mid)["issue"] is None
                review(response, "unlink-task")
                assert all(m["id"] != sent_id for m in state()["messages"])
                print("Passed sent copies, delayed receipts and unambiguous incoming replies")

                # This time the pre-receipt copy inherits a task. Once
                # confirmed, only its virtual reply should appear in Task.
                late = str(uuid4())
                late_mid = f"reply.{late}@signup.test"
                sql(container, f"""
                    INSERT INTO pilot.drafts(id,state,session_context,source,sender,recipient,subject,body)
                    VALUES('{late}','sending','prints','{first}','me@signup.test',
                           'desk@demo.test','Late','Sent text');
                """)
                ensure_source(mailroot, 13, late_mid, "Late", "Sent text", sender=identity, parent=first)
                assert mailbox.scan(call, call("config")) == 1
                inherited = get(late_mid)
                assert inherited["issue"] == receipt["issue"]
                assert call("analysis", rows=[
                    dict(id=late_mid, revision=inherited["revision"], contexts=[], summary="Copy evidence")
                ]) == 1
                assert sender.call("submission_result", id=late, revision=1, outcome="sent")
                assert get(late_mid)["issue"] is None and not get(late_mid)["seen"]
                assert get(f"<reply:{late}>")["issue"] == receipt["issue"]
                read(cli, "update", "--context", "prints")
                proposal = next(t for t in call("next_tasks", original_sources=True) if t["key"] == receipt["issue"])
                assert all(row["subject"] != "Late" for row in proposal["messages"])
                review(late_mid, "message-note Keep this explicit note")
                assert get(late_mid)["issue"] == receipt["issue"]
                print("Passed delayed task-copy deduplication and explicit note preservation")

                # This time the receipt arrives before the original's BCC
                # copy. Linking an answer also links the actual mailbox row.
                root = str(uuid4())
                root_mid = f"reply.{root}@signup.test"
                sql(container, f"""
                    INSERT INTO pilot.drafts(id,state,session_context,sender,recipient,subject,body)
                    VALUES('{root}','sending','prints','me@signup.test',
                           'desk@demo.test','Original','Sent text');
                """)
                assert sender.call("submission_result", id=root, revision=1, outcome="sent")
                ensure_source(mailroot, 14, root_mid, "Original", "Sent text", sender=identity)
                answer = add(15, root_mid)
                assert mailbox.scan(call, call("config")) == 2
                review(answer, "assign-task " + receipt["issue"])
                assert get(root_mid)["route"] == "sent-copy"
                assert get(root_mid)["issue"] == receipt["issue"]
                assert all(m["id"] != f"<reply:{root}>" for m in state()["messages"])
                review(root_mid, "unlink-task")
                assert get(answer)["issue"] == receipt["issue"]
                assert all(m["id"] != f"<reply:{root}>" for m in state()["messages"])
                print("Passed single linked sent copy and explicit unlinking")

                # Extra IMAP inboxes use a local ID. Match their RFC ID, but
                # never inherit the primary inbox's thread or context.
                current = request(home, settings, version=7)["result"]
                config = current["config"] + """
[contexts.copies]
description = "Archive inbox"
mail = ["extra"]
[mail.extra]
address = "extra@example.test"
imap_host = "imap.example.test"
credential_ref = "extra"
"""
                save = {"op": "save_settings", "config": config, "revision": current["revision"]}
                assert "result" in request(home, save, version=7)
                account = call("source_settings")["mail"]["extra"]
                inbox_args = dict(account="extra", settings=account, validity=19)
                assert call("account_mail", **inbox_args, initial=0) == 0
                for uid, address in enumerate([identity, "other@example.test"], start=1):
                    headers = {
                        "id": original_mid, "fingerprint": f"{uid:064x}",
                        "from": address, "to": "desk@demo.test", "cc": "", "date": "2026-12-10",
                        "timestamp": 1797000000 + uid, "subject": "Original",
                        "summary": "", "seen": False,
                    }
                    delivery = dict(uid=uid, parents=[], mail=headers, body="Sent text", details={})
                    assert call("account_mail", **inbox_args, delivery=delivery) == uid
                    inbox = get(f"imap:extra:19:{uid}")
                    assert inbox["thread"] != original_id and inbox["contexts"] == ["copies"]
                    assert (inbox["route"] == "sent-copy") == (uid == 1)
                    assert inbox["triage_contexts"] == ([] if uid == 1 else ["copies"])
                print("Passed account-local sent-copy matching and spoofed Message-ID guard")

                # The answer can move to another context without bringing
                # the user's outgoing content there from the original one.
                moved = add(16, original_mid)
                assert mailbox.scan(call, call("config")) == 1
                assert get(moved)["thread"] == original_id
                review(moved, "wrong-context studio-class")
                review(moved, "needs-action")
                assert get(moved)["issue"] is not None
                assert all(m["id"] != sent_id for m in state()["messages"])
                print("Passed context isolation for a moved answer")
    finally:
        source.shutdown()
        source.server_close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--deployment-base", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="mra-replies-") as directory:
        rehearse(Path(directory), args.binary.resolve(), args.deployment_base)
