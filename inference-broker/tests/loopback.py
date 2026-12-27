"""Two verified, loopback-only TLS hops. Requires the rehearsal feature."""

import contextlib
import http.client
import json
import secrets
import socket
import ssl
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
POLICY = (ROOT / "deploy/policy.toml").read_text()


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def certificates(root):
    def openssl(*args):
        subprocess.run(["openssl", *args], cwd=root, check=True, stderr=subprocess.PIPE)

    openssl(
        "req",
        "-new",
        "-x509",
        "-nodes",
        "-newkey",
        "ec",
        "-pkeyopt",
        "ec_paramgen_curve:prime256v1",
        "-days",
        "1",
        "-subj",
        "/CN=test CA",
        "-keyout",
        "ca.key",
        "-out",
        "ca.crt",
    )
    openssl(
        "req",
        "-new",
        "-nodes",
        "-newkey",
        "ec",
        "-pkeyopt",
        "ec_paramgen_curve:prime256v1",
        "-subj",
        "/CN=localhost",
        "-keyout",
        "tls.key",
        "-out",
        "server.csr",
    )
    (root / "ext").write_text(
        "subjectAltName=IP:127.0.0.1\nextendedKeyUsage=serverAuth\n"
    )
    openssl(
        "x509",
        "-req",
        "-in",
        "server.csr",
        "-CA",
        "ca.crt",
        "-CAkey",
        "ca.key",
        "-CAcreateserial",
        "-out",
        "tls.crt",
        "-days",
        "1",
        "-extfile",
        "ext",
    )


def completion(body, result, **override):
    content = result if isinstance(result, str) else json.dumps(result)
    response = {
        "model": body["model"],
        "usage": {
            "prompt_tokens": 120,
            "completion_tokens": 9,
            "total_tokens": 129,
            "prompt_tokens_details": {"cached_tokens": 64},
        },
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "thinking",
                            "thinking": [{"type": "text", "text": "HIDDEN_THOUGHT"}],
                        },
                        {"type": "text", "text": content},
                    ],
                },
            }
        ],
    }
    return dict(response, **override)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        lab = self.server.lab
        assert self.path == "/v1/chat/completions"
        assert self.headers["Authorization"] == "Bearer " + lab.upstream
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert set(body) == {
            "model",
            "max_tokens",
            "messages",
            "reasoning_effort",
            "response_format",
        }
        assert [x["role"] for x in body["messages"]] == ["system", "user"]
        lab.calls.append(body)
        status, response = lab.answer(body)
        if status is None:
            self.close_connection = True
            return
        data = (
            response if isinstance(response, bytes) else json.dumps(response).encode()
        )
        with contextlib.suppress(OSError):
            self.send_response(status)
            if status == 429:
                self.send_header("Retry-After", "45")
            if status == 307:
                self.send_header("Location", "/v1/chat/completions")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)


class Lab:
    def __init__(self, path, binary):
        self.binary = str(Path(binary).resolve())
        self.root = path
        self.port = free_port()
        self.calls = []
        self.process = None
        self.ca = path / "ca.crt"
        self.key = path / "client"
        self.token, self.upstream = secrets.token_hex(32), secrets.token_hex(32)
        self.key.write_text(self.token)
        (path / "upstream").write_text(self.upstream)
        certificates(path)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.lab = self
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(path / "tls.crt", path / "tls.key")
        self.server.socket = ctx.wrap_socket(self.server.socket, server_side=True)
        self.policy = (
            POLICY.replace("/run/tls/", str(path) + "/")
            .replace("/run/provider/api-key", str(path / "upstream"))
            .replace("/run/clients/mrassistant", str(self.key))
            .replace("0.0.0.0:8443", f"127.0.0.1:{self.port}")
        )
        self.url = f"https://127.0.0.1:{self.port}"
        self.log = path / "server.log"

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        try:
            self.start()
            return self
        except BaseException:
            self.__exit__()
            raise

    def start(self, policy=None):
        self.stop()
        config = self.root / "policy.toml"
        config.write_text(policy or self.policy)
        with self.log.open("ab") as log:
            self.process = subprocess.Popen(
                [self.binary, config, "--rehearsal"],
                stdout=log,
                stderr=log,
                env={
                    "REHEARSAL_PORT": str(self.server.server_address[1]),
                    "REHEARSAL_CA": str(self.ca),
                    "HTTPS_PROXY": "http://127.0.0.1:1",
                },
            )
        for _ in range(150):
            if self.process.poll() is not None:
                raise RuntimeError("Broker startup failed")
            try:
                if self.http(path="/ready")[0] == 200:
                    return
            except OSError:
                time.sleep(0.02)
        raise TimeoutError("Broker startup")

    def http(self, body=None, *, path="/v1/infer", key=None):
        with contextlib.closing(
            http.client.HTTPSConnection(
                "127.0.0.1",
                self.port,
                context=ssl.create_default_context(cafile=self.ca),
                timeout=5,
            )
        ) as conn:
            conn.request(
                "GET" if body is None else "POST",
                path,
                None if body is None else json.dumps(body).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + (key or self.token),
                },
            )
            res = conn.getresponse()
            data = res.read()
            return res.status, json.loads(data) if data else None

    def stop(self, *, interrupt=False):
        if self.process and self.process.poll() is None:
            if interrupt:
                self.process.kill()
            else:
                self.process.terminate()
            self.process.wait(timeout=8)

    def __exit__(self, *_):
        self.stop()
        self.server.shutdown()
        self.server.server_close()
        log = self.log.read_text()
        assert all(
            m not in log
            for m in (
                self.token,
                self.upstream,
                "PRIVATE_CANARY",
                "provider secret",
                "HIDDEN_THOUGHT",
            )
        )
