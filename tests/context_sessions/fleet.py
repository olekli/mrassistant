#!/usr/bin/env python3
"""Real PostgreSQL and state service, synthetic contexts, no live provider or cluster."""

import argparse
import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from state import (
    Adapter,
    POLICIES,
    coordinator,
    database,
    deploy,
    local_rpc,
    new_id,
    request,
    serve,
    sql,
)
import transfer_registry as transfers
from mra_sessions.common import Fault

RESOURCES = (
    "namespace",
    "isolation",
    "account",
    "quota",
    "workspace",
    "codex-history",
    "vibe-history",
    "codex",
    "vibe",
    "observer",
    "manager",
)


def check(root, binary, base):
    home = root / "home"
    cli = [binary, "prototype", "--dir", home]
    adapter, control, publisher, source = (
        root / name for name in ("adapter", "control", "files", "mail")
    )
    for d in (adapter, control, publisher, source):
        d.mkdir(mode=0o700)
    live = root / "live.toml"
    live.write_text(
        POLICIES.read_text()
        .replace("session = false", "session = true")
        .replace("[studio-class]", "[studio-class]\ngdpr-strict=true")
    )
    config = root / "fleet.json"
    config.write_text(
        json.dumps(
            dict(
                version=2,
                capacity=2,
                installation=dict(
                    automatic=True, owner="fleet", writers=12, git_auto_push=True
                ),
            )
        )
    )
    options = [
        "--live-policy",
        live,
        "--adapter-dir",
        adapter,
        "--transfer-dir",
        publisher,
        "--session-control-dir",
        control,
        "--session-policy",
        config,
    ]
    socket = publisher / "publisher/exports.sock"

    def ui(op, deny=False, **args):
        reply = request(home, dict(op=op, **args), version=7)
        assert ("error" in reply) == deny, (op, reply)
        return reply.get("result")

    def read(op, context="prints", deny=False, **args):
        return ui(
            "session_control", deny, operation=dict(op=op, context=context, **args)
        )

    def internal(op, deny=False, **args):
        response = coordinator.state(dict(op=op, **args))
        assert ("error" in response) == deny, (op, response)
        return response.get("result")

    def manage(action, **args):
        return internal(
            "manager", args.pop("deny", False), action=dict(action=action, **args)
        )

    def setup(action, **args):
        return internal(
            "provision", args.pop("deny", False), action=dict(action=action, **args)
        )

    def repository(action, deny=False, **args):
        return internal("git_setup", deny, action=dict(action=action, **args))

    def writer(slot, action, deny=False, **args):
        return internal("writer", deny, writer=slot, action=dict(action=action, **args))

    def register(workspace):
        slot = None
        for i in range(12):
            name = f"writer-{i:02}"
            info = writer(name, "binding")
            if info and info["workspace"] == workspace:
                slot = name
                break
        assert slot and info["state"] == "reserved"
        wrong = "writer-11" if slot != "writer-11" else "writer-10"
        key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI" + "A" * 43
        writer(wrong, "key", True, workspace=workspace, public_key=key)
        writer(slot, "key", workspace=workspace, public_key=key)
        writer(slot, "key", True, workspace=workspace, public_key=key[:-1] + "J")
        job = repository("claim")
        assert job["workspace"] == workspace and job["public_key"] == key
        repository(
            "created",
            True,
            workspace=workspace,
            attempt=new_id(),
            repository_id=1,
            deploy_id=2,
        )
        assert not repository("claim")
        sql(
            container,
            "UPDATE pilot.workspace_writers SET deadline=now()-interval '1 second' WHERE attempt IS NOT NULL",
        )
        other = repository("claim")
        assert other["marker"] == job["marker"] and other["attempt"] != job["attempt"]
        ids = dict(workspace=workspace, repository_id=1, deploy_id=2)
        repository("created", True, attempt=job["attempt"], **ids)
        repository("created", attempt=other["attempt"], **ids)
        writer(
            slot, "verified", True, workspace=workspace, repository_id=1, deploy_id=3
        )
        writer(slot, "verified", **ids)
        assert writer(slot, "binding")["state"] == "ready"
        assert read("inspect")["workspace"]["git"] == "ready"
        return slot, wrong, ids

    def check_receipts(slot, wrong, ids):
        def tool(method, **args):
            return internal(
                "tool",
                claim=claims["prints"],
                request=new_id(),
                action=method,
                args=args,
            )

        def git(action, deny=False, worker=slot, job=None, **args):
            proof = {k: job[k] for k in ("receipt", "generation")} if job else {}
            return internal(
                "git",
                deny,
                writer=worker,
                action=dict(action=action, workspace=ids["workspace"], **args),
                **proof,
            )

        def approve(item):
            return read("review", id=item["id"], sha256=item["sha256"], approve=True)

        data = b"private example\n"
        blob = dict(
            data=base64.b64encode(data).decode(),
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
        )
        export = tool("workspace_propose_export", filename="example.txt", blob=blob)
        assert export["state"] == "pending" and not local_rpc(socket, {"op": "claim"})

        def checkpoint(base, paths):
            item = tool(
                "git_checkpoint",
                summary="Synthetic",
                base=base,
                files=[dict(blob, path=path) for path in paths],
                deleted=[],
            )
            assert item["push_policy"] == "automatic" and item["state"] == "queued"
            git("poll", True, worker=wrong)
            job = git("poll")
            assert job["op"] == "checkpoint" and job["id"] == item["id"]
            assert job["snapshot"]["auto_push"] is True
            return job

        def publish(job, tip, remote):
            # No reader decision. The trusted worker still needs a fresh
            # repository and deploy-key check before it may push this tip.
            args = dict(
                id=job["id"], tip=tip, remote_tip=remote, diff="+private example"
            )
            git("record", True, job=dict(job, receipt=new_id()), **args)
            git("record", True, worker=wrong, job=job, **args)
            git("record", job=job, **args)
            detail = read("detail", id=job["id"])
            assert detail["kind"] == "git" and detail["state"] == "approved"
            assert detail["details"]["authorization"] == "automatic"
            assert detail["details"]["diff"] == args["diff"]
            read("detail", "invoices", deny=True, id=job["id"])
            assert not any(
                r["kind"] == "git" and r["state"] == "pending"
                for r in read("reviews")["items"]
            )
            assert git("poll")["op"] == "idle"
            check = repository("claim")
            assert all(check[k] == v for k, v in ids.items())
            repository(
                "created", True, attempt=check["attempt"], **dict(ids, deploy_id=3)
            )
            assert git("poll")["op"] == "idle"
            repository("created", attempt=check["attempt"], **ids)
            git("poll", True, worker=wrong)
            push = git("poll")
            assert push["op"] == "push" and push["id"] == job["id"]
            assert push["tip"] == tip and push["remote_tip"] == remote
            assert read("detail", id=job["id"])["state"] == "claimed"
            git("pushed", True, job=job, id=job["id"], tip=tip)
            git("pushed", True, worker=wrong, job=push, id=job["id"], tip=tip)
            stale = dict(push, generation=new_id())
            git("pushed", True, job=stale, id=job["id"], tip=tip)
            git("pushed", True, job=push, id=job["id"], tip="a" * 40)
            assert read("detail", id=job["id"])["state"] == "claimed"
            git("pushed", job=push, id=job["id"], tip=tip)
            complete = read("detail", id=job["id"])
            assert complete["state"] == "complete" and complete["result"]["tip"] == tip
            assert complete["details"]["authorization"] == "automatic"

        assert read("inspect")["workspace"]["push_policy"] == "automatic"
        assert tool("git_status")["push_policy"] == "automatic"
        tip = "b" * 40
        publish(checkpoint(None, ["first.md"]), tip, None)
        assert tool("git_status")["remote"] == tip
        same = checkpoint(tip, ["first.md"])
        git("record", job=same, id=same["id"], tip=tip, remote_tip=tip, diff="")
        assert not repository("claim") and git("poll")["op"] == "idle"
        assert all(r["id"] != same["id"] for r in read("reviews")["items"])

        # A Git policy never authorizes other operations on the same workspace.
        assert read("detail", id=export["id"])["state"] == "pending"
        assert not local_rpc(socket, {"op": "claim"})
        approve(export)
        queued = local_rpc(socket, {"op": "claim"})
        assert (
            queued["workspace"] == ids["workspace"] and queued["data"] == blob["data"]
        )
        receipt = dict(
            op="ack",
            id=export["id"],
            sha256=blob["sha256"],
            copy=1,
            receipt=queued["receipt"],
        )
        try:
            assert (
                local_rpc(socket, dict(receipt, receipt=new_id())).get("status")
                != "published"
            )
        except Fault:
            pass
        assert (
            local_rpc(socket, receipt)
            == local_rpc(socket, receipt)
            == {"status": "published"}
        )

        # A closing checkpoint can reach the writer after its session is gone.
        closing = checkpoint(tip, ["first.md", "second.md"])
        claim = claims["prints"]
        read("stop", lease=claim["lease"])
        manage("closed", lease=claim["lease"], pod=claim["pod"])
        publish(closing, "c" * 40, tip)
        primary = start("prints")
        assert tool("git_status")["remote"] == "c" * 40
        print(
            "Passed automatic Git pushes, closing snapshots, identity checks, "
            "worker isolation and reviewed exports"
        )
        return primary

    def routes():
        return {p["name"]: p for p in ui("capabilities")["policies"]}

    def save(text):
        ui("save_settings", config=text, revision=ui("get_settings")["revision"])

    def assignments():
        return {row["context"]: row for row in local_rpc(socket, {"op": "transfers"})}

    def prepare():
        seen = set()
        while item := setup("claim"):
            claim = item["claim"]
            workspace = claim["workspace"]
            assert workspace not in seen
            seen.add(workspace)
            assert setup("renew", claim=claim)["expires"]
            for resource in RESOURCES:
                entry = item["observed"].get(
                    resource, dict(identity=new_id(), volume=None)
                )
                setup(
                    "observed", claim=claim, evidence=dict(resource=resource, **entry)
                )
            setup("complete", claim=claim)
            setup("complete", claim=claim, deny=True)
        for row in manage("sync")["registry"]["workspaces"]:
            if row["register"]:
                manage(
                    "register",
                    workspace=row["workspace"],
                    revision=row["revision"],
                    namespace=new_id(),
                    deny=True,
                )
                manage(
                    "register",
                    workspace=row["workspace"],
                    revision=row["revision"],
                    namespace=row["namespace"],
                )
        transfers.reconcile_files(source)
        return seen

    epochs = {}
    claims = {}
    sequence = {}
    streams = {}
    observer = new_id()

    def observe(ctx, state, revision=1):
        sequence[ctx] = sequence.get(ctx, 0) + 1
        return dict(
            observer=observer,
            sample=dict(
                stream=streams.setdefault(ctx, new_id()),
                seq=sequence[ctx],
                revision=revision,
                state=state,
            ),
        )

    def beat(ctx, state="idle", revision=1, deny=False):
        manage(
            "heartbeat",
            claim=claims[ctx],
            epoch=epochs[ctx],
            ready=True,
            observation=observe(ctx, state, revision),
            deny=deny,
        )

    def start(ctx, provider="codex"):
        lease = read("open", ctx, provider=provider)["lease"]
        s = next(s for s in manage("sync")["sessions"] if s["lease"] == lease)
        claims[ctx] = dict(lease=lease, pod=new_id(), generation=s["generation"])
        epochs[ctx] = new_id()
        manage("bind", lease=lease, pod=claims[ctx]["pod"], epoch=epochs[ctx])
        beat(ctx)
        return lease

    def abandon(ctx, age):
        # Preserve the order of earlier, already closed sessions as time advances.
        sql(
            container,
            f"UPDATE pilot.sessions SET detached=now()-interval '{age}',"
            f"idle_since=now()-interval '{age}',opened=opened-interval '16 hours' WHERE context='{ctx}'",
        )

    def exercise():
        call = Adapter(adapter)
        call("seed_settings", descriptions={"prints": "Original"})
        assert len(routes()) == 10
        assert all(p["session_route"] == "disabled" for p in routes().values())
        assert not list((publisher).glob("*/prints.sock"))
        assert "error" in request(home, {"op": "capabilities"}, version=6)
        claim = setup("claim")["claim"]
        setup("complete", claim=claim, deny=True)
        setup("renew", claim=dict(claim, revision=2), deny=True)
        setup(
            "observed",
            claim=claim,
            evidence=dict(resource="unsafe", identity=new_id()),
            deny=True,
        )
        setup(
            "observed",
            claim=claim,
            evidence=dict(resource="namespace", identity=new_id()),
        )
        setup(
            "observed",
            claim=claim,
            evidence=dict(resource="namespace", identity=new_id()),
            deny=True,
        )
        setup("failed", claim=claim, reason="unavailable")
        ctx = next(
            n for n, v in assignments().items() if v["workspace"] == claim["workspace"]
        )
        assert read("inspect", ctx)["workspace"]["phase"] == "failed"
        read("retry", ctx)
        assert len(prepare()) == 10
        assert all(p["session_route"] == "pod" for p in routes().values()), routes()
        read("open", "studio-class", provider="codex", deny=True)
        sql(container, "UPDATE pilot.workspace_installation SET paused=true")
        read("open", "invoices", provider="codex", deny=True)
        sql(container, "UPDATE pilot.workspace_installation SET paused=false")
        assert not (source / "contexts/invoices/AGENTS.md").exists()
        assert "invoices" in ui("status")["live"]["upload_contexts"]
        print(
            "Passed enrollment, retry, UID fencing, transfer readiness and Vibe-only routing"
        )
        original = assignments()
        identity = register(original["prints"]["workspace"])
        start("prints")
        primary = check_receipts(*identity)
        handle = manage("ticket", ticket=read("open", provider="codex")["ticket"])[
            "handle"
        ]
        before = ui("get_settings")["config"]
        save(before + '\n[contexts.fresh]\ndescription="Synthetic addition"\n')
        assert routes()["fresh"]["session_route"] == "disabled"
        assert len(prepare()) == 1
        added = assignments()["fresh"]
        assert routes()["fresh"]["session_route"] == "pod"
        assert read("inspect")["connection"] == handle
        assert original["prints"] == assignments()["prints"]
        save(ui("get_settings")["config"].replace("Original", "Edited"))
        assert internal("start", claim=claims["prints"])["description"] == "Edited"
        assert not setup("claim")
        assert read("inspect")["lease"] == primary
        data = b"\xff\xfe\x00\x01"
        import hashlib

        payload = dict(
            op="upload",
            context="fresh",
            filename="bytes.bin",
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
        )

        def send():
            return subprocess.run(
                [sys.executable, "-IB", Path(__file__).resolve().parents[1] / "transfer_fixture.py", source],
                input=json.dumps(payload).encode() + b"\n" + data,
                capture_output=True,
                env=dict(os.environ, MRASSISTANT_TRANSFER_SOCKET=str(socket)),
            )

        result = send()
        assert result.returncode == 0, result.stderr
        assert (source / "contexts/fresh/files/uploads/bytes.bin").read_bytes() == data
        print(
            "Passed live addition during a connected session, description update and byte-for-byte upload"
        )
        start("studio-class", "vibe")
        second = "studio-class"
        abandon(second, "29 minutes 59 seconds")
        assert not read("inspect", second)["eligible"]
        abandon(second, "30 minutes")
        assert read("inspect", second)["eligible"]
        assert not any(row["reclaim"] for row in manage("sync")["sessions"])
        assert all("seconds_left" not in row for row in manage("sync")["sessions"])
        assert read("open", "fresh", provider="codex")["state"] == "reclaiming"
        entry = next(row for row in manage("sync")["sessions"] if row["reclaim"])
        assert entry["lease"] == claims[second]["lease"]
        # Reconnect between selection and the closing checkpoint.
        h = manage("ticket", ticket=read("open", second, provider="vibe")["ticket"])[
            "handle"
        ]
        assert not manage(
            "reclaim",
            claim=claims[second],
            key=entry["reclaim"],
            observation=observe(second, "idle"),
        )["draining"]
        manage("detach", lease=entry["lease"], handle=h)
        for mode in ("working", "waiting", "unknown"):
            beat(second, mode)
            abandon(second, "12 hours")
            assert read("inspect", second)["model"] == mode
            assert read("open", "fresh", provider="codex")["state"] == "capacity"
        beat(second, "idle", 2)
        assert not read("inspect", second)["eligible"]
        abandon(second, "33 minutes")
        sql(
            container,
            "UPDATE pilot.sessions SET activity_at=now()-interval '27 seconds'",
        )
        assert read("inspect", second)["model"] == "unknown"
        assert not any(s["reclaim"] for s in manage("sync", pressure=True)["sessions"])
        beat(second, "idle", 2)
        assert not read("inspect", second)["eligible"]
        manage("detach", lease=primary, handle=handle)
        beat("prints")
        abandon(second, "60 minutes")
        abandon("prints", "37 minutes")
        assert read("open", "fresh", provider="codex")["state"] == "reclaiming"
        entry = next(row for row in manage("sync")["sessions"] if row["reclaim"])
        assert entry["lease"] == claims[second]["lease"]
        assert manage(
            "reclaim",
            claim=claims[second],
            key=entry["reclaim"],
            observation=observe(second, "idle", 2),
        )["draining"]
        assert read("open", "fresh", provider="codex")["state"] == "reclaiming"
        manage("closed", lease=entry["lease"], pod=claims[second]["pod"])
        assert read("inspect", second)["reason"] == "idle_capacity"
        start("fresh")
        assert "expires" not in read("inspect")
        print(
            "Passed no age limit, confirmed model activity, 30-minute threshold, reconnect race and longest-idle reclamation"
        )
        save(before)
        assert send().returncode != 0
        assert "fresh" not in assignments()
        beat("fresh", deny=True)
        manage("closed", lease=claims["fresh"]["lease"], pod=claims["fresh"]["pod"])
        save(before + '\n[contexts.fresh]\ndescription="Return"\n')
        assert assignments()["fresh"]["workspace"] == added["workspace"]
        assert len(prepare()) == 1
        sql(
            container,
            "UPDATE pilot.sessions SET expires=now()-interval '1 second' WHERE context='prints'",
        )
        beat("prints", deny=True)
        assert manage("sync")["sessions"][0]["state"] == "draining"
        print(
            "Passed archive, reactivation, retained identities, expired heartbeat and transfer denial"
        )
        return assignments()

    with database(root, disposable=True) as (db, container):
        db = deploy(cli, db, container, base)
        with (
            patch.object(coordinator, "SOCKET", control / "session-control.sock"),
            patch.object(transfers, "TRANSFER_SOCKET", str(socket)),
        ):
            with serve(cli, db, *options):
                saved = exercise()
            with serve(cli, db, *options):
                assert assignments() == saved
                assert not setup("claim")
                print("Passed restart with a stable registry")
                # Exhaust the smaller fixture's writer pool. Workspace and
                # transfer setup are independent of Git availability.
                full = ui("get_settings")["config"] + "".join(
                    f'\n[contexts.context-{idx:02}]\ndescription="Test"\n'
                    for idx in range(len(saved), 31)
                )
                save(full)
                assert len(prepare()) == 31 - len(saved)
                assert len(assignments()) == len(routes()) == 31
                assert all(p["session_route"] == "pod" for p in routes().values())
                assert read("inspect", "context-30")["workspace"]["git"] == "pending"
                revision = ui("get_settings")["revision"]
                ui(
                    "save_settings",
                    True,
                    config=full + '\n[contexts.extra]\ndescription="Overflow"\n',
                    revision=revision,
                )
                assert ui("get_settings")["revision"] == revision and not setup("claim")
                print(
                    "Passed 31-context limit and Git exhaustion without blocking a workspace"
                )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("binary", type=Path)
    parser.add_argument("--deployment-base", type=Path)
    options = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="mra-fleet-") as directory:
        check(Path(directory), options.binary.resolve(), options.deployment_base)
