"""Run only with provider.sh. Real CLIs, local shell, fake subscription and model."""

import asyncio
import base64
import http.server
import json
import os
import runpy
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path("/opt/session")
KIND = os.environ.get("MRA_PROVIDER", "codex")
assert __debug__ and os.getuid() == 1004
assert Path("/.dockerenv").is_file() or (HERE / "real_start.py").is_file()
assert Path.cwd() == Path("/work") and KIND in ("codex", "vibe")
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests/context_pods"))
import credentials
import login
from mra_sessions.common import API, IDENTITY, Remote, atomic, encode, new_id
from mra_sessions.identity import (
    Peer,
    create_root,
    ec,
    key_bytes,
    request,
    service_files,
    workload_cert,
)
from mra_sessions.owner import Owner, activate
from mra_sessions.providers import Codex, Vibe

ROOT = Path("/tmp/fixture")
URL = "http://127.0.0.1:8137"
ORG = "11111111-1111-4111-8111-111111111111"
WS = "22222222-2222-4222-8222-222222222222"
LEASE = Peer("workspace", *(new_id() for _ in range(3)))
SCRIPT = str(Path(__file__))


# Fake provider. Real MCP subprocess and request routing. The fixture has no send tool.
def mcp():
    for line in sys.stdin:
        data = json.loads(line)
        if "id" not in data:
            continue
        method = data["method"]
        Path("/tmp/mcp-" + method.replace("/", "-")).touch()
        if method == "initialize":
            result = dict(
                protocolVersion=data["params"]["protocolVersion"],
                capabilities={"tools": {}},
                serverInfo=dict(name="mrassistant", version="1"),
            )
        elif method == "tools/list":
            result = dict(
                tools=[
                    dict(
                        name="task_list",
                        description="List this context's tasks",
                        inputSchema=dict(type="object", properties={}),
                    )
                ]
            )
        elif method == "tools/call":
            assert data["params"]["name"] == "task_list"
            result = dict(content=[dict(type="text", text="workspace-tool-confirmed")])
            Path("/tmp/called").touch()
        else:
            result = {}
        print(json.dumps(dict(jsonrpc="2.0", id=data["id"], result=result)), flush=True)


def jwt(label):
    result = login.fake_tokens(label)
    claims = json.loads(base64.urlsafe_b64decode(result["access_token"].split(".")[1] + "=="))
    claims["exp"] = int(time.time()) + 3600
    return "fixture." + base64.urlsafe_b64encode(encode(claims)).decode().rstrip("=") + ".fixture"


class Model(login.MockLogin):
    def reply(self, status, data):
        if self.path == "/oauth/token":
            assert status == 200 and data["refresh_token"] == "fake-refresh-rotated-1"
            data["access_token"] = jwt("rotated-1")
        super().reply(status, data)

    def do_POST(self):
        if self.path == "/oauth/token":
            return super().do_POST()
        if self.path != "/v1/responses":
            return self.reply(404, {})
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        auth = self.headers["authorization"]
        assert "fake-refresh" not in str(req)
        if auth == "Bearer " + self.server.initial or Path("/tmp/revoked").exists():
            self.server.failed += 1
            return self.reply(401, {"error": {"message": "expired"}})
        assert auth == "Bearer " + self.server.client.load().bearer
        title = "Generate a concise, single-line task title" in str(req["input"][-1:])
        if not title:
            assert "GuideCanary" in str(req)
            self.server.accepted += 1
            Path("/tmp/turn-" + new_id()).touch()
        n = self.server.accepted
        rid = "resp_" + new_id()
        item = {
            "type": "message",
            "id": "m" + str(n),
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Trial completed"}],
        }
        if not title and n == 1:
            item = dict(
                type="function_call",
                name="exec_command",
                call_id="c1",
                arguments=json.dumps(dict(cmd=COMMAND, login=False)),
            )
        elif not title and n == 2:
            assert Path("result.txt").read_text() == "Köln €"
            item = dict(
                type="custom_tool_call",
                name="apply_patch",
                call_id="c2",
                input="*** Begin Patch\n*** Add File: changes.md\n+checkpoint\n*** End Patch\n",
            )
        elif not title and n == 4:
            assert "workspace-tool-confirmed" in str(req["input"][-1])
        elif not title and n == 3:
            assert Path("changes.md").read_text().strip() == "checkpoint"
            item = dict(
                type="function_call",
                namespace="mcp__mrassistant",
                name="task_list",
                call_id="c3",
                arguments="{}",
            )
        events = [
            {"type": "response.created", "response": {"id": rid}},
            {"type": "response.output_item.done", "item": item},
            {
                "type": "response.completed",
                "response": {
                    "id": rid,
                    "usage": {"input_tokens": 11, "output_tokens": 3, "total_tokens": 14},
                },
            },
        ]
        raw = "".join("data: " + json.dumps(e) + "\n\n" for e in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


COMMAND = """set -eu
test "$PWD" = /work
test ! -e "$HOME/.codex/auth.json"
test ! -e "$HOME/.vibe/oidc_tokens.json"
test ! -e /var/run/secrets/kubernetes.io/serviceaccount
python3 -IB -c 'from pathlib import Path; Path("result.txt").write_text(Path("/input/encoded.bin").read_bytes().decode("cp1252"))'
echo verified"""


class Managed(Codex):
    def environment(self):
        return dict(super().environment(), CODEX_REFRESH_TOKEN_URL_OVERRIDE=URL + "/oauth/token")

    def command(self):
        return [*super().command(), *options()]


def options():
    return [
        "-c",
        f'chatgpt_base_url="{URL}/backend-api"',
        "-c",
        f'openai_base_url="{URL}/v1"',
        "-c",
        'model_provider="offline"',
        "-c",
        'model_providers.offline={name="offline",base_url="'
        + URL
        + '/v1",wire_api="responses",requires_openai_auth=true,supports_websockets=false}',
        "-c",
        'model="gpt-6.2-sol"',
    ]


def start(server):
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def tm(*args):
    return subprocess.check_output(
        ["tmux", "-S", "/tmp/test.sock", "-f", str(HERE / "tmux.conf"), *args], text=True, timeout=6
    )


def enter(value):
    tm("send-keys", "-l", value)
    time.sleep(0.35)
    tm("send-keys", "Enter")


def wait(check, timeout=27):
    end = time.monotonic() + timeout
    approved = set()
    while time.monotonic() < end:
        time.sleep(0.2)
        screen = tm("capture-pane", "-p").strip()
        if "Failed to save default model" in screen or "config/batchWrite failed" in screen:
            raise AssertionError("Codex could not save the selected default")
        if check(screen):
            return
        if Path("/tmp/events").exists() and "Traceback" in Path("/tmp/events").read_text():
            raise AssertionError("CLI failed")
        if "Error: The model" in screen or "Error: Your Mistral" in screen:
            raise AssertionError("Mistral auth")
        if (
            "Allow the mrassistant MCP" in screen
            or "Trust and continue" in screen
            or "Would you like to" in screen
            or "Yes, proceed" in screen
            or "Allow once" in screen
            or "Approve once" in screen
        ):
            fingerprint = screen[-300:]
            if fingerprint not in approved or "Allow once" in screen:
                approved.add(fingerprint)
                print("Synthetic approval")
                time.sleep(0.95)
                tm("send-keys", "Enter")
    raise TimeoutError(" ".join(screen.split())[-650:])


def check_codex_default():
    import tomllib

    config = tomllib.loads((Path(os.environ["CODEX_HOME"]) / "config.toml").read_text())
    assert config["model"] == "gpt-6.2-sol"
    assert config["model_reasoning_effort"] == "high"
    assert config["approval_policy"] == "on-request"
    assert config["mcp_servers"]["mrassistant"]["required"] is True


def choose_codex_default():
    # Drive the actual TUI's config/batchWrite, leaving the synthetic model in place.
    before = turn_count()
    enter("/model")
    wait(lambda s: "Select Model" in s and "6.2" in s)
    tm("send-keys", "Enter")
    wait(lambda s: "Select Reasoning" in s and "High" in s)
    tm("send-keys", "Home", "Down", "Down")
    wait(lambda s: any("›" in line and "High" in line for line in s.splitlines()))
    home = Path(os.environ["CODEX_HOME"])
    cache = home / ".tmp"
    assert cache.stat().st_dev == (home / "plugins").stat().st_dev
    assert cache.stat().st_dev != home.stat().st_dev
    with tempfile.TemporaryFile(dir=cache) as backlog:
        # Only fill provider.sh's small disposable Docker tmpfs. The cluster
        # rehearsal also runs this fixture, with a different volume size.
        if Path("/.dockerenv").is_file():
            space = os.fstatvfs(backlog.fileno())
            assert space.f_blocks * space.f_frsize == 32 * 1024**2
            os.posix_fallocate(backlog.fileno(), 0, space.f_bavail * space.f_frsize)
            assert os.fstatvfs(backlog.fileno()).f_bavail == 0
        tm("send-keys", "Enter")
        wait(lambda s: "Model changed" in s)
        wait(
            lambda s: (
                Path("/tmp/failed-once").exists() and Path("/history/model-defaults.json").exists()
            )
        )
    check_codex_default()
    assert turn_count() == before
    print("Native /model recovered before the first prompt with isolated plugin storage")


def run():
    signal.alarm(145)
    ROOT.mkdir(mode=0o700)
    Path("/run/session/home").mkdir(mode=0o700)
    Path("/work/AGENTS.md").write_text("GuideCanary")
    Path("/input/encoded.bin").write_bytes("Köln €".encode("cp1252"))
    (HERE / "start.py").write_text(
        "import runpy;runpy.run_path(" + repr(SCRIPT) + ",run_name='__main__')"
    )
    create_root(ROOT / "services", "services")
    create_root(ROOT / "workloads", "workloads")
    service_files(ROOT, "owner-" + KIND, "localhost")
    atomic(IDENTITY / "client.key", key_bytes(ec.generate_private_key(ec.SECP256R1())))
    atomic(
        IDENTITY / "client.pem",
        workload_cert(ROOT / "workloads", request(IDENTITY / "client.key"), LEASE.claim()),
    )
    atomic(IDENTITY / "ca.pem", (ROOT / "services/ca.pem").read_bytes())
    if KIND == "codex":
        path = login.seed(ROOT, "initial")
        data = json.loads(path.read_text())
        data["tokens"]["access_token"] = jwt("initial")
        path.write_text(json.dumps(data))
        client = Managed(ROOT)
        model = http.server.ThreadingHTTPServer(("127.0.0.1", 8137), Model)
        model.lock = threading.Lock()
        model.barrier = None
        model.exchanges = model.reused = model.failed = model.accepted = 0
        model.spent = set()
        model.initial = client.load().bearer
        model.client = client
        start(model)
    else:
        client = vibe_client()
    active = threading.Event()
    active.set()

    def auth(peer, epoch=None):
        assert peer == LEASE
        if not active.is_set():
            Path("/tmp/denied").touch()
            raise credentials.Fault("revoked")

    activate(ROOT, client, client.load(discover=True).binding)
    owner = Owner(ROOT, client, auth)
    start(API(("127.0.0.1", 8443), ROOT / ("owner-" + KIND), owner.api))
    os.environ.update(
        HOME="/run/session/home",
        CODEX_HOME="/run/session/home/.codex",
        LANG="C.UTF-8",
        TERM="xterm-256color",
    )
    if KIND == "codex":
        from runtime import environment

        # Match the production temp path, including its mount boundary.
        os.environ.update(environment())
    tm(
        "new-session",
        "-d",
        "-x",
        "154",
        "-y",
        "46",
        "-c",
        "/work",
        "--",
        "sh",
        "-c",
        sys.executable + " -IBu " + SCRIPT + " tui 2>/tmp/events || sleep 90",
    )
    wait(lambda s: (IDENTITY / "ready").exists() and ("Mistral Large" in s or "Codex" in s))
    time.sleep(0.7)
    if KIND == "codex":
        choose_codex_default()
    enter("Synthetic task")
    wait(lambda s: "Trial completed" in s)
    assert Path("result.txt").read_text() == "Köln €"
    assert Path("/tmp/called").is_file()
    if KIND == "codex":
        assert model.failed >= 1 and model.exchanges == 1 and model.reused == 0
    print(KIND, "native CLI, external login, renewal, local command and MCP passed")
    time.sleep(1.0)
    enter("!echo manual > /work/manual")
    wait(lambda s: Path("manual").exists(), 12)
    print("Manual command passed")
    for command in (["/fork"] if KIND == "codex" else []) + ["/new", "/clear"]:
        count = turn_count()
        enter(command)
        time.sleep(1.6)
        enter("next")
        wait(lambda s: turn_count() > count and "Trial completed" in s)
        print(command, "passed")
    reports = [json.loads(line) for line in Path("/tmp/usage").read_text().splitlines()]
    print("usage", reports)
    assert any(r.get("totalTokens") == (56 if KIND == "codex" else 42) for r in reports)
    # Restart the UI with a fresh runtime home, preserving /history and /work.
    import shutil

    tm("kill-server")
    time.sleep(0.8)
    shutil.rmtree("/run/session/home")
    Path("/run/session/home").mkdir(mode=0o700)
    (IDENTITY / "ready").unlink(missing_ok=True)
    tm(
        "new-session",
        "-d",
        "-x",
        "154",
        "-y",
        "46",
        "-c",
        "/work",
        "--",
        "sh",
        "-c",
        sys.executable + " -IBu " + SCRIPT + " tui 2>/tmp/events || sleep 90",
    )
    wait(lambda s: (IDENTITY / "ready").exists() and "Trial completed" in s)
    if KIND == "codex":
        check_codex_default()
    print("Fresh home with same provider history passed")
    count = turn_count()
    enter("after resume")
    wait(lambda s: turn_count() > count and "Trial completed" in s)
    time.sleep(0.6)
    active.clear()
    Path("/tmp/revoked").touch()
    enter("after revoke")
    wait(lambda s: Path("/tmp/denied").exists(), 18)
    assert not list(Path("/run/session/home").rglob("auth.json"))
    assert not list(Path("/run/session/home").rglob("oidc_tokens.json"))
    assert not any(
        b"fake-refresh-" in f.read_bytes() for f in Path("/history").rglob("*") if f.is_file()
    )
    print("revoked and no renewable login in runtime")


def turn_count():
    return len(list(Path("/tmp").glob("turn-*")))


def tui():
    credentials.Remote = lambda *a, **k: Remote("localhost", IDENTITY)
    if KIND == "codex":
        import codex_bridge as cb

        old = cb.Bridge.__init__
        send = cb.Bridge.send
        receive = cb.Bridge.receive
        denied = None

        # The synthetic home alone is disposable. Force the native server to
        # fail once, then let the runtime handle its real -32603 response.
        async def fail_once(self, message):
            nonlocal denied
            if (
                message.get("method") == "config/batchWrite"
                and cb.model_choice(message["params"])
                and not Path("/tmp/failed-once").exists()
            ):
                denied = message["id"]
                Path("/run/session/home/.codex").chmod(0o500)
            await send(self, message)

        async def restore_access(self):
            nonlocal denied
            response = await receive(self)
            if denied is not None and response.get("id") == denied:
                Path("/run/session/home/.codex").chmod(0o700)
                assert response["error"]["code"] == -32603
                assert "failed to persist config at" in response["error"]["message"]
                Path("/tmp/failed-once").touch()
                denied = None
            return response

        def setup(self, credential, command):
            return old(self, credential, [*command, *options()])

        cb.Bridge.__init__ = setup
        cb.Bridge.send = fail_once
        cb.Bridge.receive = restore_access
        cb.report = log_usage
        asyncio.run(cb.terminal())
    else:
        import vibe_bridge as vb

        vb.terminal()


def log_usage(turn, counts, model, effort=None, activity="conversation"):
    assert activity in ("conversation", "title")
    if KIND == "codex" and counts.get("totalTokens") == 56:
        assert (model, effort) == ("gpt-6.2-sol", "high")
    with Path("/tmp/usage").open("a") as f:
        print(json.dumps(counts), file=f)
    assert set(counts or {}) <= {
        "inputTokens",
        "outputTokens",
        "cachedInputTokens",
        "reasoningOutputTokens",
        "totalTokens",
    }


def vibe_client():
    import httpx2
    from joserfc import jwt
    from joserfc.jwk import RSAKey
    from urllib.parse import parse_qs

    client = Vibe(ROOT)
    from vibe.setup.auth import _oidc_client
    from vibe.setup.auth._oidc_config import OidcConfig
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore, OidcTokens
    from vibe.setup.auth._oidc_tenant import OidcTenant, OidcTenantResolver

    key = RSAKey.generate_key(2048, parameters={"kid": "test"})
    config = OidcConfig(
        "https://auth.mistral.ai", "fixture", "https://api.mistral.ai", "http://127.0.0.1/"
    )
    OidcConfig.from_env = staticmethod(lambda **kwargs: config)
    now = int(time.time())

    def identity(seq):
        return jwt.encode(
            {"alg": "RS256", "kid": "test"},
            dict(
                sub="synthetic",
                iss=config.issuer,
                aud=config.client_id,
                iat=now,
                exp=now + 3600,
                jti=seq,
            ),
            key,
        )

    def send(request):
        assert str(request.url).startswith(config.issuer + "/")
        if request.url.path == "/.well-known/openid-configuration":
            return httpx2.Response(
                200,
                json=dict(
                    issuer=config.issuer,
                    authorization_endpoint=config.issuer + "/authorize",
                    token_endpoint=config.issuer + "/token",
                    jwks_uri=config.issuer + "/keys",
                ),
            )
        if request.url.path == "/keys":
            return httpx2.Response(200, json={"keys": [key.as_dict(private=False)]})
        assert request.url.path == "/token" and parse_qs(request.content.decode())[
            "refresh_token"
        ] == ["fake-refresh-1"]
        (ROOT / "rotated").touch(exist_ok=False)
        return httpx2.Response(
            200,
            json=dict(
                token_type="Bearer",
                id_token=identity("v2"),
                refresh_token="fake-refresh-2",
                expires_in=3600,
                access_token="fake-access-2",
            ),
        )

    _oidc_client.build_proxy_aware_transport = lambda *a, **k: httpx2.MockTransport(send)

    async def resolve(self, audience, user, token, selection):
        assert audience == config.audience
        return OidcTenant(ORG, WS)

    OidcTenantResolver.resolve = resolve
    client.home.mkdir(mode=0o700, exist_ok=True)
    asyncio.run(
        OidcCredentialStore().save(
            OidcTokens(
                issuer=config.issuer,
                client_id=config.client_id,
                audience=config.audience,
                subject="synthetic",
                session_id="fixture",
                access_token="fake-access-1",
                refresh_token="fake-refresh-1",
                id_token=identity("v1"),
                expires_at=now + 3600,
                id_token_expires_at=now + 3600,
            )
        )
    )
    # Isolate the CLI's actual login-free home from the owner.
    return client


def vibe_server():
    import httpx2
    from mra_sessions.providers import claims

    async def serve(self, request):
        if str(request.url).split("#")[0] != "https://api.eu.mistral.ai/v1/chat/completions":
            return httpx2.Response(404, json={"message": "fixture"})
        assert request.headers["x-external-organization-id"] == ORG
        assert request.headers["x-external-workspace-id"] == WS
        info = claims(request.headers["authorization"].split()[1])
        if info["jti"] == "v1" or Path("/tmp/revoked").exists():
            return httpx2.Response(401, json={"message": "expired"})
        assert info["jti"] == "v2"
        num = turn_count()
        Path("/tmp/turn-" + new_id()).touch()
        req = json.loads(request.content)
        assert "GuideCanary" in str(req)
        if num < 2:
            name, args = [
                ("bash", {"command": COMMAND}),
                (
                    "run_typescript",
                    {
                        "code": "async function main(){return await tools.mcp_mrassistant.task_list({});}"
                    },
                ),
            ][num]
            assert name in [t["function"]["name"] for t in req["tools"]]
            delta = dict(
                role="assistant",
                content="",
                tool_calls=[
                    dict(
                        index=0,
                        id=f"call{num:05d}",
                        type="function",
                        function=dict(name=name, arguments=json.dumps(args)),
                    )
                ],
            )
            reason = "tool_calls"
        else:
            delta = dict(role="assistant", content="Trial completed")
            reason = "stop"
        events = []
        for d, finish in [(delta, None), ({"content": ""}, reason)]:
            obj = dict(
                id="trial",
                object="chat.completion.chunk",
                created=int(time.time()),
                model="mistral-large-4-0",
                choices=[dict(index=0, delta=d, finish_reason=finish)],
                usage=dict(completion_tokens=2, prompt_tokens=12, total_tokens=14),
            )
            events.append("data: " + json.dumps(obj) + "\n\n")
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=("".join(events) + "data: [DONE]\n\n").encode(),
        )

    httpx2.AsyncHTTPTransport.handle_async_request = serve
    sys.argv = ["vibe-app-server", "--disable-external-monitoring"]
    runpy.run_path("/usr/local/bin/vibe-app-server", run_name="__main__")


def vibe_bridge():
    from vibe_bridge import Bridge

    credentials.Remote = lambda *a, **k: Remote("localhost", IDENTITY)
    import vibe_bridge

    vibe_bridge.report = log_usage
    Bridge(credentials.Credentials("vibe")).run([sys.executable, "-IBu", SCRIPT, "vibe-server"])


if __name__ == "__main__":
    stage = sys.argv[1] if len(sys.argv) > 1 else "run"
    if stage == "run":
        try:
            run()
        except Exception:
            print("MCP messages", [k.name for k in Path("/tmp").glob("mcp-*")])
            if Path("/tmp/events").is_file():
                print(Path("/tmp/events").read_text()[:4300])
            raise
    elif stage == "tui":
        tui()
    elif stage == "mcp":
        mcp()
    elif stage == "vibe-bridge":
        vibe_bridge()
    elif stage == "vibe-server":
        vibe_server()
