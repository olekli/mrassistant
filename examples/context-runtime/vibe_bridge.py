"""Pinned Vibe 3.2.7 desktop protocol, subscription OIDC only."""

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

from model_activity import Activity
from credentials import Credentials, ready, report
from mra_sessions.common import FRAME, decode, encode, require


def environment():
    return dict(
        VIBE_HOME=str(Path.home() / ".vibe"),
        VIBE_CLI_OIDC_ENABLED="1",
        VIBE_TOKEN_STORE="file",
        VIBE_TERMINAL_KEY="mrassistant",
        VIBE_EXPERIMENTAL_SHARED_APP_SERVER="0",
        VIBE_ENABLE_TELEMETRY="false",
        VIBE_SESSION_LOGGING__SAVE_DIR="/history/sessions",
        VIBE_ENABLE_MCP="true",
        VIBE_MCP_SERVERS=json.dumps(
            [
                dict(
                    name="mrassistant",
                    transport="stdio",
                    command=sys.executable,
                    args=["-IBu", "/opt/session/start.py", "mcp"],
                    prompt="Only use these tools for the active context. Session API v1.",
                )
            ]
        ),
    )


def terminal():
    from vibe.cli.launcher import exec_rust_cli

    os.environ.update(environment())
    exec_rust_cli(
        ["--trust", "--continue", "--approval-policy", "ask"],
        app_server_cmd=[sys.executable, "-IBu", "/opt/session/start.py", "vibe-bridge"],
    )


class Bridge:
    def __init__(self, credentials):
        self.credential = credentials
        self.activity = Activity()
        self.initialize = None
        self.accepted = False
        self.setup = set()
        self.stats = {}
        self.baseline = {}
        self.lock = threading.Lock()
        self.output = threading.Lock()

    def send(self, value):
        with self.lock:
            self.process.stdin.write(encode(value) + b"\n")
            self.process.stdin.flush()

    def emit(self, value):
        with self.output:
            sys.stdout.buffer.write(encode(value) + b"\n")
            sys.stdout.buffer.flush()

    def request(self, msg):
        method = msg.get("method", "")
        if method == "initialize":
            require(self.initialize is None and "id" in msg)
            self.initialize = msg["id"]
            msg["params"].setdefault("capabilities", {})["platformCredentials"] = dict(
                version=1, kind="oidc_id_token"
            )
        elif method == "setup/status":
            self.setup.add(msg["id"])
        elif method.startswith(("setup/", "auth/", "login/", "account/logout")):
            if "id" in msg:
                self.emit(
                    dict(
                        jsonrpc="2.0",
                        id=msg["id"],
                        error={"code": -32601, "message": "Managed sign-in"},
                    )
                )
            return
        self.activity.observe(True, msg)
        self.send(msg)

    def response(self, msg):
        self.activity.observe(False, msg)
        method = msg.get("method", "")
        if method == "platformCredentials/resolve":
            require(self.accepted and "id" in msg)
            result = self.credential.vibe(msg["params"])
            self.send(dict(jsonrpc="2.0", id=msg["id"], result=result))
            return
        if not method and "id" in msg:
            if msg["id"] == self.initialize:
                require(
                    msg.get("result", {}).get("platformCredentials") is True, "version_unsupported"
                )
                self.accepted = True
            elif msg["id"] in self.setup:
                self.setup.remove(msg["id"])
                require(
                    self.accepted and msg.get("result", {}).get("hasApiKey") is False,
                    "version_unsupported",
                )
                self.credential.get()
                msg["result"]["hasApiKey"] = True
                self.activity.ready()
                ready()
        params = msg.get("params") or {}
        session = params.get("sessionId")
        turn = (params.get("turn") or {}).get("id")
        if method == "turn/started":
            self.baseline[turn] = self.stats.get(session)
        elif method == "session/statsUpdated":
            stats = params.get("stats") or {}
            values = tuple(
                stats.get(k)
                for k in ("sessionPromptTokens", "sessionCompletionTokens", "sessionCachedTokens")
            )
            if all(type(n) is int and n >= 0 for n in values):
                self.stats[session] = values
        elif method == "turn/completed":
            current = self.stats.get(session)
            prior = self.baseline.pop(turn, None) or (0, 0, 0)
            counts = {}
            if current and current != prior:
                inp, out, cached = (n - p if n >= p else n for n, p in zip(current, prior))
                counts = dict(
                    inputTokens=inp,
                    outputTokens=out,
                    cachedInputTokens=cached,
                    totalTokens=inp + out,
                )
            report(turn, counts, "mistral-large-4-0")
        self.emit(msg)

    def run(self, command):
        self.activity.start()
        self.process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd="/work",
        )

        def requests():
            try:
                while data := sys.stdin.buffer.readline(FRAME + 1):
                    require(len(data) <= FRAME)
                    self.request(decode(data))
            finally:
                self.process.stdin.close()

        threading.Thread(target=requests, daemon=True).start()
        try:
            while data := self.process.stdout.readline(FRAME + 1):
                require(len(data) <= FRAME)
                self.response(decode(data))
        finally:
            self.process.terminate()
            try:
                self.process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()


def bridge():
    Bridge(Credentials("vibe")).run(
        ["/usr/local/bin/vibe-app-server", "--disable-external-monitoring"]
    )
