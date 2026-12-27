"""Reconcile one writer per registered workspace and relay a fixed PTY over local Unix or authenticated gateway connections."""

from __future__ import annotations

import concurrent.futures
import contextlib
import fcntl
import os
import select
import socket
import socketserver
import ssl
import stat
import struct
import threading
import time
from pathlib import Path

from . import pod
from .common import (
    INFRA,
    Fault,
    LimitedThreads,
    Remote,
    decode,
    event,
    fields,
    new_id,
    require,
    tls,
    uid,
)
from .identity import workload_cert
from .kubernetes import Cluster

SIGNER = Path("/run/issuer")
CONFIG = Path("/run/policy/manager.json")
RELAY = Path("/relay")
PERMANENT = {
    "expired",
    "revoked",
    "sign_in_required",
    "renewal_uncertain",
    "conflict",
    "policy_changed",
    "version_unsupported",
    "quarantine",
    "stopped",
    "storage_limit",
}


def claim(record):
    return {k: uid(record[k]) for k in ("lease", "pod", "generation")}


class Manager:
    def __init__(self, cfg, cluster=None, remote=None, owner=None):
        self.cfg = pod.validate(cfg)
        self.cluster = cluster or Cluster(cfg)
        self.remote = remote or Remote(timeout=5)
        self.owner = owner or (
            lambda provider: Remote("owner-" + provider + ".mrassistant-auth.svc", timeout=4).post(
                "/v1/status", {}
            )
        )
        self.renewed = {}
        self.last_health = {}
        self.closing = set()
        self.error_since = {}
        self.audited = {}
        self.streams = {}
        self.lock = threading.Lock()
        self.pending = {}
        self.executor = concurrent.futures.ThreadPoolExecutor(max_workers=8)
        self.last_sync = 0
        self.observer = new_id()
        self.revision = 0
        self.registry = {}
        self.dynamic = cfg["version"] == 2
        require(not self.dynamic or not cfg["workspaces"], "invalid")
        self.last_owners = -100
        self.pressure = False

    def send(self, op, **args):
        return self.remote.post("/internal/manage", {"action": op, **args})

    def disconnect(self, lease, except_handle=None):
        with self.lock:
            current = self.streams.get(lease)
            if current and current[0] != except_handle:
                with contextlib.suppress(OSError):
                    current[1].shutdown(socket.SHUT_RDWR)

    def verify(self, record):
        self.send("verify", claim=claim(record), handle=record["handle"])
        self.cluster.current(record)

    def run(self):
        delay = 1
        while True:
            try:
                self.cycle()
                delay = 3
            except Exception:
                event("authority_unavailable")
                delay = min(10, delay + 2)
            time.sleep(delay)

    def receive_registry(self, reply, sessions):
        registry = fields(reply["registry"], ("complete", "revision", "count", "workspaces"))
        items = registry["workspaces"]
        require(
            registry["complete"] is True
            and type(items) is list
            and type(registry["revision"]) is int
            and registry["revision"] >= self.revision
            and registry["count"] == len(items)
            and len(items) <= 32,
            "unavailable",
        )
        proposed = {}
        providers = {}
        for entry in items:
            fields(
                entry,
                (
                    "workspace",
                    "generation",
                    "revision",
                    "providers",
                    "namespace",
                    "register",
                    "claims",
                ),
            )
            workspace = uid(entry["workspace"])
            require(
                workspace not in proposed
                and type(entry["register"]) is bool
                and type(entry["revision"]) is int
                and entry["revision"] > 0,
                "conflict",
            )
            uid(entry["namespace"])
            uid(entry["generation"])
            fields(entry["claims"], ("workspace", "codex-history", "vibe-history"))
            for ref in entry["claims"].values():
                fields(ref, ("uid", "volume"))
                uid(ref["uid"])
            if workspace in self.registry:
                before = self.registry[workspace]
                require(
                    before["namespace"] == entry["namespace"]
                    and entry["revision"] >= before["revision"],
                    "quarantine",
                )
                for name, old in before["claims"].items():
                    actual = entry["claims"][name]
                    require(
                        actual["uid"] == old["uid"]
                        and (not old["volume"] or old["volume"] == actual["volume"]),
                        "quarantine",
                    )
            proposed[workspace] = entry
            providers[workspace] = entry["providers"]
        require(sessions.keys() <= proposed.keys(), "unavailable")
        for key, row in sessions.items():
            if row["state"] == "draining":
                # Keep the original route just long enough for verified deletion.
                if row["provider"] not in providers[key]:
                    providers[key] = [*providers[key], row["provider"]]
            else:
                require(
                    row["generation"] == proposed[key]["generation"]
                    and row["provider"] in providers[key],
                    "conflict",
                )
        pod.validate(dict(self.cfg, workspaces=providers))
        self.registry = proposed
        self.cfg["workspaces"] = providers
        self.revision = registry["revision"]

    def provider_health(self):
        for provider in self.cfg["images"]:
            try:
                uid(self.owner(provider)["epoch"])
                status = "ready"
            except Exception as error:
                status = (
                    "sign_in_required"
                    if isinstance(error, Fault)
                    and error.reason in ("sign_in_required", "renewal_uncertain")
                    else "unavailable"
                )
            with contextlib.suppress(Exception):
                self.send("provider", provider=provider, status=status)

    def cycle(self):
        if self.dynamic:
            self.pressure = self.cluster.pressure()
            if time.monotonic() - self.last_owners > 45:
                self.executor.submit(self.provider_health)
                self.last_owners = time.monotonic()
        reply = self.send("sync", pressure=self.pressure)
        items = reply["sessions"]
        sessions = {uid(row["workspace"]): row for row in items}
        require(len(items) == len(sessions), "conflict")
        if self.dynamic:
            self.receive_registry(reply, sessions)
        else:
            require(sessions.keys() <= self.cfg["workspaces"].keys(), "conflict")
        self.last_sync = time.monotonic()
        for workspace in self.cfg["workspaces"]:
            row = sessions.get(workspace)
            # A sync response can predate an attach. A changed handle is
            # checked by the relay itself and by a verified takeover.
            if row and row["state"] == "draining":
                self.disconnect(row["lease"])
            if workspace in self.pending and not self.pending[workspace].done():
                continue
            if (
                row
                or self.registry.get(workspace, {}).get("register")
                or self.last_sync - self.audited.get(workspace, -60) > 45
            ):
                self.audited[workspace] = self.last_sync
                self.pending[workspace] = self.executor.submit(self.reconcile, workspace, row)

    def reconcile(self, workspace, row):
        try:
            self.advance(workspace, row)
            self.error_since.pop(workspace, None)
        except Exception as error:
            reason = error.reason if isinstance(error, Fault) else "unavailable"
            began = self.error_since.setdefault(workspace, time.monotonic())
            if (
                row
                and row["state"] != "draining"
                and (reason in PERMANENT or time.monotonic() - began > 20)
            ):
                try:
                    self.send(
                        "drain",
                        lease=row["lease"],
                        reason=reason if reason in PERMANENT else "unavailable",
                    )
                    self.disconnect(row["lease"])
                except Exception:
                    pass
            if time.monotonic() - began < 3:
                event("workspace_" + reason)

    def advance(self, workspace, row):
        items = self.cluster.pods(workspace)
        # One-pod quota and one active database lease. Never attach to or
        # overwrite an unknown pod. Operator reconciliation is mandatory.
        require(len(items) <= 1, "quarantine")
        current = items[0] if items else None
        if not row:
            require(not current, "quarantine")
            if self.dynamic:
                entry = self.registry[workspace]
                self.verify_storage(entry)
                if entry["register"]:
                    for provider in entry["providers"]:
                        self.cluster.dry_run(workspace, provider)
                    self.send(
                        "register",
                        workspace=workspace,
                        revision=entry["revision"],
                        namespace=entry["namespace"],
                    )
            return
        lease = uid(row["lease"])
        require(
            row["workspace"] == workspace and row["provider"] in self.cfg["workspaces"][workspace],
            "policy_changed",
        )
        if current:
            seen = pod.check(self.cfg, row, current)
        if row["state"] == "draining":
            self.disconnect(lease)
            if current is None:
                self.send("closed", lease=lease, pod=row["pod"])
                self.last_health.pop(lease, None)
                self.renewed.pop(lease, None)
                self.closing.discard(lease)
            elif not current["metadata"].get("deletionTimestamp"):
                self.cluster.remove(dict(row, pod=seen), current)
            return
        if current and (
            current["metadata"].get("deletionTimestamp")
            or current["status"]["phase"] in ("Succeeded", "Failed")
        ):
            raise Fault("stopped")
        if row["pod"] and not current:
            raise Fault("stopped")
        if self.dynamic:
            entry = self.registry[workspace]
            require(entry["generation"] == row["generation"], "revoked")
            self.verify_storage(entry)
        info = self.owner(row["provider"])
        epoch = uid(info["epoch"])
        require(not row["epoch"] or row["epoch"] == epoch, "sign_in_required")
        if not current:
            require(row["state"] == "starting" and not row["pod"], "revoked")
            # Failed replies are reconciled via the deterministic name.
            seen = self.cluster.create(row)
        if not row["pod"]:
            self.send("bind", lease=lease, pod=seen, epoch=epoch)
            row = dict(row, pod=seen, epoch=epoch)
        if not current or current["status"]["phase"] != "Running":
            if current and row["state"] == "starting":
                self.send("heartbeat", claim=claim(row), ready=False, epoch=epoch)
            return
        now = time.monotonic()
        if now - self.renewed.get(lease, -1000) > 480:
            self.send("heartbeat", claim=claim(row), ready=row["state"] == "running", epoch=epoch)
            csr = self.cluster.call(row, "csr").decode()
            cert = workload_cert(SIGNER, csr, claim(row))
            # The issuer key never leaves this process. Never honor a SAN in a CSR.
            result = self.cluster.call(
                row, "install", {"certificate": cert.decode(), "ca": (INFRA / "ca.pem").read_text()}
            )
            require(result.strip() == b"ok", "conflict")
            self.renewed[lease] = now
        running = row["state"] == "running"
        observation = None
        if not running or now - self.last_health.get(lease, -100) > 6 or row.get("reclaim"):
            status = decode(self.cluster.call(row, "status"))
            if "error" in status:
                raise Fault(status["error"] if status["error"] in PERMANENT else "unavailable")
            ready = status.get("ready") is True
            require(ready or not running, "stopped")
            observation = dict(observer=self.observer, sample=status.get("activity"))
            self.last_health[lease] = now
        else:
            ready = True
        self.send("heartbeat", claim=claim(row), epoch=epoch, ready=ready, observation=observation)
        if running and row.get("checkpoint") and lease not in self.closing:
            try:
                require(self.cluster.call(row, "checkpoint").strip() == b"ok", "unavailable")
                self.closing.add(lease)
            except Exception:
                event("closing_checkpoint_unavailable")
                return
        if running and row.get("reclaim"):
            try:
                status = decode(self.cluster.call(row, "status"))
                require(status.get("ready") is True and status.get("activity"), "unavailable")
                # A pressure event can clear while the closing checkpoint is running.
                self.send(
                    "reclaim",
                    claim=claim(row),
                    key=uid(row["reclaim"]),
                    pressure=self.dynamic and self.cluster.pressure(),
                    observation=dict(observer=self.observer, sample=status["activity"]),
                )
            finally:
                self.closing.discard(lease)
        elif not row.get("checkpoint"):
            self.closing.discard(lease)

    def verify_storage(self, entry):
        for name, volume in self.cluster.storage(entry).items():
            self.send(
                "volume",
                workspace=entry["workspace"],
                revision=entry["revision"],
                evidence=dict(resource=name, identity=entry["claims"][name]["uid"], volume=volume),
            )


def exact(conn, size):
    data = bytearray()
    while len(data) < size:
        chunk = conn.recv(size - len(data))
        require(chunk, "unavailable")
        data.extend(chunk)
    return bytes(data)


def inputs(conn, stream, done):
    try:
        while not done.is_set():
            if isinstance(conn, ssl.SSLSocket) and conn.pending():
                readable = True
            else:
                readable, _, _ = select.select([conn], [], [], 1)
            if not readable:
                continue
            header = exact(conn, 5)
            kind, size = struct.unpack("!cI", header)
            require((kind == b"R" and size == 4) or (kind == b"I" and 1 <= size <= 16384))
            raw = exact(conn, size)
            if kind == b"R":
                rows, cols = struct.unpack("!HH", raw)
                require(1 <= rows <= 1024 and 1 <= cols <= 4096)
            stream.send_binary(b"\x00" + header + raw)
    except Exception:
        pass
    finally:
        done.set()


class Terminal(socketserver.BaseRequestHandler):
    def handle(self):
        manager = self.server.manager
        client = self.request
        client.settimeout(4)
        opened = False
        record = None
        try:
            if isinstance(self.server, GatewayRelay):
                require(isinstance(client, ssl.SSLSocket), "denied")
                client.do_handshake()
                require(client.getpeercert(binary_form=True) in self.server.pins, "denied")
            elif hasattr(socket, "SO_PEERCRED"):
                _, user, _ = struct.unpack(
                    "3i", client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                )
                require(user == 1004, "denied")
            hello = exact(client, 41)
            require(hello[:5] == b"MRA1 ")
            record = manager.send("ticket", ticket=uid(hello[5:].decode()))
            lease = record["lease"]
            manager.verify(record)
            manager.disconnect(lease)
            with manager.lock:
                manager.streams[lease] = (record["handle"], client)
            with manager.cluster.connect(record, "attach") as stream:
                manager.verify(record)
                client.sendall(b"OK\n")
                opened = True
                self.relay(manager, record, stream, client)
        except Exception:
            if not opened:
                with contextlib.suppress(OSError):
                    client.sendall(b"NO\n")
        finally:
            if record:
                with manager.lock:
                    if manager.streams.get(lease) == (record["handle"], client):
                        del manager.streams[lease]
                with contextlib.suppress(Exception):
                    manager.send("detach", lease=lease, handle=record["handle"])

    @staticmethod
    def relay(manager, record, stream, client):
        import websocket

        done = threading.Event()
        input_thread = threading.Thread(target=inputs, args=(client, stream, done), daemon=True)
        input_thread.start()
        deadline = time.monotonic() + 3
        stream.settimeout(1)
        try:
            while not done.is_set():
                if time.monotonic() >= deadline:
                    manager.verify(record)
                    deadline = time.monotonic() + 3
                try:
                    data = stream.recv()
                except websocket.WebSocketTimeoutException:
                    continue
                require(isinstance(data, bytes) and data and len(data) <= 2**20, "unavailable")
                if data[0] == 3:
                    break
                require(data[0] in (1, 2))
                if data[0] == 1:
                    client.sendall(data[1:])
        finally:
            done.set()
            with contextlib.suppress(OSError):
                client.shutdown(socket.SHUT_RDWR)
            input_thread.join(2)


class Relay(LimitedThreads, socketserver.ThreadingUnixStreamServer):
    def __init__(self, path, manager):
        self.manager = manager
        self.capacity = threading.BoundedSemaphore(12)
        super().__init__(str(path), Terminal)


class GatewayRelay(LimitedThreads, socketserver.ThreadingTCPServer):
    """Client CA validation plus an exact leaf pin, independent of workspace TLS."""
    allow_reuse_address = True

    def __init__(self, path, manager, address=("0.0.0.0", 9443)):
        self.manager = manager
        self.context = tls(path, server=True)
        self.capacity = threading.BoundedSemaphore(12)
        end = "-----END CERTIFICATE-----"
        self.pins = {
            ssl.PEM_cert_to_DER_cert(item.strip() + "\n" + end)
            for item in (path / "gateway.pem").read_text().split(end)
            if item.strip()
        }
        require(self.pins)
        super().__init__(address, Terminal)

    def get_request(self):
        sock, addr = super().get_request()
        return self.context.wrap_socket(sock, server_side=True, do_handshake_on_connect=False), addr


def serve():
    cfg = pod.validate(decode(CONFIG.read_bytes()))
    manager = Manager(cfg)
    # Exclusive even if an operator starts a second manager on the same node.
    with (RELAY / "manager.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = RELAY / "terminal.sock"
        if path.exists() or path.is_symlink():
            require(stat.S_ISSOCK(path.lstat().st_mode))
            path.unlink()
        with contextlib.ExitStack() as stack:
            server = stack.enter_context(Relay(path, manager))
            if identity := os.environ.get("MRASSISTANT_GATEWAY_TLS"):
                relay = stack.enter_context(GatewayRelay(Path(identity), manager))
                threading.Thread(target=relay.serve_forever, daemon=True).start()
            os.chmod(path, 0o600)
            threading.Thread(target=manager.run, daemon=True).start()
            server.serve_forever()
