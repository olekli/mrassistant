"""Disposable HTTPS issuer, reader and provider fixtures for the real Rust transports."""

import base64
import contextlib
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import secrets
import socket
import socketserver
import ssl
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit
import uuid

import requests
import yaml
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / "examples/gateway"),
    str(ROOT / "context-services"),
    str(ROOT / "examples/pilot"),
]
from mra_sessions.manager import GatewayRelay
from pki import generate, authority
import gateway_cluster as cluster

IP = "127.0.0.1"
APP = "mrassistant-desktop"
OWNER = "34dffc7b-e07c-49df-9570-8d328dc5de97"
BINDING = "ab" * 32
CONTEXT = "work"
WORKSPACE = "7334412d-3ef2-4f81-8b78-438ba9761932"
MARK = "private-screen-4dc76553"
FILENAME = "secret-892fd1fe.pdf"
STRACE = "private-login-f86967f8"


def encode(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()


def b64(value):
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def uuid4():
    return str(uuid.uuid4())


def port():
    with socket.socket() as sock:
        sock.bind((IP, 0))
        return sock.getsockname()[1]


def wait(probe, seconds=12):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        try:
            if result := probe():
                return result
        except (FileNotFoundError, ConnectionError, requests.RequestException, OSError):
            pass
        time.sleep(0.06)
    raise RuntimeError("Timed out waiting for fixture readiness")


def serve(stack, server):
    server.daemon_threads = True
    stack.enter_context(server)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    stack.callback(server.shutdown)
    return server


def launch(stack, log, command, **kwargs):
    out = stack.enter_context(log.open("ab"))
    proc = subprocess.Popen(command, stdout=out, stderr=out, stdin=subprocess.DEVNULL, **kwargs)

    def stop():
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    stack.callback(stop)
    return proc


def local(path, data, reply=True):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(10)
        conn.connect(str(path))
        conn.sendall(data)
        conn.shutdown(socket.SHUT_WR)
        with conn.makefile("rb") as fp:
            raw = fp.readline(16 * 1024 * 1024)
        if not reply:
            return raw
        return json.loads(raw)


class Issuer:
    def __init__(self, base, life):
        self.base = base
        self.life = life
        self.kid = "test-key"
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.refresh = set()
        self.pending = {}
        self.rotations = 0
        self.fetches = 0
        self.previous = {}
        self.unavailable = False
        self.replays = 0
        self.authorized = []
        self.tokens = []
        self.grant = True
        self.deny_refresh = False
        self.lose_rotation = False
        # Pause after consuming the old credential, before sending the new one.
        self.release_rotation = threading.Event()
        self.release_rotation.set()

    def sign(self, header=None, **claims):
        now = int(time.time())
        fields = dict(
            client_id=APP,
            sub=OWNER,
            iss=self.base,
            aud=["mrassistant"] if self.grant else [],
            exp=now + self.life,
            iat=now,
            nbf=now,
            jti=uuid4(),
            scp=["user", "offline_access"],
        )
        fields.update(claims)
        head = dict(alg="RS256", typ="JWT", kid=self.kid)
        head.update(header or {})
        data = (b64(encode(head)) + "." + b64(encode(fields))).encode()
        sig = self.key.sign(data, padding.PKCS1v15(), hashes.SHA256())
        token = data.decode() + "." + b64(sig)
        self.tokens.append(token)
        return token


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, data, code=200):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encode(data))))
        self.end_headers()
        self.wfile.write(encode(data))

    def do_GET(self):
        identity = self.server.identity
        base = identity.base
        if self.path == "/.well-known/openid-configuration":
            self.send(
                dict(
                    issuer=base,
                    jwks_uri=base + "/keys",
                    authorization_endpoint=base + "/authorize",
                    token_endpoint=base + "/token",
                    revocation_endpoint=base + "/revoke",
                    code_challenge_methods_supported=["S256"],
                )
            )
        elif self.path == "/keys":
            identity.fetches += 1
            if identity.unavailable:
                self.send({}, 503)
                return
            keys = {identity.kid: identity.key, **identity.previous}
            self.send(
                dict(
                    keys=[
                        dict(
                            kty="RSA",
                            alg="RS256",
                            kid=kid,
                            use="sig",
                            n=b64(key.public_key().public_numbers().n.to_bytes(256, "big")),
                            e="AQAB",
                        )
                        for kid, key in keys.items()
                    ]
                )
            )
        else:
            self.send({}, 404)

    def do_POST(self):
        identity = self.server.identity
        fields = {
            k: v[0]
            for k, v in parse_qs(
                self.rfile.read(int(self.headers["Content-Length"])).decode()
            ).items()
        }
        assert fields["client_id"] == APP and not self.headers.get("Authorization")
        if self.path == "/revoke":
            identity.refresh.discard(fields["token"])
            return self.send({})
        assert self.path == "/token"
        if fields["grant_type"] == "authorization_code":
            challenge, uri = identity.pending.pop(fields["code"])
            assert uri == fields["redirect_uri"] and challenge == b64(
                hashlib.sha256(fields["code_verifier"].encode()).digest()
            )
        else:
            assert fields["grant_type"] == "refresh_token"
            if fields["refresh_token"] not in identity.refresh or identity.deny_refresh:
                identity.replays += 1
                return self.send({"error": "invalid_grant"}, 400)
            identity.refresh.remove(fields["refresh_token"])
            identity.rotations += 1
        rotated = STRACE + secrets.token_urlsafe(24)
        identity.refresh.add(rotated)
        if fields["grant_type"] == "refresh_token" and (
            identity.lose_rotation or not identity.release_rotation.wait(timeout=12)
        ):
            self.close_connection = True
            return
        self.send(
            dict(
                access_token=identity.sign(),
                refresh_token=rotated,
                token_type="bearer",
                expires_in=identity.life,
            )
        )


class Reader(socketserver.StreamRequestHandler):
    def handle(self):
        lab = self.server.lab
        raw = self.rfile.readline(16 * 1024 * 1024)
        call = json.loads(raw)
        assert call["version"] == 7
        request = call["request"]
        op = request["op"]
        lab.calls.append(request)
        if op in getattr(lab, "timing_payloads", {}):
            self.wfile.write(lab.timing_payloads[op])
            return
        if op == "status":
            result = {
                "live": dict(
                    installation=lab.binding,
                    transfer_bindings=lab.transfers,
                    upload_contexts=["work"],
                    catalog_revision=[1, 1],
                )
            }
        elif op == "session_control":
            operation = request["operation"]
            if operation["op"] == "open":
                ticket = uuid4()
                lab.manager.tickets.add(ticket)
                result = {"ticket": ticket, "state": "running"}
            else:
                result = {"state": "closed"}
        elif op == "attachment_downloads":
            result = []
        elif op == "edit" and request["line"] == "drop":
            return
        elif op == "edit" and request["line"] == "error":
            self.wfile.write(encode(dict(version=7, error="revision changed " + MARK)) + b"\n")
            return
        else:
            result = {"op": op, "test": MARK}
        self.wfile.write(encode(dict(version=7, result=result)) + b"\n")


class Registry(socketserver.StreamRequestHandler):
    def handle(self):
        assert json.loads(self.rfile.readline()) == {"op": "transfers"}
        self.wfile.write(encode(self.server.lab.transfers) + b"\n")


class Cluster:
    """Fake Kubernetes exec. The mTLS manager itself is real."""

    @contextlib.contextmanager
    def connect(self, record, command):
        assert command == "attach"
        yield Shell()


class Shell:
    def __init__(self):
        self.output = queue.Queue()
        self.output.put(b"\1" + MARK.encode())

    def send_binary(self, data):
        assert data[:1] == b"\0"
        self.output.put(b"\1" + data[1:])

    def settimeout(self, seconds):
        self.timeout = seconds

    def recv(self):
        import websocket

        try:
            return self.output.get(timeout=self.timeout)
        except queue.Empty:
            raise websocket.WebSocketTimeoutException from None


class Manager:
    def __init__(self):
        self.tickets = set()
        self.lock = threading.Lock()
        self.streams = {}
        self.detaches = 0
        self.cluster = Cluster()

    def verify(self, record):
        assert record["lease"] and record["handle"]

    def disconnect(self, lease):
        assert lease

    def send(self, action, **data):
        if action == "ticket":
            self.tickets.remove(data["ticket"])
            return dict(lease=uuid4(), handle=uuid4())
        assert action == "detach"
        self.detaches += 1


def listener(path, port, pin="gateway.pem"):
    return dict(
        bind=f"{IP}:{port}",
        identity=dict(cert=str(path / "server.pem"), key=str(path / "server.key")),
        clients=dict(ca=str(path / "clients.pem"), pins=str(path / pin)),
    )


class Lab:
    def __init__(self, root, client, gateway, proxy=None, life=60, reader=None, binding=BINDING):
        self.root, self.client, self.gateway, self.proxy = root, str(client), str(gateway), proxy
        self.binding = binding
        self.calls = []
        self.reader = reader
        self.manager = Manager()
        self.transfers = [
            dict(context=CONTEXT, workspace=WORKSPACE, revision=3, ready=True, existing=True)
        ]
        self.stack = contextlib.ExitStack()
        self.log = root / "services.log"
        self.life = life
        self.reg = root / "registry.sock"
        self.session = requests.Session()
        self.session.trust_env = False
        self.pki = root / "certs"
        self.mail = root / "data"
        self.files = self.mail / "contexts/work/files"
        self.home = root / "app"
        self.folder = root / "local"
        self.socket = root / "files.sock"
        self.env = dict(
            os.environ,
            HOME=str(self.folder),
            SSL_CERT_FILE=str(self.pki / "edge-ca/ca.pem"),
            NO_PROXY="*",
            no_proxy="*",
        )
        for var in (
            "OPENAI_API_KEY",
            "MISTRAL_API_KEY",
            "MRASSISTANT_MAIL_ONLY",
            "MRASSISTANT_PROTOTYPE_DIR",
            "MRASSISTANT_PROTOTYPE_DATABASE_URL",
        ):
            self.env.pop(var, None)

    def __enter__(self):
        try:
            self.start()
            return self
        except BaseException:
            self.stack.close()
            if self.log.exists():
                print(self.log.read_text()[-800:])
            raise

    def __exit__(self, *exc):
        self.stack.close()

    def config(self, name, data):
        path = self.root / name
        path.write_text(json.dumps(data))
        return path

    def start(self):
        names = {n: IP for n in cluster.NAMES}
        if self.proxy:
            names["edge"] = cluster.NAMES["edge"]
        generate(self.pki, names)
        self.browser = self.pki / "edge"
        if self.proxy:
            self.browser = self.pki / "front"
            authority(self.pki / "public-ca", "Disposable HTTPS")(self.browser, "Local browser", IP)
            self.env["SSL_CERT_FILE"] = str(self.pki / "public-ca/ca.pem")
        self.session.verify = self.env["SSL_CERT_FILE"]
        self.folder.mkdir(mode=0o700)
        self.home.mkdir(mode=0o700)
        env = self.env
        a, b, c, d, e, f = self.ports = [port() for _ in range(6)]
        self.start_issuer(a)
        if self.reader is None:
            self.reader = self.root / "reader.sock"
            reader = socketserver.ThreadingUnixStreamServer(str(self.reader), Reader)
            reader.lab = self
            serve(self.stack, reader)
        registry = socketserver.ThreadingUnixStreamServer(str(self.reg), Registry)
        registry.lab = self
        serve(self.stack, registry)
        self.files.mkdir(parents=True, mode=0o700)
        self.files.parent.chmod(0o700)
        (self.files.parent / ".mrassistant-workspace").write_text(WORKSPACE)
        (self.files.parent / ".mrassistant-workspace").chmod(0o600)
        (self.files / "artifacts").mkdir(mode=0o700)
        self.start_files()
        self.relay = serve(self.stack, GatewayRelay(self.pki / "manager", self.manager, (IP, c)))
        for role, name, number, socket_path in (
            ("reader", "state", b, self.reader),
            ("files", "files", d, self.socket),
        ):
            cfg = self.config(
                name + ".json",
                dict(
                    role=role, socket=str(socket_path), listener=listener(self.pki / name, number)
                ),
            )
            launch(self.stack, self.log, [self.gateway, "bridge", cfg], env=env)
        self.site = f"https://{IP}:{f if self.proxy else e}"
        self.access = self.root / "owner"
        self.access.write_text(OWNER)
        edge = listener(self.pki / "edge", e, "proxy.pem")
        if not self.proxy:
            del edge["clients"]
        self.probe = port()
        self.cfg = self.config(
            "gateway.json",
            dict(
                probe_port=self.probe,
                origin=self.site,
                issuer=self.idp.base,
                jwks=self.jwks,
                owner=OWNER,
                access=str(self.access),
                listener=edge,
                client_id=APP,
                audience="mrassistant",
                identity=dict(
                    cert=str(self.pki / "gateway/client.pem"),
                    key=str(self.pki / "gateway/client.key"),
                ),
                ca=str(self.pki / "gateway/ca.pem"),
                installation=self.binding,
                **{
                    name: dict(host=IP, port=n)
                    for name, n in (("state", b), ("manager", c), ("files", d))
                },
            ),
        )
        self.gateway_process = launch(
            self.stack, self.log, [self.gateway, "serve", self.cfg], env=env
        )
        if self.proxy:
            self.start_proxy()
        wait(lambda: self.session.get(self.site + "/.well-known/mrassistant", timeout=1).ok)
        self.headers = {"X-Mra-Protocol": "1", "X-Mra-Installation": self.binding}

    def start_issuer(self, a, *, identity=None):
        self.idp = identity or Issuer(f"https://{IP}:{a}", self.life)
        self.issuer = issuer = ThreadingHTTPServer((IP, a), Provider)
        issuer.identity = self.idp
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(self.browser / "server.pem", self.browser / "server.key")
        issuer.socket = tls.wrap_socket(issuer.socket, server_side=True)
        serve(self.stack, issuer)
        self.jwks = self.idp.base + "/keys"

    def start_files(self):
        program = "__name__='mra_gateway_files'\n" + "\n".join(
            (ROOT / "src" / name).read_text()
            for name in (
                "transfer_registry.py",
                "file_transfer.py",
                "artifact_stream.py",
                "gateway_files.py",
            )
        )
        self.file_process = launch(
            self.stack,
            self.log,
            [sys.executable, "-IB", "-c", program, self.mail, self.socket],
            env=dict(self.env, MRASSISTANT_TRANSFER_SOCKET=str(self.reg)),
        )
        wait(self.socket.is_socket)

    def start_proxy(self, wrong_ca=False):
        a, b, c, d, e, f = self.ports
        tls = dict(
            certFile=str(self.browser / "server.pem"), keyFile=str(self.browser / "server.key")
        )
        config = cluster.route(
            dict(
                version=1,
                cohort="fixture",
                origin="https://" + IP,
                issuer="https://issuer.example.test",
                jwks="https://issuer.example.test/.well-known/jwks.json",
                issuer_ipv4="10.0.0.4",
                proxy_ipv4="10.0.0.5",
                service_ipv4="10.43.0.80",
                client_id=APP,
                audience="mrassistant",
                owner=OWNER,
                installation=BINDING,
                image="local/gateway@sha256:" + "a" * 64,
                manager_image="local/manager@sha256:" + "b" * 64,
            ),
            entrypoint="vpn",
            keys=self.pki / "proxy",
            backend_url=f"https://{IP}:{e}",
        )
        if wrong_ca:
            config["http"]["serversTransports"][cluster.APP]["rootCAs"] = [
                str(self.pki / "internal-ca/ca.pem")
            ]
        config["tls"] = dict(stores=dict(default=dict(defaultCertificate=tls)))
        file = self.root / "proxy.yaml"
        file.write_text(yaml.safe_dump(config))
        self.traefik = launch(
            self.stack,
            self.log,
            [
                self.proxy,
                "--global.checknewversion=false",
                "--global.sendanonymoususage=false",
                "--entrypoints.vpn.address=" + IP + ":" + str(f),
                "--entrypoints.vpn.transport.respondingtimeouts.idletimeout=600s",
                "--entrypoints.vpn.transport.respondingtimeouts.readtimeout=600s",
                "--entrypoints.vpn.transport.respondingtimeouts.writetimeout=600s",
                "--accesslog=true",
                "--serverstransport.insecureskipverify=true",
                "--providers.file.filename=" + str(file),
                "--log.level=ERROR",
            ],
            env=self.env,
        )

    def request(self, route, token=None, data=None, headers=None, method=None, **kwargs):
        head = dict(self.headers, Authorization="Bearer " + (token or self.idp.sign()))
        if data is not None:
            head["Content-Type"] = "application/json"
        head.update(headers or {})
        return self.session.request(
            method or ("POST" if data is not None else "GET"),
            self.site + "/api/v1/" + route,
            data=data,
            headers=head,
            allow_redirects=False,
            timeout=10,
            **kwargs,
        )

    def authorize(self, worker, negative=False):
        for _ in range(7):
            line = worker.stderr.readline().decode().strip()
            if not line:
                raise RuntimeError("Missing browser URL")
            if line.startswith("https://"):
                break
        assert line.startswith(self.idp.base + "/authorize?")
        args = {k: v[0] for k, v in parse_qs(urlsplit(line).query).items()}
        assert args["audience"] == "mrassistant" and args["client_id"] == APP
        assert args["code_challenge_method"] == "S256" and len(args["code_challenge"]) == 43
        assert args["scope"] == "user offline_access" and args["response_type"] == "code"
        callback = args["redirect_uri"]
        assert callback.startswith("http://127.0.0.1:") and callback.endswith(
            "/mrassistant/callback"
        )
        code = uuid4()
        self.idp.pending[code] = (args["code_challenge"], callback)
        params = dict(state=args["state"], code=code)
        assert (
            self.session.get(callback, params=dict(params, state="wrong"), timeout=3).status_code
            == 400
        )
        assert (
            self.session.get(
                callback, params=params, headers={"Host": "other.test"}, timeout=3
            ).status_code
            == 400
        )
        if negative:
            params = dict(state=args["state"], error="access_denied")
        assert self.session.get(callback, params=params, timeout=3).status_code == 200

    @contextlib.contextmanager
    def desktop(self, args=None, memory=True, home=None):
        command = [self.client, *(args or ["desktop-transport", "--home", home or self.home])]
        if memory:
            command.extend(["--memory-only", self.site, "--no-browser"])
        with subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
        ) as worker:
            try:
                if memory:
                    self.authorize(worker)
                yield worker
            finally:
                if not worker.stdin.closed:
                    worker.stdin.close()
                try:
                    worker.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    worker.kill()
                    worker.wait()

    def rpc(self, op, home=None, **args):
        return local(
            (home or self.home) / "state.sock",
            encode(dict(version=7, request=dict(op=op, **args))) + b"\n",
        )

    def check_logs(self):
        logs = self.log.read_text()
        assert all(value not in logs for value in (STRACE, FILENAME, OWNER, MARK, *self.idp.tokens))
        return logs.count("event=request")
