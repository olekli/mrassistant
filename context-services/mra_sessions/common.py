"""Small bounded RPC transport. All public errors come from a closed vocabulary."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import socket
import ssl
import tempfile
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FRAME = 16 * 1024 * 1024
FILE_LIMIT = 10 * 1024 * 1024
IDENTITY = Path("/run/session")
INFRA = Path("/run/service")
COORDINATOR = "context-coordinator.mrassistant-state.svc"
PROVIDERS = ("codex", "vibe")
ERRORS = {
    "invalid": 400,
    "denied": 403,
    "revoked": 403,
    "not_found": 404,
    "busy": 429,
    "conflict": 409,
    "unavailable": 503,
    "sign_in_required": 403,
    "renewal_uncertain": 503,
    "quarantine": 403,
    "storage_limit": 409,
    "policy_changed": 403,
    "expired": 403,
    "stopped": 403,
    "version_unsupported": 409,
    "rejected": 403,
    "too_large": 413,
}


class Fault(Exception):
    def __init__(self, reason="invalid"):
        self.reason = reason if reason in ERRORS else "unavailable"
        super().__init__(self.reason)


def require(ok, reason="invalid"):
    if not ok:
        raise Fault(reason)


def uid(value):
    require(type(value) is str and len(value) == 36)
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        raise Fault() from None
    require(parsed.int and str(parsed) == value)
    return value


def new_id():
    return str(uuid.uuid4())


def fields(value, required, optional=()):
    require(
        isinstance(value, dict) and set(required) <= value.keys() <= set(required) | set(optional)
    )
    return value


def encode(value):
    return json.dumps(value, separators=(",", ":"), allow_nan=False, sort_keys=True).encode()


def decode(raw):
    def unique(pairs):
        data = dict(pairs)
        require(len(data) == len(pairs))
        return data

    try:
        return json.loads(
            raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=lambda _: require(False)
        )
    except (ValueError, RecursionError):
        raise Fault() from None


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def sync_directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic(path, data):
    """Durably replace a private file. The parent must be controlled by the process."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as fp:
        tmp = Path(fp.name)
        try:
            fp.write(data)
            fp.flush()
            os.fsync(fp.fileno())
            os.replace(tmp, path)
            sync_directory(path.parent)
        finally:
            tmp.unlink(missing_ok=True)


def event(kind, **labels):
    # No free-form data, URLs, exception messages, identities or file names in logs.
    if not re.fullmatch(r"[a-z_]{1,48}", kind):
        return
    safe = {
        k: v
        for k, v in labels.items()
        if k in {"milliseconds", "count", "ready", "status"} and type(v) in (int, bool)
    }
    print(encode({"event": kind, **safe}).decode(), flush=True)


def tls(path, server=False):
    mode = ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT
    context = ssl.SSLContext(mode)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_verify_locations(cafile=str(path / ("clients.pem" if server else "ca.pem")))
    prefix = "server" if server else "client"
    context.load_cert_chain(str(path / (prefix + ".pem")), str(path / (prefix + ".key")))
    if server:
        context.num_tickets = 0
    return context


class Remote:
    def __init__(self, host=COORDINATOR, identity=INFRA, port=8443, timeout=10):
        self.host = host
        self.identity = identity
        self.port = port
        self.timeout = timeout

    def post(self, path, payload, headers=None, raw=False):
        data = encode(payload)
        require(len(data) <= FRAME, "too_large")
        # Reload client cert at each call for in-place renewal.
        conn = http.client.HTTPSConnection(
            self.host, self.port, context=tls(self.identity), timeout=self.timeout
        )
        try:
            conn.request(
                "POST",
                path,
                data,
                {
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    **(headers or {}),
                },
            )
            response = conn.getresponse()
            body = response.read(FRAME + 1)
            require(len(body) <= FRAME, "too_large")
            if response.status == 202:
                return None
            value = decode(body)
            if response.status != 200:
                raise Fault(value.get("failure", "unavailable"))
            return body if raw else value
        except (OSError, http.client.HTTPException):
            raise Fault("unavailable") from None
        finally:
            conn.close()


def local_rpc(path, payload, timeout=10):
    data = encode(payload) + b"\n"
    require(len(data) <= FRAME, "too_large")
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(timeout)
        conn.connect(str(path))
        conn.sendall(data)
        with conn.makefile("rb") as fp:
            reply = fp.readline(FRAME + 1)
        require(reply.endswith(b"\n") and len(reply) <= FRAME, "unavailable")
        return decode(reply)


class LimitedThreads:
    """Bound live, stalled and unverified connections, including TLS handshakes."""

    daemon_threads = True
    request_queue_size = 24

    def process_request(self, request, address):
        if not self.capacity.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except Exception:
            self.capacity.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.capacity.release()

    def handle_error(self, request, client_address):
        event("transport_error")


class API(LimitedThreads, ThreadingHTTPServer):
    def __init__(self, address, identity, handler, limit=FRAME, parallel=16):
        self.capacity = threading.BoundedSemaphore(parallel)
        self.handler = handler
        self.limit = limit
        self.context = tls(identity, server=True)
        super().__init__(address, Handler)

    def get_request(self):
        sock, addr = super().get_request()
        sock.settimeout(12)
        return self.context.wrap_socket(sock, server_side=True, do_handshake_on_connect=False), addr


class Handler(BaseHTTPRequestHandler):
    server_version = "context"
    sys_version = ""

    def log_message(self, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        self.respond(400, {"failure": "invalid"})

    def respond(self, status, result):
        data = encode(result) if result is not None else b""
        if len(data) > FRAME:
            status, data = 413, encode({"failure": "too_large"})
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        from .identity import peer

        self.close_connection = True
        try:
            identity = peer(self.connection.getpeercert())
            h = self.headers
            require(
                "Origin" not in h
                and "Transfer-Encoding" not in h
                and "Content-Encoding" not in h
                and "Expect" not in h
                and len(h.get_all("Content-Length", [])) == 1
                and len(h.get_all("Content-Type", [])) == 1
                and h.get_content_type() == "application/json"
            )
            require(re.fullmatch(r"[0-9]{1,8}", h["Content-Length"]))
            length = int(h["Content-Length"])
            require(0 < length <= self.server.limit, "too_large")
            data = self.rfile.read(length)
            require(len(data) == length)
            result = self.server.handler(identity, self.path, decode(data), h)
            self.respond(200 if result is not None else 202, result)
        except Fault as problem:
            self.respond(ERRORS[problem.reason], {"failure": problem.reason})
        except (TimeoutError, BrokenPipeError, ConnectionResetError, ssl.SSLError):
            return
        except Exception:
            event("service_unavailable")
            self.respond(503, {"failure": "unavailable"})
