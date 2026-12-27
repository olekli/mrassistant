"""Exercise Codex managed refresh against a loopback-only fake identity provider.

Run in a disposable, unprivileged network-isolated container as a non-root user.
Only synthetic data in temporary homes. No prompts, API calls or real logins.
"""

import base64
import concurrent.futures
import contextlib
import datetime
import http.server
import json
import os
import pathlib
import select
import subprocess
import tempfile
import threading


def fake_tokens(label):
    claims = {
        "email": "nobody@example.invalid",
        "synthetic": label,
        "https://api.openai.com/auth": {
            "chatgpt_account_id": "test-account",
            "chatgpt_plan_type": "plus",
            "chatgpt_user_id": "test-user",
        },
    }
    encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return {
        "id_token": "fixture." + encoded + ".fixture",
        "access_token": "fixture." + encoded + ".fixture",
        "refresh_token": "fake-refresh-" + label,
    }


class MockLogin(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.endswith("/wham/accounts/check"):
            self.reply(
                200,
                {
                    "accounts": [
                        {
                            "id": "test-account",
                            "workspace_backend_origin": "https://chatgpt.com",
                            "account_routing_override": "NO_CONSTRAINT",
                        }
                    ]
                },
            )
        else:
            self.reply(200, {})

    def do_POST(self):
        if self.path == "/v1/responses":
            return respond_model(self)
        if self.path != "/oauth/token":
            return self.reply(404, {})
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert data["grant_type"] == "refresh_token"
        token = data["refresh_token"]
        assert token.startswith("fake-refresh-")
        gate = self.server.barrier
        if gate:
            try:
                gate.wait(timeout=4)
            except threading.BrokenBarrierError:
                self.server.broken = True
        with self.server.lock:
            self.server.exchanges += 1
            if token in self.server.spent:
                self.server.reused += 1
                return self.reply(401, {"error": {"code": "refresh_token_reused"}})
            self.server.spent.add(token)
            result = fake_tokens("rotated-" + str(self.server.exchanges))
        self.reply(200, result)


def seed(root, label):
    home = root / ".codex"
    home.mkdir(mode=0o700, parents=True)
    file = home / "auth.json"
    assert not file.exists()
    file.write_text(
        json.dumps(
            {
                "auth_mode": "chatgpt",
                "tokens": {**fake_tokens(label), "account_id": "test-account"},
                "last_refresh": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }
        )
    )
    file.chmod(0o600)
    return file


@contextlib.contextmanager
def app(file, url, refresh=None):
    root = file.parent.parent
    env = {
        "HOME": str(root),
        "CODEX_HOME": str(file.parent),
        "PATH": os.environ["PATH"],
        "CODEX_REFRESH_TOKEN_URL_OVERRIDE": url + "/oauth/token",
        "NO_PROXY": "127.0.0.1,localhost",
        "HTTP_PROXY": "http://127.0.0.1:1",
        "HTTPS_PROXY": "http://127.0.0.1:1",
        "RUST_LOG": "error",
    }
    options = [
        "-c",
        "analytics.enabled=false",
        "-c",
        'cli_auth_credentials_store="file"',
        "-c",
        "features.apps=false",
        "-c",
        "features.shell_tool=false",
        "-c",
        'chatgpt_base_url="' + url + '/backend-api"',
        "-c",
        'openai_base_url="' + url + '/v1"',
        "-c",
        'model_provider="offline"',
        "-c",
        'model_providers.offline={name="offline",base_url="'
        + url
        + '/v1",wire_api="responses",requires_openai_auth=true,supports_websockets=false}',
    ]
    process = subprocess.Popen(
        ["codex", "app-server", "--listen", "stdio://", *options],
        cwd=root,
        env=env,
        stdout=subprocess.PIPE,
        stdin=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    )
    serial = 0

    def send(data):
        process.stdin.write(json.dumps(data).encode() + b"\n")

    def receive():
        if not select.select([process.stdout], [], [], 13)[0]:
            raise TimeoutError("app-server")
        line = process.stdout.readline()
        if not line:
            raise RuntimeError("app-server closed during request")
        result = json.loads(line)
        if "id" in result and "method" in result:
            assert refresh
            send({"id": result["id"], "result": refresh(result)})
        return result

    def rpc(method, params):
        nonlocal serial
        serial += 1
        send({"method": method, "params": params, "id": serial})
        while True:
            result = receive()
            if "method" not in result and result.get("id") == serial:
                if "error" in result:
                    raise RuntimeError(f"{method} returned RPC error {result['error']['code']}")
                return result["result"]

    def read(refresh):
        result = rpc("account/read", {"refreshToken": refresh})
        return (result.get("account") or {}).get("type") == "chatgpt"

    try:
        rpc(
            "initialize",
            {
                "clientInfo": {"name": "offline_test", "version": "1"},
                "capabilities": {"experimentalApi": True},
            },
        )
        send({"method": "initialized"})
        if refresh:
            yield rpc, receive
        else:
            assert read(False), "fake login was not loaded"
            yield read
    finally:
        process.stdin.close()
        try:
            process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)
        process.stdout.close()


def run(server):
    url = "http://127.0.0.1:" + str(server.server_port)
    mounted = pathlib.Path("/home/node/.codex/auth.json")
    if os.environ.get("TEST_PROJECTED") == "yes":
        assert json.loads(mounted.read_text())["tokens"] == {
            **fake_tokens("mounted"),
            "account_id": "test-account",
        }
        server.exchanges = server.reused = 0
        server.spent = set()
        server.barrier = None
        for expected in [0, 1]:
            with app(mounted, url) as fresh:
                fresh(True)
            assert server.reused == expected and server.exchanges == expected + 1
            assert (
                json.loads(mounted.read_text())["tokens"]["refresh_token"] == "fake-refresh-mounted"
            )
        print(
            "The read-only projection lost the rotation. The next refresh was rejected.", flush=True
        )
    for scenario in ("separate-logins", "copied-login", "shared-home"):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            a = seed(root / "a", scenario)
            if scenario == "shared-home":
                b = a
            else:
                b = seed(root / "b", "distinct" if scenario == "separate-logins" else scenario)
            server.exchanges = server.reused = 0
            server.spent = set()
            server.barrier = None
            server.broken = False
            with app(a, url) as left, app(b, url) as right:
                assert server.exchanges == 0
                server.barrier = threading.Barrier(2)
                with concurrent.futures.ThreadPoolExecutor(2) as pool:
                    results = list(pool.map(lambda client: client(True), [left, right]))
                server.barrier = None
            distinct = len(set((a, b)))
            rotated = sum(
                json.loads(p.read_text())["tokens"]["refresh_token"].startswith(
                    "fake-refresh-rotated-"
                )
                for p in set((a, b))
            )
            print(
                scenario,
                "requests",
                server.exchanges,
                "reused",
                server.reused,
                "overlap",
                not server.broken,
                "accounts",
                sum(results),
                "new files",
                rotated,
                "of",
                distinct,
                flush=True,
            )
            assert server.exchanges == 2 and not server.broken
            if scenario == "separate-logins":
                assert server.reused == 0 and rotated == 2 and all(results)
                with app(a, url) as first, app(b, url) as second:
                    assert first(True) and second(True)
                assert server.exchanges == 4 and not server.reused
                print("restart with previously rotated credentials passed", flush=True)
            else:
                assert server.reused == 1 and rotated == 1

    externally_managed(server, url)


# The host knows which synthetic response it gave the login owner.
# This models the app-server protocol, without implementing a live token service.
def token_result(label):
    return {
        "accessToken": fake_tokens(label)["access_token"],
        "chatgptAccountId": "test-account",
        "chatgptPlanType": "plus",
    }


def respond_model(handler):
    """Expire both contexts' first access token, then accept the replacement."""
    server = handler.server
    request = handler.rfile.read(int(handler.headers["Content-Length"]))
    assert b"fake-refresh-" not in request
    if handler.headers.get("Authorization") == "Bearer " + fake_tokens("owner")["access_token"]:
        with server.lock:
            server.unauthorized += 1
        handler.reply(401, {"error": {"message": "unauthorized"}})
        return
    assert (
        handler.headers.get("Authorization") == "Bearer " + fake_tokens("rotated-1")["access_token"]
    )
    with server.lock:
        server.accepted += 1
    item = {
        "type": "message",
        "id": "msg",
        "role": "assistant",
        "content": [{"type": "output_text", "text": "ok"}],
    }
    events = [
        {"type": "response.created", "response": {"id": "fixture"}},
        {"type": "response.output_item.done", "item": item},
        {
            "type": "response.completed",
            "response": {
                "id": "fixture",
                "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
            },
        },
    ]
    raw = "".join("data: " + json.dumps(event) + "\n\n" for event in events).encode()
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    handler.wfile.write(raw)


def externally_managed(server, url):
    """Simulate an application supplying short-lived credentials for one account."""
    server.exchanges = server.reused = server.unauthorized = server.accepted = 0
    server.spent = set()
    server.barrier = None
    lock = threading.Lock()
    pending = threading.Barrier(2)
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        with app(seed(root / "managed", "owner"), url) as owner:

            def refresh(message):
                assert message["method"] == "account/chatgptAuthTokens/refresh"
                assert message["params"] == {
                    "reason": "unauthorized",
                    "previousAccountId": "test-account",
                }
                pending.wait(timeout=6)
                with lock:
                    if server.exchanges == 0:
                        assert owner(True)
                    assert server.exchanges == 1
                    return token_result("rotated-1")

            def use_context(label):
                home = root / label / ".codex"
                home.mkdir(parents=True, mode=0o700)
                with app(home / "auth.json", url, refresh) as (rpc, receive):
                    assert rpc("account/read", {"refreshToken": False})["account"] is None
                    assert (
                        rpc(
                            "account/login/start",
                            {"type": "chatgptAuthTokens", **token_result("owner")},
                        )["type"]
                        == "chatgptAuthTokens"
                    )
                    thread = rpc(
                        "thread/start",
                        {
                            "model": "gpt-6.2-sol",
                            "cwd": str(home.parent),
                            "ephemeral": True,
                            "environments": [],
                        },
                    )
                    rpc(
                        "turn/start",
                        {
                            "threadId": thread["thread"]["id"],
                            "input": [{"type": "text", "text": "synthetic authentication check"}],
                        },
                    )
                    while True:
                        msg = receive()
                        if msg.get("method") == "turn/completed":
                            assert msg["params"]["turn"]["status"] == "completed", str(
                                msg.get("params", {})
                            )[:250]
                            break
                assert not (home / "auth.json").exists()
                with app(home / "auth.json", url, refresh) as (rpc, _):
                    assert rpc("account/read", {"refreshToken": False})["account"] is None
                    assert (
                        rpc(
                            "account/login/start",
                            {"type": "chatgptAuthTokens", **token_result("rotated-1")},
                        )["type"]
                        == "chatgptAuthTokens"
                    )
                    assert (
                        rpc("account/read", {"refreshToken": False})["account"]["type"] == "chatgpt"
                    )
                assert not (home / "auth.json").exists()

            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                list(pool.map(use_context, ["alpha", "beta"]))
            assert server.unauthorized == 2 and server.accepted == 2
            assert server.exchanges == 1 and server.reused == 0
            print(
                "Two 401 responses, two callbacks, one managed rotation, both retries accepted. After restart both needed provisioning again."
            )


if __name__ == "__main__":
    if (
        __name__ != "__main__"
        or not __debug__
        or os.environ.get("MRA_DISPOSABLE_PROBE") != "yes"
        or os.environ.get("HOME") != "/home/node"
        or os.getcwd() != "/work"
        or os.geteuid() == 0
    ):
        raise SystemExit("Run this only in the disposable cluster.py fixture.")
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockLogin) as server:
        server.lock = threading.Lock()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            run(server)
        finally:
            server.shutdown()
            thread.join()
