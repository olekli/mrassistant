#!/usr/bin/env python3
"""Replay existing isolated pilot workflows with a real desktop, gateway and PostgreSQL state.

Only the reader socket changes. The model, mailbox, calendars and sender keep the
existing disposable local fixtures. There are no provider accounts or external sends.
"""

import argparse
import contextlib
from functools import partial
import hashlib
import importlib
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import uuid
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / p) for p in ("tests/gateway", "tests", "tests/context_sessions")]
from fixture import Lab, MARK, encode, local, wait
from exercise import read_exact, interaction
from prototype_live import read, serve
from prototype_drafts import request

SUITES = ["drafts", "settings", "fleet", "accounts", "email_me", "live"]


def installation(home):
    marker = uuid.UUID((home / ".prototype").read_text().strip())
    return hashlib.sha256(b"mrassistant/installation/v1\0" + marker.bytes).hexdigest()


def validate(lab, reader, cli):
    subprocess.run(
        [lab.gateway, "probe", "--port", str(lab.probe)], check=True, env=lab.env, timeout=14
    )
    for payload in [
        {"version": 6, "request": {"op": "list"}},
        {"version": 7, "request": {"op": "route", "message_id": "x"}},
        {
            "version": 7,
            "request": {"op": "session_control", "operation": {"op": "manager", "context": "x"}},
        },
        {"version": 7, "request": {"op": "status", "privileged": True}},
    ]:
        assert not local(reader, encode(payload) + b"\n", False)
    assert reader.stat().st_mode & 0o777 == 0o600
    for cmd in ["capabilities", "ignored-senders"]:
        assert read(cli, cmd) == read([*cli[:-1], lab.home], cmd)
    assert read(cli, "status")["live"]["installation"] == lab.binding


def fleet_relay(stack, lab, module):
    """Attach the real state-issued leases through WSS instead of consuming outer tickets directly."""
    original = module.coordinator.state
    import context_session

    attached = {}
    resumed = set()
    (lab.home / "gateway-reader").touch(mode=0o600)

    def manage(action, **args):
        reply = original(dict(op="manager", action=dict(action=action, **args)))
        assert "result" in reply, reply
        return reply["result"]

    lab.manager.send = manage

    def controller(payload):
        message = payload.get("action", {})
        if payload["op"] != "manager":
            return original(payload)
        if message["action"] == "ticket":
            sock = stack.enter_context(socket.socket(socket.AF_UNIX))
            sock.settimeout(10)
            sock.connect(str(lab.home / "session.sock"))
            sock.sendall(b"MRA1 " + message["ticket"].encode())
            assert read_exact(sock, 3 + len(MARK)) == b"OK\n" + MARK.encode()
            interaction(sock)
            (handle,) = set(handle for handle, _ in lab.manager.streams.values()).difference(
                attached
            )
            attached[handle] = sock
            # Both synthetic providers have one viewer in fleet.check. Drop
            # that viewer, then use the real desktop resume operation. The
            # second WSS attach must consume a fresh ticket for the same lease.
            for name in ("prints", "studio-class"):
                reader = context_session.Reader(lab.home, name)
                info = reader.request("inspect")
                if info.get("connection") != handle:
                    continue
                provider = info["provider"]
                if provider in resumed:
                    return dict(result=dict(handle=handle))
                resumed.add(provider)
                version = True, provider, "fixture"
                attached.pop(handle).close()
                wait(lambda: info["lease"] not in lab.manager.streams)
                with (
                    patch.object(context_session, "visibility", return_value=version),
                    patch.object(context_session, "show"),
                ):
                    fresh = context_session.reconnect(reader, info, version)
                assert isinstance(fresh, dict), fresh
                assert fresh["ticket"] != message["ticket"]
                assert fresh["lease"] == info["lease"]
                result = controller(
                    dict(op="manager", action=dict(action="ticket", ticket=fresh["ticket"]))
                )
                assert result["result"]["handle"] != handle
                assert reader.request("inspect")["lease"] == info["lease"]
                print("Verified same-lease WSS reconnect", provider, flush=True)
                return result
            raise AssertionError("Attached terminal missing in fixture")
        if message["action"] == "detach" and message["handle"] in attached:
            attached.pop(message["handle"]).close()
            wait(lambda: message["lease"] not in lab.manager.streams)
            # The relay consumes the disconnect. Check the same idempotent detach
            # as the original test after its socket has closed.
        return original(payload)

    stack.enter_context(patch.object(module.coordinator, "state", controller))


def through(module, opts):
    @contextlib.contextmanager
    def route(cli, db, *options):
        home = cli[-1]
        with tempfile.TemporaryDirectory() as name, contextlib.ExitStack() as stack:
            folder = Path(name)
            reader = folder / "reader.sock"
            binding = installation(home)
            service = stack.enter_context(
                serve(
                    cli, db, *options, "--gateway-socket", reader, "--gateway-installation", binding
                )
            )
            lab = stack.enter_context(
                Lab(
                    folder,
                    opts.client,
                    opts.gateway,
                    opts.traefik,
                    life=240,
                    reader=reader,
                    binding=binding,
                )
            )
            if module.__name__ == "fleet":
                fleet_relay(stack, lab, module)
            worker = stack.enter_context(lab.desktop())
            assert worker.stdout.readline(), worker.stderr.read()
            (lab.home / ".prototype").write_text(str(uuid.uuid4()))
            validate(lab, reader, cli)
            if module.__name__ == "fleet" and not getattr(opts, "tested_workspace", False):
                from desktop_pty import check

                check(lab)
                opts.tested_workspace = True

            def remote(original, req, version=7):
                # Dedicated old-client assertions deliberately stay on the original path.
                return request(lab.home if version == 7 else original, req, version=version)

            if hasattr(module, "request"):
                stack.enter_context(patch.object(module, "request", remote))
            if module.__name__ == "prototype_settings":
                stack.enter_context(
                    patch.object(module, "terminal", partial(module.terminal, ui_dir=lab.home))
                )
            if module.__name__ == "prototype_live":
                flags = module.flag_details
                stack.enter_context(patch.object(module, "flag_details", lambda _: flags(lab.home)))
            cli[-1] = lab.home
            try:
                yield service
                print("Verified HTTPS requests", lab.check_logs(), flush=True)
            finally:
                cli[-1] = home

    return route


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("client", "gateway", "traefik", "deployment-base"):
        parser.add_argument(
            "--" + name, type=lambda s: Path(s).resolve(), required=(name != "deployment-base")
        )
    parser.add_argument("suites", nargs="*", metavar="SUITE")
    opts = parser.parse_args()
    for suite in opts.suites or SUITES:
        assert suite in SUITES
        module = importlib.import_module("fleet" if suite == "fleet" else "prototype_" + suite)
        run = module.check if suite == "fleet" else module.rehearse
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(module, "serve", through(module, opts)),
        ):
            print("Testing real state over HTTPS", suite, flush=True)
            run(Path(folder), opts.client, opts.deployment_base)


if __name__ == "__main__":
    main()
