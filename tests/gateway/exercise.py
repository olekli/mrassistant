#!/usr/bin/env python3
"""Real HTTP/1.1 + mTLS + WSS with synthetic profiles, files, shell and reader.
Run --seconds 660 for two credential lifetimes and a full proxy idle interval.
"""

import argparse
import concurrent.futures
import contextlib
import hashlib
import json
import os
from pathlib import Path
import socket
import ssl
import struct
import tempfile
import time
import uuid

import websocket

from fixture import (
    APP,
    BINDING,
    CONTEXT,
    FILENAME,
    IP,
    Lab,
    MARK,
    WORKSPACE,
    encode,
    local,
    uuid4,
    wait,
)


def read_exact(connection, n):
    data = b""
    while len(data) < n:
        chunk = connection.recv(n - len(data))
        if not chunk:
            raise EOFError("short terminal data")
        data += chunk
    return data


def req(op, **extra):
    return encode(dict(version=7, request=dict(op=op, **extra)))


def header(data, filename=FILENAME):
    return dict(
        op="upload",
        context=CONTEXT,
        filename=filename,
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
    )


def upload(data, **overrides):
    record = header(data)
    record.update(overrides)
    return encode(record) + b"\n" + data


def publication(data):
    file = header(data)
    fields = (WORKSPACE, "3", CONTEXT, file["filename"], str(file["size"]), file["sha256"])
    token = hashlib.sha256(b"".join(v.encode() + b"\0" for v in fields)).hexdigest()
    return encode(dict(file=file, revision=3, workspace=WORKSPACE, transfer=token)) + b"\n" + data


def contracts(lab):
    if lab.proxy:

        def restart(wrong):
            lab.traefik.terminate()
            lab.traefik.wait(timeout=12)
            lab.start_proxy(wrong)

        total = len(lab.calls)
        restart(True)
        wait(lambda: lab.request("capabilities").status_code in (500, 502))
        assert len(lab.calls) == total
        restart(False)
        wait(lambda: lab.request("capabilities").ok)
        print("Production proxy template rejects an incorrect server certificate", flush=True)
    assert lab.request("capabilities").status_code == 200
    unknown = lab.idp.sign(header={"kid": "unknown"})
    for bad, status in [
        ("xxx", 401),
        (lab.idp.sign(sub=uuid4()), 403),
        (lab.idp.sign(iss="other"), 401),
        (lab.idp.sign(exp=1), 401),
        (lab.idp.sign(client_id="foreign"), 401),
        (lab.idp.sign(scp=["service"]), 403),
        (lab.idp.sign(aud=[]), 403),
        (lab.idp.sign(aud=[APP]), 403),
        (lab.idp.sign(aud=["mrassistant", "spare"]), 403),
        (lab.idp.sign(header={"jku": "https://other.invalid"}), 401),
        (lab.idp.sign(header={"typ": "id_token"}), 401),
        (lab.idp.sign(iat=int(time.time()) - 700), 401),
        (lab.idp.sign(scope="user"), 401),
        (lab.idp.sign()[:-5] + "ABxR5", 401),
        (unknown, 401),
        (unknown, 401),
    ]:
        r = lab.request("capabilities", token=bad)
        assert r.status_code == status, (r.status_code, status)
        assert set(r.json()) == {"request_id", "retry", "error"}
    assert lab.idp.fetches == 1, "unknown key storm"
    for extra in [
        {"Cookie": "test=1"},
        {"Origin": "https://other.test"},
        {"Content-Encoding": "gzip"},
    ]:
        assert lab.request("capabilities", headers=extra).status_code == 400
    assert lab.request("capabilities?x=y").status_code == 400
    assert lab.request("capabilities", headers={"X-Mra-Protocol": "0"}).status_code == 426
    assert (
        lab.request("rpc", headers={"X-Mra-Installation": "wrong"}, data=req("status")).status_code
        == 426
    )
    assert lab.request("unknown").status_code == 404
    assert lab.request("sessions", data=req("status")).status_code == 400
    assert (
        lab.request(
            "rpc", data=req("session_control", operation={"op": "inspect", "context": "work"})
        ).status_code
        == 400
    )
    assert lab.request("rpc", data=req("status") + b"{}").status_code == 400
    assert lab.request("rpc", data=req("status", bad="key")).status_code == 400
    assert (
        lab.request("rpc", data=b'{"version":7,"request":{"op":"list","op":"changes"}}').status_code
        == 400
    )
    total = len(lab.calls)
    for op in [
        "ingest",
        "route",
        "sync",
        "sample_history",
        "calendar_samples",
        "preview_contexts",
        "sandbox_exports",
        "sandbox_review",
        "put",
        "get",
        "manager",
        "git",
        "tool",
    ]:
        assert lab.request("rpc", data=req(op)).status_code == 400
    for op in ["tool", "provision", "manager", "git", "authorize", "ticket", "usage", "other"]:
        assert (
            lab.request("sessions", data=req("session_control", operation={"op": op})).status_code
            == 400
        )
    assert len(lab.calls) == total
    assert (
        lab.request(
            "files/upload", data=b"too small", headers={"Content-Type": "application/octet-stream"}
        ).status_code
        == 400
    )
    assert lab.request("streams/renew", data=encode(dict(stream=uuid4()))).status_code == 409
    lab.binding = "de" * 32
    assert lab.request("capabilities").status_code == 426
    lab.binding = BINDING
    for n in lab.ports[1:4]:
        try:
            tls = ssl.create_default_context(cafile=str(lab.pki / "internal-ca/ca.pem"))
            with socket.create_connection((IP, n), timeout=2) as raw:
                with tls.wrap_socket(raw, server_hostname=IP) as sock:
                    sock.sendall(b"bad\n")
                    assert not sock.recv(32)
        except (ssl.SSLError, ConnectionError):
            pass
    print("Identity, scope, routing, nested allowlists and mTLS denials passed", flush=True)


def parity(lab):
    ident = uuid4()
    cmd = dict(request_id=ident)
    edit = dict(cmd, key="T-1", revision=3, line="done")
    shared = dict(context="work", id=ident, revision=1)
    actor = dict(context="work", recipient="a@example.test")
    test = [
        ("list", {}),
        ("changes", {}),
        ("bodies", dict(ids=["a"])),
        ("archive", dict(offset=0, query="", context="work")),
        ("capabilities", {}),
        ("usage", dict(since="7d")),
        ("sync_details", {}),
        ("ignored_senders", {}),
        ("allow_sender", dict(cmd, address="test@example.test")),
        ("slack_posts", dict(id="a", revision=2)),
        ("get_settings", {}),
        ("save_settings", dict(revision=1, config="a")),
        ("refresh_calendar", {}),
        ("planning", dict(action="clear", key="T-1", revision=1, **cmd)),
        ("session_project", dict(cmd, name="test", context="work")),
        ("review", dict(cmd, message_id="a", context="work", revision=3, line="ignore")),
        ("draft", dict(cmd, id=ident, revision=1, action="discard")),
        ("contact", shared),
        ("contact_edit", dict(cmd, **shared)),
        ("recipient_notes", actor),
        ("save_recipient_notes", dict(cmd, text="test", **actor)),
        ("reject_recipient_notes", dict(cmd, proposal_version=ident, **actor)),
        ("recipient_directory", dict(context="work")),
        ("attach_drafts", dict(context="work")),
        ("outbox", dict(context="work")),
        ("edit", edit),
        ("update", dict(context="work")),
        ("attachment_downloads", {}),
        ("attachment_fetch", dict(id=ident)),
        (
            "attachment_received",
            dict(id=ident, sha256="b" * 64, destination=dict(host="local", copy=1)),
        ),
        ("attachment_failed", dict(id=ident, reason="no_space")),
    ]
    for op, args in test:
        assert "result" in lab.rpc(op, **args), op
        assert lab.calls[-1]["op"] == op
        if "request_id" in args:
            assert lab.calls[-1]["request_id"] == ident
        assert lab.request("rpc", data=req(op, unknown="x", **args)).status_code == 400, op
    controls = [
        ("open", dict(provider="vibe")),
        ("inspect", {}),
        ("retry", {}),
        ("stop", dict(lease=ident)),
        ("detail", dict(id=ident)),
        ("reviews", {}),
        ("review", dict(id=ident, sha256="c" * 64, approve=False)),
    ]
    for op, args in controls:
        operation = dict(op=op, context="work", **args)
        assert "result" in lab.rpc("session_control", operation=operation)
        assert (
            lab.request(
                "sessions", data=req("session_control", operation=dict(operation, extra=1))
            ).status_code
            == 400
        )
    assert "changed" in lab.rpc("edit", **dict(edit, line="error"))["error"]
    count = len(lab.calls)
    assert "confirmation" in lab.rpc("edit", **dict(edit, line="drop"))["error"]
    assert len(lab.calls) == count + 1, "An uncertain mutation was replayed"
    print("All reader and session variants passed, including lost-response behavior", flush=True)


def ticket(lab, provider="codex"):
    resp = lab.rpc("session_control", operation=dict(op="open", context=CONTEXT, provider=provider))
    outer = resp["result"]["ticket"]
    assert outer not in lab.manager.tickets
    return outer


@contextlib.contextmanager
def terminal(lab, provider="codex"):
    existing = set(lab.manager.streams)
    outer = ticket(lab, provider)
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(8)
        conn.connect(str(lab.home / "session.sock"))
        conn.sendall(b"MRA1 " + outer.encode())
        assert read_exact(conn, 3) == b"OK\n"
        assert read_exact(conn, len(MARK)) == MARK.encode()
        interaction(conn)
        yield conn
    wait(lambda: set(lab.manager.streams) == existing)
    with socket.socket(socket.AF_UNIX) as replay:
        replay.settimeout(4)
        replay.connect(str(lab.home / "session.sock"))
        replay.sendall(b"MRA1 " + outer.encode())
        assert replay.recv(3) == b""


def interaction(conn):
    keys = "\x1b[200~Grüße\n世界\x1b[201~".encode()
    message = struct.pack("!cIHH", b"R", 4, 32, 144) + struct.pack("!cI", b"I", len(keys)) + keys
    conn.sendall(message)
    assert read_exact(conn, len(message)) == message


def connect_ws(lab, token):
    return websocket.create_connection(
        lab.site.replace("https:", "wss:") + "/api/v1/terminal",
        header=[
            "Authorization: Bearer " + token,
            "X-Mra-Protocol: 1",
            "X-Mra-Installation: " + BINDING,
        ],
        suppress_origin=True,
        sslopt={"ca_certs": lab.session.verify},
        timeout=6,
    )


def negative_ws(lab):
    token = lab.idp.sign()
    try:
        connect_ws(lab, lab.idp.sign(sub=uuid4()))
        raise AssertionError("Wrong user upgraded")
    except websocket.WebSocketBadStatusException as err:
        assert err.status_code == 403
    for different in [True, False]:
        outer = lab.request(
            "sessions",
            token=token,
            data=req(
                "session_control", operation=dict(op="open", provider="vibe", context=CONTEXT)
            ),
        ).json()["result"]["ticket"]
        with contextlib.closing(connect_ws(lab, lab.idp.sign() if different else token)) as sock:
            sock.send_binary(uuid.UUID(outer).bytes)
            if not different:
                assert sock.recv() == b"OK\n" and sock.recv() == MARK.encode()
                sock.send_binary(b"R\0\0\0\4\0\0\0\1")
            try:
                assert not sock.recv()
            except websocket.WebSocketConnectionClosedException:
                pass
    wait(lambda: not lab.manager.streams)


def files(lab):
    body = b"\x00\xff" + os.urandom(320000)

    def send(data):
        return local(lab.home / "upload.sock", upload(data))

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(send, [body] * 2)
    assert a == b and a["filename"] == FILENAME
    saved = lab.files / "uploads" / FILENAME
    assert saved.read_bytes() == body
    other = send(body[::-1])
    assert other["filename"] == FILENAME.replace(".pdf", " (2).pdf")
    saved.unlink()
    assert send(body[::-1]) == other
    assert not saved.exists()
    assert local(lab.home / "upload.sock", upload(b"", filename="empty"))["size"] == 0
    for damaged in [
        upload(body)[:-1],
        upload(body) + b"extra",
        upload(body, context="missing"),
        upload(body, filename="../traversal"),
        upload(body, sha256="b" * 64),
    ]:
        try:
            assert not local(lab.home / "upload.sock", damaged, False)
        except ConnectionError:
            pass
    headers = {"Content-Type": "application/octet-stream"}
    lab.transfers[0]["revision"] += 1
    assert not lab.request("files/upload", data=publication(body), headers=headers).ok
    lab.transfers[0]["revision"] -= 1
    assert not local(lab.socket, publication(body), False)
    assert not local(
        lab.socket, encode(dict(op="get", context="work", path="secrets")) + b"\n", False
    )
    assert not list((lab.files / ".gateway-uploads").glob("part-*"))
    assert not saved.exists()
    data = lab.files / "artifacts" / FILENAME
    data.write_bytes(body)
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(12)
        conn.connect(str(lab.home / "artifacts.sock"))
        with conn.makefile("rb") as stream:
            offer = json.loads(stream.readline())
            assert offer["size"] == len(body) and offer["path"] == FILENAME
            conn.sendall(b"get\n")
            assert stream.read(len(body)) == body
    print(
        "Concurrent upload, collision, lost ACK, corrupt/partial/stale rejection and artifact stream passed",
        flush=True,
    )


def renew(lab, seconds):
    started = time.monotonic()
    count = lab.idp.rotations
    with terminal(lab, "codex") as foreground, terminal(lab, "vibe") as warm:
        while time.monotonic() - started < seconds:
            time.sleep(min(5, seconds))
            interaction(foreground)
            assert "result" in lab.rpc("changes")
            assert len(lab.manager.streams) == 2
        interaction(warm)
        assert lab.idp.rotations > count and lab.idp.replays == 0
        print(
            "Two terminals still attached after",
            round(time.monotonic() - started),
            "seconds and",
            lab.idp.rotations - count,
            "rotations",
            flush=True,
        )


def command(lab):
    with lab.desktop(
        ["app", "--memory-only", lab.site, "--no-browser", "--cli", "status"], memory=False
    ) as app:
        lab.authorize(app)
        assert "live" in json.loads(app.stdout.read())
        assert app.wait(timeout=12) == 0
    assert not (lab.folder / "mrassistant-artifacts").exists()
    assert not (lab.folder / ".config/mrassistant/gateway/default.json").exists()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client", type=Path, required=True)
    parser.add_argument("--gateway", type=Path, required=True)
    parser.add_argument("--traefik", type=Path)
    parser.add_argument("--seconds", type=int, default=30)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as name:
        with Lab(
            Path(name),
            args.client,
            args.gateway,
            args.traefik,
            life=240 if args.seconds >= 600 else 12,
        ) as lab:
            try:
                contracts(lab)
                command(lab)
                with lab.desktop() as client:
                    assert client.stdout.readline()
                    parity(lab)
                    negative_ws(lab)
                    files(lab)
                    renew(lab, args.seconds)
                    access = lab.access
                    with socket.socket(socket.AF_UNIX) as conn:
                        conn.settimeout(4)
                        conn.connect(str(lab.home / "session.sock"))
                        conn.sendall(b"MRA1 " + ticket(lab).encode())
                        assert read_exact(conn, 3) == b"OK\n"
                        read_exact(conn, len(MARK))
                        access.write_text("disabled")
                        assert not conn.recv(32)
                        assert lab.request("capabilities").status_code == 403
                print("Revocation and sanitized logs passed,", lab.check_logs(), "requests")
            except BaseException:
                lab.check_logs()
                print(lab.log.read_text()[-1350:])
                raise


if __name__ == "__main__":
    main()
