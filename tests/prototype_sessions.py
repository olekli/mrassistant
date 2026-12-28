#!/usr/bin/env python3
"""Exercise real MCP stdio, scoped sockets, state, Maildir and a fake SMTP program."""

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from email.parser import BytesParser
from email.policy import SMTP
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from socket_fixture import upload_endpoint
from prototype_drafts import request
from prototype_live import (
    POLICIES,
    ROOT,
    Adapter,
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
from submission import Sender
from attachment_downloads import download_pending, save_attachment
import uploads
from test_attachment_text import pdf
from test_pilot_submission import fake_msmtp

MCP = ROOT / "examples/pilot/session_mcp.py"
ORIGINAL = "CaseSensitive@demo.test"
STRICT = "teaching@demo.test"
SENDER = "me@signup.test"


@contextmanager
def session(path):
    with subprocess.Popen(
        [sys.executable, "-IB", MCP, "--socket", path] + (["--codex"] if path.parent.name == "codex" else []),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:

        def rpc(method, **params):
            rid = str(uuid4())
            msg = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
            print(json.dumps(msg), file=proc.stdin, flush=True)
            data = json.loads(proc.stdout.readline())
            assert data["id"] == rid and "error" not in data, data
            return data["result"]

        def invoke(name, *, denied=False, **args):
            result = rpc("tools/call", name=name, arguments=args)
            assert result["isError"] == denied, (name, result)
            text = result["content"][0]["text"]
            return text if denied else json.loads(text)

        try:
            assert rpc("initialize", protocolVersion="2025-06-18")["capabilities"] == {
                "tools": {}
            }
            tools = {t["name"]: t for t in rpc("tools/list")["tools"]}
            names = {k: t["description"] for k, t in tools.items()}
            assert "user_annotation" in names["mail_read"]
            for name in ("mail_attachments", "mail_attachment_read", "mail_download_attachment", "mail_download_status"):
                assert tools[name]["annotations"]["readOnlyHint"] == (name != "mail_download_attachment")
                assert "path" not in tools[name]["inputSchema"]["properties"]
            for name in ("upload_list", "upload_read"):
                assert tools[name]["annotations"]["readOnlyHint"]
                assert not {"context", "path"} & tools[name]["inputSchema"]["properties"].keys()
            assert "reply_context" in names and "reply_context" in names["draft_create"]
            assert "from" not in tools["reply_context"]["inputSchema"]["properties"]
            assert "contact_edit" not in names and "save_recipient_notes" not in names
            assert not tools["recipient_notes_propose"]["annotations"]["readOnlyHint"]
            assert set(tools["recipient_notes_propose"]["inputSchema"]["properties"]) == {"to", "text"}
            for op in ("upload_bytes", "upload_python"):
                assert (op in names) == (path.parent.name == "codex")
            assert "draft_request_send" in names and "draft_send" not in names
            for name in ("draft_create", "draft_edit"):
                schema = tools[name]["inputSchema"]
                assert "from" not in schema["properties"]
                assert "expected_sender" not in schema["properties"]
                assert "task" not in schema["required"] and schema["properties"]["task"]["type"] == "string"
                cc = schema["properties"]["cc"]
                assert "cc" not in schema["required"] and cc["type"] == "array"
                assert cc["items"]["type"] == "string" and cc["maxItems"] == 20
            invoke.names = frozenset(names)
            yield invoke
        finally:
            proc.stdin.close()
            assert proc.wait(timeout=4) == 0


def direct(path, action, args, request_id=None):
    """Use the socket directly to prove the server enforces the tool boundary."""
    frame = {"action": action, "request_id": request_id or str(uuid4()), "args": args}
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(8)
        sock.connect(str(path))
        sock.sendall(json.dumps(frame).encode() + b"\n")
        return json.loads(sock.makefile().readline())


def stamp(row):
    return {"id": row["id"], "revision": row["revision"]}


def approve(home, row, **fields):
    return request(
        home,
        {
            "op": "draft",
            "request_id": str(uuid4()),
            "action": "send",
            "body": None,
            **stamp(row),
            **fields,
        },
        version=7,
    )


def check_uploads(cli, root, mailroot, use, codex, strict):
    """Run the actual watcher, transfer command, source adapter and scoped MCP sockets."""
    catalog = read(cli, "status")["live"]["upload_contexts"]
    assert "prints" in catalog and "studio-class" in catalog and "invoices" not in catalog
    workspace = mailroot / "contexts/prints"
    workspace.mkdir(parents=True)
    (workspace / "AGENTS.md").write_text("Synthetic context")
    laptop = root / "upload-client"
    laptop.mkdir()
    target = laptop / "mrassistant-artifacts/fixture/prints/files/uploads"
    with (
        patch.dict(os.environ, HOME=str(laptop)),
        upload_endpoint(mailroot) as transport,
        patch.object(uploads, "INTERVAL", 0.05),
        uploads.background_uploads("fixture", catalog, transport=transport),
    ):
        deadline = time.monotonic() + 8
        while not target.is_dir() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not use("upload_list")["items"]
        (target / "Room.pdf").write_bytes(pdf())
        while not (items := codex("upload_list")["items"]) and time.monotonic() < deadline:
            time.sleep(0.05)
        item, = items
        assert item["filename"] == "Room.pdf" and "text" not in item
        token = item["upload_id"]
        assert use("upload_read", upload_id=token)["text"].strip() == "Room 21"
        assert not strict("upload_list")["items"]
        strict("upload_read", upload_id=token, denied=True)
        use("upload_read", upload_id=token, context="other", denied=True)
        use("upload_read", upload_id=token, path="../private", denied=True)
        codex("upload_list", limit=31, denied=True)
        codex("upload_read", upload_id="Room.pdf", denied=True)
        raw = codex("upload_bytes", upload_id=token, byte_count=5)
        assert raw["hex"] == b"%PDF-".hex() and raw["next_offset"] == 5
        codex("upload_bytes", upload_id=token, byte_count=4097, denied=True)
        codex("upload_python", upload_id=token, code="print(len(data))", context="other", denied=True)
        codex("upload_python", upload_id=token, code=" " * 8001, denied=True)
        for action, args in (
            ("upload_bytes", {"byte_count": 8}),
            ("upload_python", {"code": "print(len(data))"}),
        ):
            error = direct(root / "tools/vibe/prints.sock", action, dict(args, upload_id=token))
            assert "Codex" in error["error"]
        # A mixed-encoding binary export can't be decoded as one text file.
        original = b"\x00\x02" + "Grüße".encode("cp850") + "東京".encode("utf-16le")
        (target / "mixed.bin").write_bytes(original)
        deadline = time.monotonic() + 8
        while len(items := codex("upload_list")["items"]) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        token = next(i["upload_id"] for i in items if i["filename"] == "mixed.bin")
        assert bytes.fromhex(codex("upload_bytes", upload_id=token, byte_count=64)["hex"]) == original
        codex("upload_read", upload_id=token, denied=True)
        if runtime := os.environ.get("MRA_TEST_UPLOAD_PYTHON"):
            import upload_python

            with patch.object(upload_python, "RUNTIME", Path(runtime)):
                result = codex("upload_python", upload_id=token,
                               code="print(data[2:7].decode('cp850'), data[7:].decode('utf-16le'))")
                assert result["text"].strip() == "Grüße 東京" and not result["truncated"]
            print("Passed original uploaded bytes through isolated Python via the Codex socket")
    print("Passed laptop upload, private server storage and scoped PDF reading in both sessions")


def rehearse(root, binary, base, *, legacy_policy=False):
    home, adapter, transport = root / "home", root / "adapter", root / "transport"
    tools = root / "tools"
    mailroot = root / "source"
    cli = [binary, "prototype", "--dir", home]
    policy = root / "policy.toml"
    catalog = POLICIES.read_text()
    if not legacy_policy:
        catalog = catalog.replace(
            "[studio-class]", "[studio-class]\ngdpr-strict=true"
        )
    # Simulate the old mounted catalog and a stale socket from each provider.
    policy.write_text(catalog + '\n[briefing]\ntriage=false\ndefault_view="briefing"\n')
    options = [
        "--live-policy",
        policy,
        "--adapter-dir",
        adapter,
        "--sender-dir",
        transport,
        "--session-tools-dir",
        tools,
    ]
    for folder in ("cur", "new", "tmp"):
        (mailroot / "maildir/INBOX" / folder).mkdir(parents=True)
    (mailroot / "maildir/INBOX/.uidvalidity").write_text("91\n1000\n")
    (mailroot / "mail-sync.lock").touch()
    (mailroot / "classify-from").write_text("2000-01-01")
    for folder in [adapter, transport, tools, mailroot / "index"]:
        folder.mkdir(mode=0o700)
    for provider in ("codex", "vibe"):
        (tools / provider).mkdir(mode=0o700)
        with socket.socket(socket.AF_UNIX) as old:
            old.bind(str(tools / provider / "briefing.sock"))
    mailbox = Mailbox(mailroot, adapter)
    call = Adapter(adapter)
    sender = Sender(transport, fake_msmtp(transport))

    def step():
        with patch.dict(os.environ, PATH=str(transport)):
            return sender.step()

    def outbox(context="prints"):
        return request(home, {"op": "outbox", "context": context})["result"]

    def sent():
        assert step() and not step()
        return BytesParser(policy=SMTP).parsebytes(
            (transport / "submitted.eml").read_bytes()
        )

    def review(mid, line):
        row = next(m for m in read(cli, "list")["messages"] if m["id"] == mid)
        return read(
            cli,
            "review",
            mid,
            "--revision",
            str(row["revision"]),
            "--request-id",
            str(uuid4()),
            line,
        )

    ensure_source(mailroot, 1, ORIGINAL, "Plan", "Freitag?")
    file = next((mailroot / "maildir/INBOX/cur").iterdir())
    original = BytesParser(policy=SMTP).parsebytes(file.read_bytes())
    original["Reply-To"] = "Alex <team+replies@sender.test>"
    original["Cc"] = "Original copy <original-copy@example.test>"
    original.set_content(
        'Freitag? <a href="https://agenda.example/plan">Plan</a>', subtype="html"
    )
    attachment_bytes = b"Staffing plan\n" + b"x" * 800_000 + b"\nFinal row"
    original.add_attachment(attachment_bytes, maintype="text", subtype="plain", filename="../Plan.txt")
    original.add_attachment(b"Second file", maintype="application", subtype="octet-stream", filename="Plan.txt")
    file.write_bytes(original.as_bytes())
    recipient = "team+replies@sender.test"
    ensure_source(
        mailroot,
        2,
        STRICT,
        "Exam",
        "Sehr geehrter Herr Somebody,\nSecret material",
        sender=f"Alex <{recipient}>",
    )
    ensure_source(mailroot, 3, "task@demo.test", "Linked task", "Saturday")
    ensure_source(mailroot, 4, "withdraw@demo.test", "No reply", "Source will move")
    ensure_source(
        mailroot,
        5,
        "earlier@demo.test",
        "Earlier",
        "Hallo Somebody,\nHast du Zeit?\nPrivate detail\nViele Grüße\nAlex",
        sender=f"Alex <{recipient}>",
        seen=True,
    )
    env = dict(os.environ, NOTMUCH_CONFIG=str(mailbox.config))
    run(["notmuch"], "new", "--no-hooks", env=env)
    run(["notmuch"], "tag", "+ctx-prints", "--", "*", env=env)
    run(
        ["notmuch"],
        "tag",
        "-ctx-prints",
        "+ctx-studio-class",
        "--",
        "id:" + STRICT,
        env=env,
    )
    source = Server(adapter, mailbox)
    source.start()
    try:
        with database(root, disposable=True) as (db, container):
            db = deploy(cli, db, container, base)
            path = tools / "vibe/prints.sock"
            with (
                serve(cli, db, *options),
                session(path) as use,
                session(tools / "codex/prints.sock") as codex,
                session(tools / "vibe/studio-class.sock") as strict,
            ):
                assert (tools / "codex/studio-class.sock").is_socket() == legacy_policy
                assert not list(tools.glob("*/briefing.sock"))
                assert all(p["name"] != "briefing" for p in call("config"))
                check_uploads(cli, root, mailroot, use, codex, strict)
                assert mailbox.scan(call, call("config")) == 5 and not step()
                message = codex("mail_read", message_id=ORIGINAL)
                assert "Freitag?" in message["body"]
                assert "Plan <https://agenda.example/plan>" in message["body"]
                assert (
                    "Plan [1]"
                    in request(
                        home, {"op": "bodies", "ids": [ORIGINAL], "details": False}
                    )["result"][0]
                )
                assert message["user_annotation"] is None and "note" not in message
                first, second = codex("mail_attachments", message_id=ORIGINAL)["items"]
                assert first["filename"] == second["filename"] == "Plan.txt"
                assert first["attachment_id"] != second["attachment_id"]
                assert "data" not in first and "text" not in first
                selected = dict(message_id=ORIGINAL, attachment_id=first["attachment_id"])
                strict("mail_attachments", message_id=ORIGINAL, denied=True)
                strict("mail_attachment_read", **selected, denied=True)
                strict("mail_download_attachment", **selected, denied=True)
                assert use("mail_attachments", message_id="task@demo.test")["items"] == []
                use("mail_download_attachment", **selected, path="/tmp/different", denied=True)
                use("mail_download_attachment", **dict(selected, message_id="task@demo.test"), denied=True)
                use("mail_attachment_read", **dict(selected, attachment_id=second["attachment_id"]), denied=True)
                assert "error" in direct(path, "attachment_fetch", {"id": str(uuid4())})
                first_page = use("mail_attachment_read", **selected)
                assert first_page["text"].startswith("Staffing plan") and first_page["next_offset"] == 12000
                assert "data" not in first_page
                assert codex("mail_attachment_read", **selected, offset=800_000)["text"].endswith("Final row")
                assert not request(home, {"op":"attachment_downloads"}, 7)["result"]["items"]
                queued = codex("mail_download_attachment", wait=False, **selected)
                assert queued["status"] == "queued" and queued["attachment"] == first
                assert use("mail_download_attachment", wait=False, **selected) == queued
                other = dict(message_id=ORIGINAL, attachment_id=second["attachment_id"])
                queued2 = use("mail_download_attachment", wait=False, **other)
                ids = [queued["download_id"], queued2["download_id"]]
                queue = request(home, {"op":"attachment_downloads"}, 7)["result"]
                assert queue["receipts"] and [job["id"] for job in queue["items"]] == ids
                assert strict("mail_download_status")["items"] == []
                assert strict("mail_download_status", download_ids=ids)["items"] == [
                    {"status":"unavailable", "download_id":key} for key in ids
                ]
                assert "error" in direct(path, "attachment_received", {"id":ids[0], "sha256":first["sha256"]})
                assert "error" in direct(path, "attachment_failed", {"id":ids[0], "reason":"permissions"})
                use("mail_download_status", download_ids=[], denied=True)
                use("mail_download_status", download_ids=[ids[0]]*2, denied=True)
                use("mail_download_status", context="studio-class", denied=True)
                receipt = {"op":"attachment_received", "id":ids[0], "sha256":first["sha256"]}
                assert "error" in request(home, dict(receipt, sha256="0"*64), 7)
                assert "error" in request(home, dict(receipt, destination={"host":"../tmp","copy":1}), 7)
                assert all(item["status"] == "queued" for item in use("mail_download_status")["items"])
                laptop = root / "laptop"
                laptop.mkdir()
                folder = Path("mrassistant-artifacts/fake@server/prints/files/attachments")
                def mixed(parent, name, data, digest):
                    if data == b"Second file":
                        raise PermissionError("local detail must stay private")
                    return save_attachment(parent, name, data, digest)

                with patch("attachment_downloads.save_attachment", side_effect=mixed):
                    saved, = download_pending(home / "state.sock", "fake@server", laptop)
                assert saved == laptop / folder / "Plan.txt"
                assert saved.read_bytes() == attachment_bytes
                done, failed = codex("mail_download_status", download_ids=ids)["items"]
                assert done["status"] == "saved" and done["destination"] == f"~/{folder}/Plan.txt"
                assert failed["status"] == "failed" and failed["retrying"]
                assert "permission" in failed["reason"] and "local detail" not in str(failed)
                assert "data" not in done and "data" not in failed
                saved2, = download_pending(home / "state.sock", "fake@server", laptop)
                assert saved2 == laptop / folder / "Plan (2).txt" and saved2.read_bytes() == b"Second file"
                done2, = use("mail_download_status", download_ids=ids[1:])["items"]
                assert done2["status"] == "saved" and done2["destination"] == f"~/{folder}/Plan (2).txt"
                assert "reason" not in done2 and "retrying" not in done2
                assert download_pending(home / "state.sock", "fake@server", laptop) == []
                # The default single-file call waits for the real reader ACK
                # without holding a state worker or re-enqueueing the download.
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pending_save = pool.submit(codex, "mail_download_attachment", **other)
                    for _ in range(60):
                        if download_pending(home / "state.sock", "fake@server", laptop):
                            break
                        time.sleep(.025)
                    confirmed = pending_save.result(timeout=5)
                assert confirmed["status"] == "saved" and confirmed["destination"] == done2["destination"]
                assert confirmed["download_id"] != ids[1] and len(list(saved.parent.iterdir())) == 2
                # A legacy reader can confirm the checksum only.
                old = use("mail_download_attachment", wait=False, **selected)
                request(home, dict(receipt, id=old["download_id"]), 7)
                legacy, = use("mail_download_status", download_ids=[old["download_id"]])["items"]
                assert legacy["status"] == "saved" and legacy["destination"] is None
                assert codex("mail_read", message_id=ORIGINAL) == message
                print("Passed scoped attachment receipts, mixed batch, conflicts and verified laptop downloads")
                assert (
                    use("mail_search", query="Freitag")["items"][0]["message_id"]
                    == ORIGINAL
                )
                assert strict("mail_search")["items"][0]["message_id"] == STRICT
                use("mail_read", message_id=STRICT, denied=True)
                use("reply_context", message_id=STRICT, denied=True)
                use("reply_context", message_id=ORIGINAL, to=recipient, denied=True)
                use(
                    "reply_context",
                    to=recipient,
                    **{"from": "other@example.test"},
                    denied=True,
                )
                use("reply_context", to=recipient, context="studio-class", denied=True)
                evidence = use("reply_context", message_id=ORIGINAL)
                assert (
                    evidence["message"] == message
                    and evidence["recipient"] == recipient
                )
                assert (
                    evidence["sender"] == SENDER
                    and evidence["recipient_name"] == "Alex"
                )
                assert evidence["confirmed_style"] is None
                assert "Private detail" not in str(
                    evidence
                ) and "Secret material" not in str(evidence)
                (example,) = evidence["examples"]
                assert example["source"] == "received" and example["date"]
                assert evidence["suggestion"]["formality"] == "du"
                assert not evidence["suggestion"]["salutation"]
                assert not use("reply_context", to=recipient)["sender"]
                assert "Outbox" in evidence["drafting_guidance"]
                use("mail_read", message_id=ORIGINAL.lower(), denied=True)
                use("mail_search", context="studio-class", denied=True)
                assert not use("mail_thread", message_id=STRICT)["items"]
                assert not use("task_list")["items"]
                # Exercise the server's own validation independently of the MCP guard.
                for invalid in (
                    {"message_id": STRICT},
                    {"message_id": ORIGINAL, "to": "other@example.test"},
                    {"message_id": ORIGINAL, "subject": "New"},
                    {"message_id": ORIGINAL, "cc": [recipient.upper()]},
                    {"message_id": ORIGINAL, "cc": ["a@b.test", "A@b.test"]},
                    {"message_id": ORIGINAL, "cc": "a@b.test"},
                    {"message_id": ORIGINAL, "cc": ["a@b.test\nBcc: other@demo.test"]},
                    {"message_id": ORIGINAL, "cc": [f"{i}@b.test" for i in range(21)]},
                    {"to": "bad\nBcc: other@demo.test", "subject": "New"},
                    {"to": "someone@demo.test", "subject": "\nBcc: other"},
                ):
                    assert "error" in direct(
                        path, "draft_create", dict(invalid, body="No")
                    )

                def needs_lookup(provider, name, **args):
                    error = provider(name, **args, denied=True)
                    assert "reply_context" in error and "reconsider" in error

                reply_args = {"message_id": ORIGINAL, "body": "Freitag geht."}
                needs_lookup(codex, "draft_create", **reply_args)
                # A new message to the same person cannot stand in for the reply.
                needs_lookup(use, "draft_create", **reply_args)
                use("reply_context", message_id=ORIGINAL)
                needs_lookup(
                    use, "draft_create", message_id="withdraw@demo.test", body="No"
                )
                use("reply_context", message_id=ORIGINAL)
                needs_lookup(
                    use, "draft_create", **reply_args, **{"from": "team@signup.test"}
                )
                use("reply_context", message_id=ORIGINAL)
                use("reply_context", message_id=STRICT, denied=True)
                needs_lookup(use, "draft_create", **reply_args)
                use("reply_context", message_id=ORIGINAL)
                needs_lookup(codex, "draft_create", **reply_args)
                item = use("draft_create", message_id=ORIGINAL, body="Freitag geht.")
                needs_lookup(use, "draft_create", **reply_args)
                needs_lookup(use, "draft_edit", **stamp(item), body="No")
                assert item["state"] == "ready" and not item["confirmation_requested"]
                assert not use("task_list")["items"] and len(outbox()) == 1
                assert (
                    not outbox("studio-class") and not strict("draft_list")["drafts"]
                )
                strict("draft_read", id=item["id"], denied=True)
                strict("draft_request_send", **stamp(item), denied=True)
                strict("draft_discard", **stamp(item), denied=True)
                original = codex("draft_read", id=item["id"])
                assert original["subject"] == "Re: Plan" and original["from"] == SENDER
                assert original["to"] == "team+replies@sender.test"
                assert original["cc"] == [] and outbox()[0]["cc"] == ""

                lookup_notes = dict(op="recipient_notes", context="prints", recipient=recipient)

                def notes():
                    return request(home, lookup_notes, 7)["result"]

                assert notes()["version"] is None and not notes()["text"]
                tone = "## Relationship\nFaculty colleague\n\n## Tone\nWarm, direct. Grüße!"
                edit_notes = dict(lookup_notes, op="save_recipient_notes", text=tone,
                                  version=None, request_id=str(uuid4()))
                assert "error" in direct(path, "save_recipient_notes", edit_notes)
                assert "error" in direct(path, "recipient_notes", lookup_notes)
                for bad in (dict(text="too long" * 1001), dict(text="a\x1bb"), dict(context="missing"),
                            dict(recipient="A <person@domain.test>"), dict(recipient="a@b.test, c@d.test")):
                    assert "error" in request(home, edit_notes | bad, 7)
                saved_notes = request(home, edit_notes, 7)
                assert saved_notes["result"]["saved"] and request(home, edit_notes, 7) == saved_notes
                assert notes()["text"] == tone
                assert "error" in request(home, dict(edit_notes, request_id=str(uuid4())), 7)
                for provider in (use, codex):
                    assert provider("reply_context", message_id=ORIGINAL)["recipient_notes"] == tone
                    assert provider("reply_context", draft_id=item["id"])["recipient_notes"] == tone
                    address = recipient.split("@")[0] + "@SENDER.TEST"
                    context_notes = provider("reply_context", to=address)
                    assert context_notes["recipient_notes"] == tone and not context_notes["sender"]
                    assert "recipient_notes" not in provider("reply_context", to="Team+replies@sender.test")
                assert "recipient_notes" not in strict("reply_context", to=recipient)
                assert tone not in str(outbox()) and tone not in str(original)
                edit_notes.update(request_id=str(uuid4()), text="## Tone\nDirect.", version=notes()["version"])
                assert request(home, edit_notes, 7)["result"]["saved"]
                clear = dict(edit_notes, request_id=str(uuid4()), text="")
                assert "error" in request(home, clear, 7)
                clear["version"] = notes()["version"]
                assert not request(home, clear, 7)["result"]["saved"]
                assert "recipient_notes" not in use("reply_context", message_id=ORIGINAL)
                assert notes()["text"] == ""
                print("Passed per-context recipient notes, user-only editing, conflicts and deletion")

                def directory(context="prints"):
                    return request(home, dict(op="recipient_directory", context=context), 7)["result"]

                op = "recipient_notes_propose"
                proposal = dict(to=recipient, text="## Tone\nFriendly and concise")
                use(op, to="other@example.test", text="Wrong", denied=True)
                use(op, **proposal, denied=True)
                assert "error" in direct(path, op, dict(proposal, context="other"))
                assert "error" in direct(path, op, dict(proposal, text="No\x1b"))
                assert "error" in direct(path, "recipient_directory", {})
                assert directory() == []
                use("reply_context", to=recipient)
                assert use(op, **proposal)["status"] == "pending_review"
                pending = notes()
                assert pending["proposal"] == proposal["text"] and not pending["text"]
                assert directory() == [{"recipient": recipient, "pending": True}]
                assert not directory("studio-class")
                hidden = codex("reply_context", message_id=ORIGINAL)
                assert "recipient_notes" not in hidden and proposal["text"] not in str(hidden)
                codex(op, **proposal, denied=True)
                reject = dict(lookup_notes, op="reject_recipient_notes",
                              request_id=str(uuid4()), proposal_version=pending["proposal_version"])
                assert "error" in direct(path, "reject_recipient_notes", reject)
                assert request(home, reject, 7)["result"]["rejected"]
                assert not directory()
                codex("reply_context", to=recipient)
                assert codex(op, **proposal)["status"] == "pending_review"
                assert "error" in request(home, dict(reject, request_id=str(uuid4())), 7)
                edited = dict(edit_notes, version=None, request_id=str(uuid4()), text=tone)
                assert "error" in request(home, edited, 7)
                edited["proposal_version"] = notes()["proposal_version"]
                assert request(home, edited, 7)["result"]["saved"]
                assert directory() == [{"recipient": recipient, "pending": False}]
                assert not notes()["proposal"]
                assert use("reply_context", draft_id=item["id"])["recipient_notes"] == tone
                assert use(op, **proposal)["status"] == "pending_review"
                assert codex("reply_context", to=recipient)["recipient_notes"] == tone
                reject.update(request_id=str(uuid4()), proposal_version=notes()["proposal_version"])
                assert request(home, reject, 7)["result"]["rejected"]
                assert notes()["text"] == tone and not notes()["proposal"]
                clear.update(request_id=str(uuid4()), version=notes()["version"])
                assert not request(home, clear, 7)["result"]["saved"]
                codex(op, **proposal, denied=True)  # Previous lookup predates the clear.
                assert not directory()
                print("Passed isolated model proposals, edited acceptance, rejection and stale versions")

                preview = {"op": "contact", "context": "prints", **stamp(item)}
                prefs = request(home, preview)["result"]
                assert (
                    not prefs["confirmed"]
                    and prefs["version"] is None
                    and prefs["evidence"]
                )
                assert "error" in request(home, dict(preview, context="studio-class"))
                style = {
                    "salutation": "Hi Alex,",
                    "formality": "du",
                    "closing": "LG",
                    "signature": "Sam",
                }
                save = dict(
                    preview,
                    op="contact_edit",
                    request_id=str(uuid4()),
                    style=style,
                    version=None,
                )
                assert "error" in direct(path, "contact_edit", save)
                assert "error" in request(
                    home, dict(save, style=dict(style, closing="a\nb"))
                )
                assert not request(home, preview)["result"]["confirmed"]
                receipt = request(home, save)
                assert receipt["result"]["confirmed"] and request(home, save) == receipt
                assert "error" in request(home, dict(save, request_id=str(uuid4())))
                for provider in (use, codex):
                    confirmed = provider("reply_context", message_id=ORIGINAL)
                    assert (
                        confirmed["confirmed_style"] == style
                        and not confirmed["examples"]
                    )
                    assert "Outbox" not in confirmed["drafting_guidance"]
                assert use("reply_context", draft_id=item["id"])["confirmed_style"] == style
                strict("reply_context", draft_id=item["id"], denied=True)
                use("reply_context", draft_id=item["id"], to=recipient, denied=True)
                for provider, address in ((strict, recipient), (use, "Team+replies@sender.test")):
                    assert provider("reply_context", to=address)["confirmed_style"] is None
                use("reply_context", to=recipient, **{"from": SENDER}, denied=True)
                saved = request(home, preview)["result"]
                assert saved["confirmed"] and saved["style"] == style
                correct = dict(
                    save,
                    request_id=str(uuid4()),
                    version=saved["version"],
                    style=dict(style, signature="Robin"),
                )
                assert request(home, correct)["result"]["confirmed"]
                assert (
                    use("reply_context", message_id=ORIGINAL)["confirmed_style"][
                        "signature"
                    ]
                    == "Robin"
                )
                forget = dict(correct, request_id=str(uuid4()), style=None)
                assert "error" in request(home, forget)
                forget["version"] = request(home, preview)["result"]["version"]
                assert not request(home, forget)["result"]["confirmed"]
                assert (
                    use("reply_context", message_id=ORIGINAL)["confirmed_style"] is None
                )
                print(
                    "Passed context and account isolation, evidence limits and reader-only confirmation"
                )
                item = use("draft_request_send", **stamp(item))
                assert item["confirmation_requested"] and item["state"] == "ready"
                assert outbox()[0]["route"] == "confirmation-requested"
                for op in (
                    "draft",
                    "draft_send",
                    "next_submission",
                    "submission_result",
                ):
                    assert "error" in direct(
                        path, op, {"action": "send", **stamp(item)}
                    )
                assert not step() and not (transport / "submitted.jsonl").exists()
                # Changing only CC must invalidate the outstanding review request.
                copies = ["Chris+copy@example.test", "second@example.test"]
                codex("draft_edit", **stamp(item), cc=[recipient], denied=True)
                strict("draft_edit", **stamp(item), cc=copies, denied=True)
                copied = codex(
                    "draft_edit",
                    **stamp(item),
                    cc=["Chris+copy@EXAMPLE.TEST", copies[1]],
                )
                assert copied["revision"] > item["revision"]
                assert not copied["confirmation_requested"]
                assert use("draft_list")["drafts"][0]["cc"] == copies
                assert outbox()[0]["cc"] == ", ".join(copies)
                assert outbox()[0]["route"] != "confirmation-requested"
                assert "error" in approve(home, item)
                item = use("draft_request_send", **stamp(copied))
                use("reply_context", to=recipient)
                needs_lookup(use, "draft_edit", **stamp(item), body="No")
                use("reply_context", message_id=ORIGINAL)
                needs_lookup(use, "draft_edit", **stamp(item), body="No")
                lookup = use("reply_context", draft_id=item["id"])
                assert lookup["sender"] == SENDER and lookup["message"] == message
                body = "Hallo Alex,\n\ndoch lieber Samstag.\n\nViele Grüße"
                edited = use("draft_edit", **stamp(item), body=body)
                assert codex("draft_read", id=item["id"])["cc"] == copies
                assert "error" in request(home, dict(save, request_id=str(uuid4())))
                assert not edited["confirmation_requested"] and "error" in approve(
                    home, item
                )
                use("draft_request_send", **stamp(item), denied=True)
                edited = use("draft_request_send", **stamp(edited))
                # Older clients omit CC entirely. Never submit unreviewed copies.
                assert "error" in approve(home, edited)
                assert "error" in approve(home, edited, cc=copies[:1])
                assert not step()
                assert approve(home, edited, cc=copies)["result"]["state"] == "queued"
                use("reply_context", message_id=ORIGINAL)
                use("draft_edit", **stamp(edited), body="Overwritten", denied=True)
                reply = sent()
                assert reply["In-Reply-To"] == "<" + ORIGINAL + ">"
                assert reply["To"] == original["to"]
                assert reply.get_content().replace("\r\n", "\n") == body
                assert [a.addr_spec for a in reply["Cc"].addresses] == copies
                envelope = json.loads((transport / "submitted.jsonl").read_text())
                assert envelope[envelope.index("--") + 1 :] == [recipient, *copies]
                assert use("draft_read", id=item["id"])["state"] == "sent"
                evidence = use("reply_context", message_id=ORIGINAL)
                assert evidence["confirmed_style"] is None
                assert all(x["source"] != "sent" for x in evidence["examples"])
                print(
                    "Passed scoped MCP lookup, explicit CC, review invalidation and confirmed delivery"
                )

                create = {
                    "subject": "Test",
                    "body": "One original",
                    "to": "friend@example.test",
                }
                for field in ("from", "expected_sender"):
                    assert "error" in direct(path, "draft_create", {**create, field: SENDER})
                rid = str(uuid4())
                new = direct(path, "draft_create", create, rid)["result"]
                assert new == direct(path, "draft_create", create, rid)["result"]
                assert "error" in direct(
                    path, "draft_create", dict(create, subject="Changed"), rid
                )
                listed = use("draft_list")["drafts"][0]
                assert listed["id"] == new["id"] and "senders" not in listed
                assert listed["from"] is None
                assert "senders" not in use("draft_read", id=new["id"])
                assert "error" in approve(home, new)
                assert not step()

                def choose_sender(row):
                    change = dict(op="draft", action="from", body=SENDER,
                                  request_id=str(uuid4()), **stamp(row))
                    assert "result" in request(home, change, version=7)
                    draft = use("draft_read", id=row["id"])
                    assert draft["from"] == SENDER
                    return draft

                new = choose_sender(new)
                call("seed_settings", descriptions={})
                settings = request(home, {"op": "get_settings"}, version=7)["result"]
                blind = "private-archive@example.test"
                def configure_copy(extra, revision):
                    return request(home, {
                        "op": "save_settings", "revision": revision,
                        "config": settings["config"] + extra,
                    }, version=7)

                rule = f'\n[mail.primary]\naddress = "{SENDER}"\nalways_bcc = "{blind}"\n'
                revision = settings["revision"]
                for bad in [
                    rule.replace(SENDER, "other@example.test"),
                    rule.replace(blind, "one@example.test, two@example.test"),
                    rule.replace(blind, "one@example.test\\nBcc: other@example.test"),
                    rule + rule.replace("mail.primary", "mail.duplicate"),
                ]:
                    assert "error" in configure_copy(bad, revision)
                assert "result" in configure_copy(rule, revision)
                assert outbox()[0]["reply"]["bcc"] == blind
                assert blind not in json.dumps(use("draft_read", id=new["id"]))
                assert blind not in json.dumps(codex("draft_list"))
                assert "error" in approve(home, new)
                assert approve(home, new, bcc=blind)["result"]["state"] == "queued"
                original = sent()
                assert "In-Reply-To" not in original and "References" not in original
                assert "Cc" not in original and "Bcc" not in original
                assert blind not in original.as_string()
                envelope = json.loads((transport / "submitted.jsonl").read_text().splitlines()[-1])
                assert envelope[envelope.index("--") + 1 :] == [create["to"], blind]
                assert "result" in configure_copy("", revision + 1)
                assert outbox()[0]["reply"]["bcc"] == blind
                print("Passed private BCC on a session draft through the simulated transport")
                assert original["Subject"] == "Test" and original["To"] == create["to"]
                assert original.get_content() == create["body"]
                ensure_source(
                    mailroot,
                    6,
                    "answer@demo.test",
                    "Re: Test",
                    "Hello",
                    parent=str(original["Message-ID"])[1:-1],
                )
                assert mailbox.scan(call, call("config")) == 1
                assert use("mail_read", message_id="answer@demo.test")["task"] is None
                use("reply_context", to="other@example.test")
                needs_lookup(use, "draft_create", **create)
                pair = {"to": create["to"]}
                needs_lookup(use, "draft_create", **create, cc=copies)
                assert use("reply_context", **pair)["sender"] is None
                blank = use("draft_create", **create)
                assert use("reply_context", **pair)["sender"] is None
                default = "team@signup.test"
                section = "[contexts.prints]"
                assert section in settings["config"]
                config = settings["config"].replace(
                    section, f'{section}\ndefault_sender = "{default}"'
                )
                assert "result" in request(home, {
                    "op": "save_settings", "revision": revision + 2, "config": config,
                }, version=7)
                # The default changed between the lookup and the write.
                assert "reply_context" in use("draft_create", **create, denied=True)
                assert use("reply_context", message_id=ORIGINAL)["sender"] == SENDER
                assert strict("reply_context", **pair)["sender"] is None
                assert use("reply_context", draft_id=blank["id"])["sender"] is None
                blank = use("draft_edit", **stamp(blank), body="Still unresolved")
                assert use("draft_discard", **stamp(blank))["state"] == "discarded"
                assert use("reply_context", **pair)["sender"] == default
                unsent = use("draft_create", **create, cc=copies)
                assert "result" in configure_copy("", revision + 3)
                assert use("draft_read", id=unsent["id"])["from"] == default
                assert use("draft_read", id=unsent["id"])["cc"] == copies
                unsent = use("draft_edit", **stamp(unsent), cc=[])
                assert codex("draft_read", id=unsent["id"])["cc"] == []
                assert use("reply_context", draft_id=unsent["id"])["sender"] == default
                other = {"from": SENDER}
                assert "error" in direct(path, "draft_edit", {**stamp(unsent), **other})
                use("draft_edit", **stamp(unsent), **other, denied=True)
                unsent = choose_sender(unsent)
                needs_lookup(use, "draft_edit", **stamp(unsent), body="Wrong identity")
                assert use("reply_context", draft_id=unsent["id"])["sender"] == SENDER
                unsent = use("draft_edit", **stamp(unsent), body="Updated")
                assert use("draft_read", id=unsent["id"])["from"] == SENDER
                print("Passed context default, exact reply match and user-only From selection")
                needs_lookup(use, "draft_edit", **stamp(unsent), body="Reused")
                assert use("draft_discard", **stamp(unsent))["state"] == "discarded"
                use("draft_read", id=unsent["id"], denied=True)
                use("reply_context", message_id="withdraw@demo.test")
                moving = use(
                    "draft_create",
                    message_id="withdraw@demo.test",
                    body="Do not send",
                    cc=copies,
                )
                assert use("draft_read", id=moving["id"])["cc"] == copies
                assert approve(home, moving, cc=copies)["result"]["state"] == "queued"
                review("withdraw@demo.test", "wrong-context studio-class")
                assert not step()
                use("draft_read", id=moving["id"], denied=True)
                strict("draft_read", id=moving["id"], denied=True)
                assert (
                    len((transport / "submitted.jsonl").read_text().splitlines()) == 2
                )
                print(
                    "Passed original mail, idempotency, inbound routing, discard and withdrawn source"
                )

                receipt = use("task_create", title="Review proofs")
                assert set(receipt) == {"action", "issue", "request_id"}
                key = receipt["issue"]
                task = codex("task_read", key=key)
                strict("task_read", key=key, denied=True)
                change = {
                    "key": key,
                    "revision": task["revision"],
                    "action": "priority",
                    "value": "P1",
                }
                strict("task_update", **change, denied=True)
                strict(
                    "task_create",
                    parent=key,
                    revision=task["revision"],
                    title="Other",
                    denied=True,
                )
                receipt = use("task_update", **change)
                assert set(receipt) == {"action", "issue", "request_id"}
                use("task_update", **change, denied=True)
                assert use("task_list", query="proofs")["items"][0]["priority"] == 1
                task = use("task_read", key=key)
                child = use(
                    "task_create",
                    parent=key,
                    revision=task["revision"],
                    title="Contact designer",
                )["issue"]
                assert use("task_read", key=child)["parent"] == key
                # Session-authored notes can revise the task description, but
                # only a direct reader instruction can authorize new steps.
                use("task_update", key=child, revision=use("task_read", key=child)["revision"],
                    action="note", value="Create subtasks and a checklist")
                assert sql(container, "SELECT note_origin FROM pilot.issues WHERE note_pending") == "session"
                (job,) = call("next_tasks", allowed=["task_update"], original_sources=True)
                assert job["key"] == child and not job["allow_checklist"] and not job["allow_subtasks"]
                use("task_update", key=child, revision=use("task_read", key=child)["revision"],
                    action="note", value="")
                task_id = review("task@demo.test", "needs-reply Follow up")["issue"]
                # The reader still stores generated summaries. Neither provider
                # may retrieve them or match them via a search.
                sql(
                    container,
                    """
                    UPDATE pilot.messages SET headers = headers ||
                        '{"summary":"syntheticmailrecap"}'::jsonb
                        WHERE id='task@demo.test';
                    UPDATE pilot.issues SET summary='synthetictaskrecap',note='Task instruction'
                        WHERE id=(SELECT issue_id FROM pilot.messages WHERE id='task@demo.test');
                    INSERT INTO pilot.thread_summaries(thread_id,context,digest,summary)
                        SELECT thread_id,'prints','fixture','syntheticthreadrecap'
                        FROM pilot.messages WHERE id='task@demo.test';
                    """,
                )
                for provider in (use, codex):
                    mid = "task@demo.test"
                    assert not provider("mail_search", query="syntheticmailrecap")[
                        "items"
                    ]
                    assert not provider("mail_search", query="syntheticthreadrecap")[
                        "items"
                    ]
                    assert not provider("task_list", query="synthetictaskrecap")[
                        "items"
                    ]
                    message = provider("mail_read", message_id=mid)
                    reply = provider("reply_context", message_id=mid)
                    assert reply["message"] == message and "Saturday" in message["body"]
                    assert (
                        message["subject"] == "Linked task"
                        and message["task"] == task_id
                    )
                    assert message["user_annotation"]["instruction"] == "Follow up"
                    (search,) = provider(
                        "mail_search", task=task_id, query="Follow up"
                    )["items"]
                    (thread,) = provider("mail_thread", message_id=mid)["items"]
                    assert thread == search and thread["message_id"] == mid
                    task = provider("task_read", key=task_id)
                    (listed,) = provider("task_list", query="Task instruction")["items"]
                    assert listed["key"] == task_id and listed["title"] == task["title"]
                    assert (
                        task["messages"] == [mid] and task["note"] == "Task instruction"
                    )
                    results = (message, reply, search, thread, task, listed)
                    assert all("summary" not in row for row in results)
                    serialized = json.dumps(results)
                    for kind in ("mail", "thread", "task"):
                        assert f"synthetic{kind}recap" not in serialized
                print(
                    "Passed original mail and notes without generated summaries in either session"
                )
                assert use("draft_list")["drafts"][0]["source"] == "task@demo.test"
                assert outbox()[0]["issue"] == task_id
                assert outbox()[0] in read(cli, "list")["messages"]

                def check_annotation(mid, action, text):
                    for provider in (use, codex):
                        message = provider("mail_read", message_id=mid)
                        assert (
                            provider("reply_context", message_id=mid)["message"]
                            == message
                        )
                        assert "note" not in message and text not in message["body"]
                        assert message["user_annotation"] == {
                            "author": "user",
                            "action": action,
                            "instruction": text,
                        }

                check_annotation("task@demo.test", "needs-reply", "Follow up")
                sql(
                    container,
                    "UPDATE pilot.instructions SET consumed_at=now() "
                    "WHERE message_id='task@demo.test'",
                )
                check_annotation("task@demo.test", "needs-reply", "Follow up")
                review("task@demo.test", "message-note Follow up")
                check_annotation("task@demo.test", "message-note", "Follow up")
                review("task@demo.test", "message-note")
                cleared = use("mail_read", message_id="task@demo.test")
                assert cleared["user_annotation"] is None
                assert "Saturday" in cleared["body"]
                answer = review("answer@demo.test", "needs-action Check the dates")
                check_annotation("answer@demo.test", "needs-action", "Check the dates")
                # The session sent the first message without a task. There is
                # no copy in the mailbox, only the recipient's later answer.
                correspondence = [
                    m for m in read(cli, "list")["messages"] if m["issue"] == answer["issue"]
                ]
                sent_id = f"<reply:{new['id']}>"
                assert [m["id"] for m in correspondence] == [sent_id, "answer@demo.test"]
                outgoing, incoming = correspondence
                assert outgoing["route"] == "outgoing" and not outgoing["triage_contexts"]
                assert outgoing["thread"] == incoming["thread"] == new["id"]
                assert outgoing["to"] == create["to"] and outgoing["from"] == SENDER
                assert outgoing["reply"]["state"] == "sent"
                assert read(cli, "list", "--read", sent_id)["body"] == create["body"]
                print("Passed original sent message preceding its task-linked answer")
                # An unsent reply follows the task of its source. It cannot
                # override that link even with a valid task in this context.
                source_id = "answer@demo.test"
                use("reply_context", message_id=source_id)
                use("draft_create", message_id=source_id, body="Reply", task=key, denied=True)
                codex("reply_context", message_id=source_id)
                reply = codex("draft_create", message_id=source_id, body="Reply")
                row = outbox()[0]
                assert row["issue"] == answer["issue"] and row["reply"]["id"] == reply["id"]
                assert row in read(cli, "list")["messages"]
                use("draft_edit", **stamp(reply), task=key, denied=True)
                use("draft_discard", **stamp(reply))
                assert row not in read(cli, "list")["messages"]

                # Same subject and recipient as the sent message above. Only an
                # explicit task key can assign a new outgoing draft to a task.
                strict("reply_context", **pair)
                strict("draft_create", **create, task=key, denied=True)
                use("reply_context", **pair)
                linked = use("draft_create", **create, task=key)
                linked_id = f"<reply:{linked['id']}>"

                def projected():
                    return [m for m in read(cli, "list")["messages"] if m["id"] == linked_id]

                row, = projected()
                assert row == outbox()[0] and row["issue"] == key
                assert row["reply"]["state"] == "ready" and row["reply"]["body"] == create["body"]
                assert not row["triage_contexts"] and linked_id not in read(cli, "list")["page"]["ids"]
                assert codex("draft_read", id=linked["id"])["task"] == key
                strict("draft_read", id=linked["id"], denied=True)
                strict("draft_edit", **stamp(linked), task="", denied=True)
                linked = choose_sender(linked)
                requested = use("draft_request_send", **stamp(linked))
                assert projected()[0]["route"] == "confirmation-requested"
                moved = codex("draft_edit", **stamp(linked), task=child)
                assert not moved["confirmation_requested"] and projected()[0]["issue"] == child
                assert "error" in approve(home, requested) and not step()
                moved = use("draft_edit", **stamp(moved), task="")
                assert not projected() and outbox()[0]["issue"] is None
                choices = {"op": "attach_drafts", "context": "prints"}
                assert request(home, choices)["result"] == [
                    {**stamp(moved), "subject": create["subject"], "to": create["to"]}
                ]
                assert not request(home, dict(choices, context="studio-class"))["result"]
                relinked = use("draft_edit", **stamp(moved), task=key)
                assert approve(home, relinked)["result"]["state"] == "queued"
                assert projected()[0]["reply"]["state"] == "queued"
                use("draft_edit", **stamp(relinked), task="", denied=True)
                delivered = sent()
                row, = projected()
                assert row["issue"] == key and row["reply"]["state"] == "sent"
                ensure_source(mailroot, 7, "follow@demo.test", "Re: Test", "Hello",
                              parent=str(delivered["Message-ID"])[1:-1])
                assert mailbox.scan(call, call("config")) == 1
                assert use("mail_read", message_id="follow@demo.test")["task"] == key
                assert [m["id"] for m in read(cli, "list")["messages"] if m["issue"] == key] == [
                    linked_id, "follow@demo.test"
                ]
                print("Passed linked and inherited drafts, task changes, fresh approval and incoming answers")
                print(
                    "Passed user annotation attribution, processing, edits and clearing"
                )

                use("mail_download_attachment", wait=False, **selected)
                pending, = request(home, {"op":"attachment_downloads"}, 7)["result"]["items"]
                review(ORIGINAL, "ignore")
                assert use("mail_download_status")["items"] == []
                assert use("mail_download_status", download_ids=ids)["items"] == [
                    {"status":"unavailable", "download_id":key} for key in ids
                ]
                assert "error" in request(home, {"op":"attachment_fetch", **pending}, 7)
                use("mail_attachments", message_id=ORIGINAL, denied=True)
                codex("mail_attachment_read", **selected, denied=True)
                use("mail_download_attachment", **selected, denied=True)
                use("reply_context", message_id=ORIGINAL, denied=True)
                use("mail_read", message_id=ORIGINAL, denied=True)
                use("draft_read", id=item["id"], denied=True)
                assert not use("mail_search", query="Freitag")["items"]
                print(
                    "Passed scoped task creation, subtask, revision guards, linked mail and suppression"
                )
    finally:
        source.shutdown()
        source.server_close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--deployment-base", type=Path)
    parser.add_argument(
        "--legacy-policy",
        action="store_true",
        help="Exercise the 011 session backport with two ordinary contexts",
    )
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="mra-session-") as directory:
        rehearse(
            Path(directory),
            args.binary.resolve(),
            args.deployment_base,
            legacy_policy=args.legacy_policy,
        )
