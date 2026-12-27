#!/usr/bin/env python3
"""Real reader, session bridges, PostgreSQL, state and publisher. Fake the remote
runner with a loopback mTLS service so that no test script ever runs on the host.
This checks legacy runner receipts only. The installer uses session Pods.
"""

import argparse
import base64
import hashlib
import json
import socketserver
import ssl
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from prototype_drafts import request
from prototype_live import POLICIES, Server, database, deploy, read, serve, sql, vim_reader
from prototype_sessions import session

import export_publisher
from session_mcp import exchange

DNS = "mrassistant-sandbox.mrassistant-sandbox-control.svc"
RAW = b"\x94\x00\xae\xff"
OUTPUT = "id,city\n31,Köln\n".encode()
NEXT = b"replaced after review\n"


def blob(data):
    return dict(size=len(data), data=base64.b64encode(data).decode(),
                sha256=hashlib.sha256(data).hexdigest())


class Controller(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            frame = self.rfile.read(int.from_bytes(self.rfile.read(4), "big"))
        except (BrokenPipeError, ConnectionResetError):
            # A client rejecting the server leaf can close with a reset.
            return
        if not frame:
            return  # The client rejected the server leaf after TLS negotiation.
        body = json.loads(frame)
        state = self.server
        if body["kind"] == "health":
            reply = dict(state="ready", generation=state.generation, pods=len(state.work), cleanup_age=0)
        else:
            assert body["kind"] == "access" and body["generation"] == state.generation
            assert set(body) == {"kind", "generation", "owner", "workspace_id", "request_id", "command"}
            work, rid, command = body["workspace_id"], body["request_id"], body["command"]
            op = command["op"]
            if op == "stage":
                assert work not in state.work
                assert command["files"] == [{"name": "01.dat", "blob": blob(RAW)}]
                state.work[work] = (body["owner"], OUTPUT)
                reply = dict(state="staged")
            elif op == "close":
                if work in state.work:
                    assert state.work.pop(work)[0] == body["owner"]
                reply = dict(state="closed")
            else:
                owner, data = state.work[work]
                assert owner == body["owner"]
                if op == "run":
                    script = command["script"]
                    state.runs.append((work, rid, script))
                    if script == "hold":
                        state.running.set()
                        assert state.release.wait(timeout=12)
                    if script == "change":
                        state.work[work] = owner, NEXT
                    reply = dict(state="completed", output=dict(
                        exit_code=0, stdout=blob(b"canary\x1b\x07\n")["data"], stderr="",
                        stdout_truncated=False, stderr_truncated=False))
                    if script in ("lost", "unknown"):
                        if script == "lost":
                            state.receipts[rid] = reply
                        return
                elif op == "snapshot":
                    assert command["filename"] == "records.csv"
                    reply = dict(state="snapshot", blob=blob(data))
                elif op == "status":
                    reply = state.receipts.get(rid, dict(state="unknown"))
                else:
                    raise AssertionError(op)
        frame = json.dumps(reply).encode()
        self.wfile.write(len(frame).to_bytes(4, "big") + frame)


@contextmanager
def controller(root):
    def openssl(*cmd):
        subprocess.run(["openssl", *cmd], cwd=root, check=True, capture_output=True)

    openssl("req", "-x509", "-nodes", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-days", "1", "-subj", "/CN=TEST", "-out", "ca.pem", "-keyout", "ca.key")
    for path, leaf, kind in (("srv", "peer.pem", "serverAuth"), ("tls", "tls.crt", "clientAuth")):
        openssl("req", "-new", "-nodes", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                "-subj", "/CN=TEST-LEAF", "-out", path + ".csr", "-keyout", path + ".key")
        (root / "ext").write_text(f"extendedKeyUsage={kind}\nsubjectAltName=DNS:{DNS}\n")
        openssl("x509", "-req", "-days", "1", "-in", path + ".csr", "-CA", "ca.pem",
                "-CAkey", "ca.key", "-CAcreateserial", "-extfile", "ext", "-out", leaf)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(root / "peer.pem", root / "srv.key")
    context.load_verify_locations(root / "ca.pem")
    context.verify_mode = ssl.CERT_REQUIRED
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Controller) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        server.generation = str(uuid4())
        server.work, server.receipts, server.runs = {}, {}, []
        server.running, server.release = threading.Event(), threading.Event()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield server
        finally:
            server.release.set()
            server.shutdown()


def wait(check, timeout=10):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        result = check()
        if result:
            return result
        time.sleep(0.06)
    raise AssertionError(f"Timed out checking {check!r}")


def rehearse(root, binary, base):
    home, adapter, tools = root / "home", root / "adapter", root / "tools"
    adapter.mkdir(mode=0o700)
    tools.mkdir(mode=0o700)
    policy = root / "policy.toml"
    policy.write_text(POLICIES.read_text())
    config = root / "sandbox.toml"

    def configure(enabled=True, reusable=True, exports=True, idle=900):
        data = dict(enabled=enabled, allowed_contexts=["prints"], reuse_verified=reusable,
                    exports_enabled=exports, idle_seconds=idle)
        tmp = config.with_suffix(".tmp")
        tmp.write_text("[sandbox]\n" + "".join(f"{k}={json.dumps(v)}\n" for k, v in data.items()))
        tmp.replace(config)

    configure()
    cli = [binary, "prototype", "--dir", home]
    options = ["--live-policy", policy, "--adapter-dir", adapter, "--session-tools-dir", tools]
    mailbox = Server(adapter, SimpleNamespace(root=root, files=root))
    mailbox.start()
    original = root / "contexts/prints/files/uploads/danger $(test).weird"
    original.parent.mkdir(parents=True)
    original.write_bytes(RAW)
    path = tools / "codex/prints.sock"
    other = tools / "codex/studio-budget.sock"
    vibe = tools / "vibe/prints.sock"
    publisher = str(tools / "publisher/exports.sock")
    folder = root / "contexts/prints/files/artifacts/exports"

    def state():
        return read(cli, "status")["live"]["sandbox"]

    def review(context="prints"):
        return request(home, dict(op="sandbox_exports", context=context), 7)

    def call(name, *args, **kwargs):
        return exchange(path, "sandbox_" + name, *args, **kwargs)

    def no_approval():
        assert export_publisher.exchange(publisher, {"op": "claim"}) is None
        assert not folder.exists()

    def status(lease, operation_id):
        result = call("status", {"operation_id": operation_id}, lease=lease)["result"]
        return result if result["status"] not in ("queued", "staging", "running") else None

    try:
        with database(root, disposable=True) as (db, container), controller(root) as ctl:
            db = deploy(cli, db, container, base)
            db.update(MRASSISTANT_SANDBOX_TLS=str(root), MRASSISTANT_SANDBOX_CONFIG=str(config),
                      MRASSISTANT_SANDBOX_ADDR="127.0.0.1:%s" % ctl.server_address[1])
            with serve(cli, db, *options):
                wait(lambda: state()["ready"])
                assert not call("hello", {})["result"]["exports"]
                no_approval()
                for sock in (vibe, other):
                    assert "error" in exchange(sock, "sandbox_hello", {})
                assert "error" in call("hello", {"context": "prints"})
                assert "error" in review("studio-budget")
                with session(path) as use, session(path) as peer, session(vibe) as guest:
                    item, = use("upload_list")["items"]
                    token = item["upload_id"]
                    run = dict(script="new", upload_ids=[token])
                    assert not any(n.startswith("sandbox_") for n in guest.names)
                    assert {n for n in use.names if n.startswith("sandbox_")} == {
                        "sandbox_run", "sandbox_close", "sandbox_status", "sandbox_export"}
                    use("sandbox_run", **run, path="/test", denied=True)
                    use("sandbox_run", **run, lease=str(uuid4()), denied=True)
                    use("sandbox_run", script="x", upload_ids=[token, token], denied=True)
                    for name in ("upload_snapshot", "sandbox_hello", "sandbox_review", "sandbox_exports"):
                        assert name not in use.names
                    result = use("sandbox_run", **run)
                    assert "lease" not in result and result["status"] == "completed", result
                    assert result["stdout"] == "canary��\n" and result["exit_code"] == 0
                    assert result["inputs"] == [dict(filename=original.name, upload_id=token,
                                                       path="/input/01.dat", size=len(RAW),
                                                       sha256=blob(RAW)["sha256"])]
                    work = dict(workspace_id=result["workspace_id"])
                    peer("sandbox_run", script="x", **work, denied=True)
                    peer("sandbox_close", **work, denied=True)
                    peer("sandbox_status", operation_id=result["operation_id"], denied=True)
                    peer("sandbox_export", filename="records.csv", **work, denied=True)
                    assert not peer("sandbox_status")["items"]
                    use("sandbox_export", filename="../records.csv", **work, denied=True)
                    assert use("sandbox_run", script="lost", **work)["status"] == "completed"
                    assert sum(row[-1] == "lost" for row in ctl.runs) == 1
                    print("Passed context, provider, bridge, input revision, escaped result and lost reply checks")
                    no_approval()
                    export = use("sandbox_export", filename="records.csv", **work)
                    identity = dict(id=export["operation_id"], sha256=export["sha256"])
                    assert export["status"] == "pending_review" and export["id"] == identity["id"]
                    assert "data" not in export and "data" not in review()["result"]["items"][0]
                    approve = dict(op="sandbox_review", context="prints", publish=True, **identity)
                    for change in (dict(sha256="0" * 64), dict(id=str(uuid4())), dict(context="studio-budget")):
                        assert "error" in request(home, approve | change, 7)
                    assert "error" in exchange(path, "sandbox_review", identity)
                    use("sandbox_run", **work, script="change")
                    discarded = use("sandbox_export", filename="records.csv", **work)
                    assert discarded["sha256"] == blob(NEXT)["sha256"]
                    assert use("sandbox_close", **work)["status"] == "closing"
                    wait(lambda: not ctl.work and state()["workspaces"] == 0)
                    assert use("sandbox_close", **work)["status"] == "closed"
                    no_approval()
                    with vim_reader(root, cli) as (keys, expect):
                        expect("All contexts")
                        keys(":exports", "Enter")
                        expect("File exports")
                        expect(discarded["sha256"])
                        keys("d")
                        expect("Discard this captured file?")
                        keys("y")
                        expect("Discarded")
                        keys("j")
                        expect(identity["sha256"])
                        keys("p")
                        expect("Publish this exact file")
                        no_approval()
                        keys("y")
                        expect("Publishing")
                        assert not folder.exists()
                        folder.mkdir(parents=True)
                        (folder / "records.csv").write_bytes(b"personal copy")
                        export_publisher.once(root, publisher)
                        keys("r")
                        expect("Published as   records (2).csv")
                        keys("Escape")
                        expect("All contexts")
                    receipt = use("sandbox_status", operation_id=identity["id"])
                    assert receipt["status"] == "published" and "data" not in receipt
                    assert request(home, approve, 7)["result"]["status"] == "published"
                    assert export_publisher.exchange(publisher, {"op": "claim"}) is None
                    assert (folder / "records.csv").read_bytes() == b"personal copy"
                    assert (folder / "records (2).csv").read_bytes() == OUTPUT
                    assert len(list(folder.iterdir())) == 2
                    assert use("sandbox_status", operation_id=discarded["id"])["status"] == "discarded"
                    assert original.read_bytes() == RAW
                    print("Passed reader-only approval and discard, immutable snapshot and verified publication")

                lease = call("hello", {})["result"]["lease"]
                rid = str(uuid4())
                start = call("run", run, lease=lease, request_id=rid)["result"]
                operation = start["operation_id"]
                assert "error" in call("run", run | {"script": "unexpected"}, lease=lease, request_id=rid)
                assert call("run", run, lease=lease, request_id=rid)["result"]["operation_id"] == operation
                result = wait(lambda: status(lease, operation))
                key = dict(workspace_id=result["workspace_id"])
                assert sum(row[0] == key["workspace_id"] for row in ctl.runs) == 1
                assert "error" in exchange(other, "sandbox_status", {}, lease=lease)
                assert "error" in exchange(vibe, "sandbox_status", {}, lease=lease)
                assert "error" in call("status", {"operation_id": operation})
                export_publisher.once(root, publisher)
                record = call("export", key | {"filename": "records.csv"}, lease=lease)["result"]
                pending = wait(lambda: status(lease, record["operation_id"]))
                assert pending["status"] == "pending_review"
                in_flight = call("run", key | {"script": "hold"}, lease=lease)["result"]
                assert ctl.running.wait(4)
                sql(container, "UPDATE pilot.contexts SET gdpr_strict=true WHERE name='prints'")
                assert "error" in call("status", {"operation_id": in_flight["operation_id"]}, lease=lease)
                assert "error" in call("hello", {}) and "error" in review()
                ctl.release.set()
                wait(lambda: not ctl.work and state()["workspaces"] == 0)
                sql(container, "UPDATE pilot.contexts SET gdpr_strict=false WHERE name='prints'")
                assert "error" in call("status", {}, lease=lease)
                assert not review()["result"]["items"]
                assert export_publisher.exchange(publisher, {"op": "claim"}) is None
                sql(container, "UPDATE pilot.contexts SET archived=true WHERE name='prints'")
                assert "error" in call("hello", {})
                sql(container, "UPDATE pilot.contexts SET archived=false WHERE name='prints'")
                print("Passed idempotency, mid-command revocation, strict and archived context checks")

                with session(path) as use:
                    prior = len(ctl.runs)
                    original.write_bytes(b"diff")
                    assert use("sandbox_run", **run)["status"] == "failed"
                    assert len(ctl.runs) == prior
                    wait(lambda: state()["workspaces"] == 0)
                    original.write_bytes(RAW)
                    run["upload_ids"] = [use("upload_list")["items"][0]["upload_id"]]
                    assert use("sandbox_run", **(run | {"script": "unknown"}))["status"] == "unknown"
                    wait(lambda: not ctl.work and state()["workspaces"] == 0)
                    assert len(ctl.runs) == prior + 1
                    configure(reusable=False, exports=False)
                    assert "error" in call("status", {}, lease=lease)
                with session(path) as once:
                    result = once("sandbox_run", **run)
                    assert result["status"] == "completed" and not {"operation_id", "workspace_id"} & set(result)
                    assert {n for n in once.names if n.startswith("sandbox_")} == {"sandbox_run"}
                    wait(lambda: not ctl.work and state()["workspaces"] == 0)

                single = call("hello", {})["result"]["lease"]
                started = call("run", run, lease=single)["result"]
                wait(lambda: not ctl.work and state()["workspaces"] == 0)
                assert status(single, started["operation_id"])["status"] == "completed"
                assert "error" in call("status", {}, lease=single)

                configure(exports=False, idle=2)
                with session(path) as use:
                    result = use("sandbox_run", **run)
                    assert result["status"] == "completed"
                    assert "sandbox_export" not in use.names
                    wait(lambda: not ctl.work and state()["workspaces"] == 0)
                    assert use("sandbox_status", operation_id=result["operation_id"])["workspace_status"] == "closed"
                # The replacement certificate is signed by the same test CA.
                # A mis-pinned controller must never receive the input manifest.
                pin = root / "peer.pem"
                trusted = pin.read_bytes()
                try:
                    with session(path) as use:
                        prior = len(ctl.runs)
                        pin.write_bytes((root / "tls.crt").read_bytes())
                        assert use("sandbox_run", **run)["status"] == "unknown"
                        assert not ctl.work and len(ctl.runs) == prior
                        assert use("upload_list")["items"]
                finally:
                    pin.write_bytes(trusted)
                wait(lambda: state()["workspaces"] == 0)
                print("Passed peer certificate rotation failure without disclosing any upload bytes")
                lease = call("hello", {})["result"]["lease"]
                ctl.generation = str(uuid4())
                wait(lambda: "error" in call("status", {}, lease=lease))
                configure(enabled=False, exports=False)
                wait(lambda: not state()["ready"])
                assert "error" in call("hello", {})
                with session(path) as use:
                    assert use("upload_list")["items"]
                    assert "sandbox_run" not in use.names
                config.write_text("[sandbox]\nenabled=true\nallowed_contexts=['prints']\nbad=true\n")
                assert "error" in call("hello", {})
                print("Passed single-command fallback, unknown result, idle expiry, controller restart and kill switch")
    finally:
        mailbox.shutdown()
        mailbox.server_close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--deployment-base", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="mra-sb-") as directory:
        rehearse(Path(directory), args.binary.resolve(), args.deployment_base)
