#!/usr/bin/env python3
"""Real pilot and PostgreSQL. Fake mail, separate mTLS control socket, no real provider."""

import argparse
import base64
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from email.parser import BytesParser
from email.policy import SMTP
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / p)
    for p in ("tests", "context-services", "examples/context-runtime", "examples/pilot")
]
from prototype_sessions import (
    Mailbox,
    Adapter,
    Server,
    POLICIES,
    ensure_source,
    run,
    serve,
    database,
    deploy,
    sql,
    request,
    ORIGINAL,
    STRICT,
)
from mra_sessions import coordinator, identity
from mra_sessions.common import API, Fault, Remote, atomic, digest, local_rpc, new_id


def denied(fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except Fault:
        return
    raise AssertionError("grant not denied")


@contextmanager
def installation(root, binary, base):
    home, adapter, transport, tools, control, mailroot = (
        root / p for p in ("home", "adapter", "sender", "tools", "control", "source")
    )
    cli = [binary, "prototype", "--dir", home]
    policy, pod = root / "policy.toml", root / "pods.json"
    policy.write_text(
        POLICIES.read_text().replace("[studio-class]", "[studio-class]\ngdpr-strict=true")
    )
    mapping = dict(
        workspace=new_id(),
        generation=new_id(),
        route="pod",
        providers=["codex", "vibe"],
        repository="trial/private",
    )
    strict = dict(
        workspace=new_id(), generation=new_id(), route="pod", providers=["vibe"], read_only=True
    )
    pod.write_text(
        json.dumps(
            dict(version=1, capacity=2, contexts={"prints": mapping, "studio-class": strict})
        )
    )
    options = [
        "--live-policy",
        policy,
        "--adapter-dir",
        adapter,
        "--sender-dir",
        transport,
        "--session-tools-dir",
        tools,
        "--session-policy",
        pod,
        "--session-control-dir",
        control,
    ]
    for folder in ("cur", "new", "tmp"):
        (mailroot / "maildir/INBOX" / folder).mkdir(parents=True)
    (mailroot / "maildir/INBOX/.uidvalidity").write_text("91\n1000\n")
    (mailroot / "mail-sync.lock").touch()
    (mailroot / "classify-from").write_text("2000-01-01")
    for path in (
        adapter,
        transport,
        tools,
        control,
        mailroot / "index",
        tools / "codex",
        tools / "vibe",
    ):
        path.mkdir(mode=0o700)
    for provider in ("codex", "vibe"):
        with socket.socket(socket.AF_UNIX) as old:
            old.bind(str(tools / provider / "prints.sock"))
    mailbox, call = Mailbox(mailroot, adapter), Adapter(adapter)
    ensure_source(mailroot, 1, ORIGINAL, "Plan", "Freitag?")
    file = next((mailroot / "maildir/INBOX/cur").iterdir())
    msg = BytesParser(policy=SMTP).parsebytes(file.read_bytes())
    msg.add_attachment(
        b"Gr\xfc\xdfe", maintype="application", subtype="octet-stream", filename="../Plan.txt"
    )
    file.write_bytes(msg.as_bytes())
    ensure_source(mailroot, 2, STRICT, "Exam", "Unrelated secret")
    env = dict(os.environ, NOTMUCH_CONFIG=str(mailbox.config))
    run(["notmuch"], "new", "--no-hooks", env=env)
    for mid, context in [(ORIGINAL, "prints"), (STRICT, "studio-class")]:
        run(["notmuch"], "tag", "+ctx-" + context, "--", "id:" + mid, env=env)
    source = Server(adapter, mailbox)
    source.start()
    try:
        with database(root, disposable=True) as (db, container):
            db = deploy(cli, db, container, base)
            with serve(cli, db, *options), patch.object(
                coordinator, "SOCKET", control / "session-control.sock"
            ):
                assert not list(tools.glob("*/prints.sock"))
                assert (tools / "codex/riverside.sock").is_socket()
                call("seed_settings", descriptions={"prints": "Synthetic private context"})
                assert mailbox.scan(call, call("config")) == 2
                yield cli, container, mapping, strict
    finally:
        source.shutdown()
        source.server_close()


@contextmanager
def service(root, claim):
    home = root / "pki"
    home.mkdir()
    for ca in ("services", "workloads"):
        identity.create_root(home / ca, ca)
    for service in identity.SERVICES:
        identity.service_files(home, service, "localhost" if service == "coordinator" else None)
    work = home / "client"
    work.mkdir()
    atomic(
        work / "client.key",
        identity.key_bytes(identity.ec.generate_private_key(identity.ec.SECP256R1())),
    )
    atomic(
        work / "client.pem",
        identity.workload_cert(home / "workloads", identity.request(work / "client.key"), claim),
    )
    atomic(work / "ca.pem", (home / "services/ca.pem").read_bytes())
    api = API(("127.0.0.1", 0), home / "coordinator", coordinator.handle)
    thread = threading.Thread(target=api.serve_forever)
    thread.start()

    def client(name):
        return Remote("localhost", home / name, api.server_port)

    try:
        yield client
    finally:
        api.shutdown()
        api.server_close()
        thread.join()


def exercise(root, binary, base):
    with installation(root, binary, base) as (cli, container, mapping, strict):

        def reader(op, context="prints", fail=False, **args):
            payload = dict(op="session_control", operation=dict(op=op, context=context, **args))
            reply = request(root / "home", payload, version=7)
            assert fail == ("error" in reply), (op, reply)
            return reply.get("result")

        def machine(op, fail=False, **args):
            response = coordinator.state(dict(op=op, **args))
            assert fail == ("error" in response), (op, response)
            return response.get("result")

        def manager(action, fail=False, **args):
            return machine("manager", action=dict(action=action, **args), fail=fail)

        def tool(method, fail=False, proof=None, rid=None, **args):
            return machine(
                "tool",
                fail=fail,
                claim=claim,
                request=rid or new_id(),
                action=method,
                args=args,
                proof=proof,
            )

        def git(action, **args):
            return machine(
                "git", action=dict(action=action, workspace=mapping["workspace"], **args)
            )

        def approve(item, context="prints", fail=False, approve=True):
            return reader(
                "review", context, fail, id=item["id"], sha256=item["sha256"], approve=approve
            )

        def choose(provider="codex"):
            return reader("open", provider=provider)

        assert reader("inspect")["state"] == "idle"
        assert (
            subprocess.run(
                [*cli, "session-control"],
                input=b'{"op":"inspect","context":"prints"}',
                stdout=subprocess.DEVNULL,
            ).returncode
            == 0
        )
        reader("open", "studio-class", provider="codex", fail=True)
        reader("open", "riverside", provider="vibe", fail=True)
        lease = choose()["lease"]
        assert choose()["lease"] == lease == choose("vibe")["lease"]
        assert len(manager("sync")["sessions"]) == 1
        pod, epoch = new_id(), new_id()
        claim = dict(lease=lease, pod=pod, generation=mapping["generation"])
        manager("bind", lease=lease, pod=pod, epoch=epoch)
        manager("bind", lease=lease, pod=new_id(), epoch=epoch, fail=True)
        machine("authorize", claim=claim, provider="vibe", epoch=epoch, fail=True)
        machine("authorize", claim=claim, provider="codex", epoch=new_id(), fail=True)
        machine("authorize", claim=claim, provider="codex", epoch=epoch)
        assert machine("start", claim=claim)["context"] == "prints"
        tool("mail_search", fail=True)
        manager("heartbeat", claim=claim, ready=True)
        first = choose()["ticket"]
        second = choose()["ticket"]
        h1 = manager("ticket", ticket=first)["handle"]
        manager("ticket", ticket=first, fail=True)
        manager("ticket", ticket=second, fail=True)
        assert "ticket" not in choose()
        assert reader("inspect")["connection"] == h1
        reader("open", provider="codex", resume=lease, fail=True)
        reader("open", provider="codex", takeover=h1, resume=lease, fail=True)
        h2 = manager("ticket", ticket=reader("open", provider="codex", takeover=h1)["ticket"])[
            "handle"
        ]
        reader("open", provider="codex", takeover=h1, fail=True)
        manager("verify", claim=claim, handle=h1, fail=True)
        manager("detach", lease=lease, handle=h1)
        manager("verify", claim=claim, handle=h2)
        manager("detach", lease=lease, handle=h2)
        reader("open", provider="codex", resume=new_id(), fail=True)
        reader("open", provider="vibe", resume=lease, fail=True)
        resumed = reader("open", provider="codex", resume=lease)
        assert resumed["lease"] == lease
        h3 = manager("ticket", ticket=resumed["ticket"])["handle"]
        manager("verify", claim=claim, handle=h3)
        manager("detach", lease=lease, handle=h3)
        print("Passed policy, lease, provider, attach races, replay and takeover")
        with service(root, claim) as client:
            work = client("client")
            owner = client("owner-codex")
            assert owner.post("/internal/authorize", dict(claim, epoch=epoch))["ok"]
            denied(client("owner-vibe").post, "/internal/authorize", dict(claim, epoch=epoch))
            denied(work.post, "/internal/manage", {"action": "sync"})
            denied(
                work.post, "/internal/git", {"action": "poll", "workspace": mapping["workspace"]}
            )
            denied(owner.post, "/v1/start", {})
            denied(work.post, "/mcp", {}, headers={"Origin": "http://localhost"})
            assert work.post("/v1/start", {})["context"] == "prints"

            def rpc(method, **params):
                return work.post("/mcp", dict(jsonrpc="2.0", method=method, id=1, params=params))[
                    "result"
                ]

            assert rpc("initialize", protocolVersion="2025-11-25")["capabilities"]["tools"] == {}
            names = {t["name"] for t in rpc("tools/list")["tools"]}
            assert "git_checkpoint" in names and not names.intersection(
                {"upload_python", "upload_bytes", "send", "review"}
            )
            assert rpc("tools/call", name="mail_search", arguments={"context": "studio-class"})[
                "isError"
            ]
            assert not rpc("tools/call", name="mail_read", arguments={"message_id": ORIGINAL})[
                "isError"
            ]
            assert rpc("tools/call", name="mail_read", arguments={"message_id": STRICT})["isError"]
            import workspace

            in_dir = root / "input"
            in_dir.mkdir()
            with patch.object(workspace, "INPUT", in_dir):
                bridge = workspace.Bridge(work)
                (file,) = bridge.invoke("mail_attachments", dict(message_id=ORIGINAL))["items"]
                result = bridge.invoke(
                    "workspace_import",
                    dict(message_id=ORIGINAL, attachment_id=file["attachment_id"]),
                )
                assert (
                    Path(result["path"]).read_bytes() == "Grüße".encode("latin1")
                    and "data" not in result
                )
            print("Passed HTTPS, isolated service roles and scoped MCP")
        assert "Freitag?" in tool("mail_read", message_id=ORIGINAL)["body"]
        tool("mail_read", message_id=STRICT, fail=True)
        tool("send", fail=True)
        tool("workspace_import", message_id=STRICT, attachment_id="0" * 64, fail=True)
        (entry,) = tool("mail_attachments", message_id=ORIGINAL)["items"]
        imported = tool(
            "workspace_import", message_id=ORIGINAL, attachment_id=entry["attachment_id"]
        )
        assert (
            base64.b64decode(imported["data"]) == b"Gr\xfc\xdfe"
            and imported["filename"] == "Plan.txt"
        )
        info = tool("reply_context", message_id=ORIGINAL)
        args = dict(message_id=ORIGINAL, body="Hallo!")
        tool("draft_create", **args, fail=True)
        tool("draft_create", **args, proof=new_id(), fail=True)
        rid = new_id()
        saved = tool("draft_create", **args, proof=info["proof"], rid=rid)
        assert saved == tool("draft_create", **args, rid=rid)
        tool("draft_create", **args, proof=info["proof"], fail=True)
        tool("draft_create", body="different", rid=rid, fail=True)
        assert len(tool("draft_list")["drafts"]) == 1
        tool("draft_edit", id=saved["id"], revision=saved["revision"], body="X", fail=True)
        again = tool("reply_context", draft_id=saved["id"])
        tool(
            "draft_edit", id=saved["id"], revision=saved["revision"], body="X", proof=again["proof"]
        )
        print("Passed original attachment bytes, unsent drafts, stale proof and mutation receipts")
        sql(
            container,
            """
            INSERT INTO pilot.projects (name,context) VALUES
            ('Shared','prints'),('Only school','studio-class');
            INSERT INTO pilot.calendars(name, contexts, writable) VALUES
            ('own','{prints}',true), ('shared','{prints,studio-class}',false),
            ('school','{studio-class}',true);
            INSERT INTO pilot.appointments(id,calendar,title,starts,ends,kind) VALUES
            ('ours','own','Visible','2026-12-01 10:00','2026-12-01 11:00','busy'),
            ('other','shared','Hidden','2026-12-01 14:00','2026-12-01 15:00','busy'),
            ('private','school','Do not reveal','2026-12-02 14:00','2026-12-02 15:00','busy');
        """,
        )
        assert "Only school" not in str(tool("project_list"))
        period = {"from": "2026-12-01", "until": "2026-12-07"}
        visible = tool("calendar_events", **period)
        busy = tool("calendar_availability", **period)
        assert len(visible["entries"]) == len(busy["entries"]) == 2
        assert "Visible" in str(visible) and "Hidden" not in str(visible)
        assert "Do not reveal" not in str(visible) and "title" not in str(busy)
        tool("calendar_events", **dict(period, until="2027-01-15"), fail=True)
        tool("ledger_list", fail=True)
        task = tool("task_create", title="Testing")
        key = task["issue"]
        task = tool("task_read", key=key)
        tool("task_update", key=key, revision=task["revision"], action="note", value="Test")
        revision = tool("task_read", key=key)["revision"]
        tool("task_project", key=key, revision=revision, project="Only school", fail=True)
        tool("task_project", key=key, revision=revision, project="Shared")
        assert tool("project_read", name="Shared")["projects"][0]["tasks"][0]["key"] == key
        revision = tool("task_read", key=key)["revision"]
        review_window = dict(
            key=key,
            revision=revision,
            action="window",
            window={"mode": "once", "from": "2026-12-10", "until": "2026-12-12", "minutes": 45},
        )
        first = tool("calendar_propose", **review_window)
        stale = tool("calendar_propose", **review_window)
        assert tool("scheduling_windows")["tasks"] == []
        approve(first)
        assert tool("scheduling_windows")["tasks"][0]["window"]["minutes"] == 45
        approve(stale, fail=True)
        tool(
            "calendar_propose",
            key=key,
            revision=revision + 1,
            action="block",
            event=dict(calendar="school"),
            fail=True,
        )
        tool("mail_backfill_cancel")
        proposal = tool("mail_backfill", since="2025-01-01")
        approve(proposal, approve=False)
        approve(proposal, fail=True)
        counters = dict(
            turn="abc", model="test", usage={"inputTokens": 3, "outputTokens": 2, "totalTokens": 5}
        )
        for _ in range(2):
            machine("usage", claim=claim, record=counters)
        machine("usage", claim=claim, record=dict(counters, model="changed"), fail=True)
        machine("usage", claim=claim, record=dict(turn="missing", model="test", usage={}))
        usage = request(root / "home", dict(op="usage", since="1h"), version=7)["result"]
        (row,) = usage["sessions"]
        assert row["context"] == "prints" and row["provider"] == "codex"
        assert (row["turns"], row["missing"], row["total_tokens"]) == (2, 1, 5)
        assert row["activity"] == "conversation"
        machine("usage", claim=claim, record=dict(counters, activity="title"), fail=True)
        machine("usage", claim=claim, record=dict(counters, turn="title", activity="title"))
        manager("heartbeat", claim=claim, ready=True)
        raw = b"change\n"
        blob = dict(size=len(raw), sha256=digest(raw), data=base64.b64encode(raw).decode())
        tool("workspace_propose_export", filename="../file.txt", blob=blob, fail=True)
        proposal = tool("workspace_propose_export", filename="file.txt", blob=blob)
        publisher = root / "tools/publisher/exports.sock"
        assert local_rpc(publisher, dict(op="claim")) is None
        approve(proposal, "riverside", fail=True)
        approve(dict(proposal, sha256="0" * 64), fail=True)
        approve(proposal)
        assert local_rpc(publisher, dict(op="claim"))["data"] == blob["data"]
        receipt = dict(op="ack", id=proposal["id"], sha256=blob["sha256"], copy=1)
        assert (
            local_rpc(publisher, receipt)
            == local_rpc(publisher, receipt)
            == {"status": "published"}
        )
        assert tool("git_status")["push_policy"] == "review"
        # A caller cannot add the server's automatic-push marker.
        tool(
            "git_checkpoint",
            summary="Spoofed",
            base=None,
            files=[dict(blob, path="test.md")],
            deleted=[],
            auto_push=True,
            fail=True,
        )
        item = tool(
            "git_checkpoint",
            summary="Start",
            base=None,
            files=[dict(blob, path="test.md")],
            deleted=[],
        )
        job = git("poll")
        assert item["push_policy"] == "review"
        assert job["op"] == "checkpoint" and "auto_push" not in job["snapshot"]
        tip = "b" * 40
        git("record", id=item["id"], tip=tip, remote_tip=None, diff="+change")
        assert git("poll")["op"] == "idle"
        review = reader("detail", id=item["id"])
        assert review["details"]["diff"] == "+change"
        approve(review)
        assert git("poll")["tip"] == tip
        git("pushed", id=item["id"], tip=tip)
        assert tool("git_status")["remote"] == tip
        print("Passed calendar, projects, tasks, review-bound bytes and Git approvals")
        reader("stop", lease=lease)
        tool("task_list", fail=True)
        machine("authorize", claim=claim, provider="codex", epoch=epoch, fail=True)
        manager("closed", lease=lease, pod=pod)
        assert reader("inspect")["state"] == "closed"
        reader("open", provider="codex", resume=lease, fail=True)
        assert reader("inspect")["state"] == "closed"
        reader("open", provider="vibe", fail=True)
        reader("open", provider="vibe", switch_from=new_id(), fail=True)
        switched = reader("open", provider="vibe", switch_from=lease)
        assert switched["provider"] == "vibe"
        reader("stop", lease=switched["lease"])
        manager("closed", lease=switched["lease"], pod=None)
        lease = reader("open", "studio-class", provider="vibe")["lease"]
        claim = dict(lease=lease, pod=new_id(), generation=strict["generation"])
        manager("bind", lease=lease, pod=claim["pod"], epoch=new_id())
        manager("heartbeat", claim=claim, ready=True)
        tool("task_create", title="Denied", fail=True)
        tool("mail_read", message_id=STRICT)
        tool("mail_read", message_id=ORIGINAL, fail=True)
        sql(container, "UPDATE pilot.contexts SET archived=true WHERE name='studio-class'")
        tool("mail_read", message_id=STRICT, fail=True)
        assert manager("sync")["sessions"][0]["state"] == "draining"
        print("Passed stop, pinned strict provider, read-only policy and immediate revocation")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("binary", type=Path)
    parser.add_argument("--deployment-base", type=Path)
    options = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="mra-state-") as directory:
        exercise(Path(directory), options.binary.resolve(), options.deployment_base)
