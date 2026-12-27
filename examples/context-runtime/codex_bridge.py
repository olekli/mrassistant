"""One remote TUI, one app-server connection. Internal credential RPCs stay off the terminal."""

from __future__ import annotations

import asyncio
import os
import re
import tempfile
from pathlib import Path

try:
    import tomllib
except ImportError:  # Python 3.10 test hosts
    import tomli as tomllib

from model_activity import Activity
from credentials import Credentials, ready, report
from mra_sessions.common import (
    IDENTITY,
    Fault,
    atomic,
    decode,
    digest,
    encode,
    new_id,
    require,
    uid,
)
from workspace import read_file

LIMIT = 16 * 1024 * 1024
WORK = "/work"
HISTORY = Path("/history")
POLICY = {"type": "externalSandbox", "networkAccess": "enabled"}
DEFAULTS = "model-defaults.json"
MODEL_KEYS = {"model", "model_reasoning_effort"}
FILE_ERRORS = (OSError, ValueError, RecursionError, Fault)


def read_private(path, limit):
    directory = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        return read_file(directory, path.name, limit)
    finally:
        os.close(directory)


def valid_defaults(values):
    # History is writable by the session. Never replay a TOML fragment from it.
    return (
        isinstance(values, dict)
        and values.keys() <= MODEL_KEYS
        and isinstance(values.get("model"), str)
        and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}", values["model"])
        and values.get("model_reasoning_effort")
        in (None, "none", "minimal", "low", "medium", "high", "xhigh")
    )


def model_lines(values):
    return "".join(
        f'{key} = "{value}"\n' for key, value in sorted(values.items()) if value is not None
    )


def retained_defaults():
    try:
        values = decode(read_private(HISTORY / DEFAULTS, 512))
        if valid_defaults(values):
            return model_lines(values).encode()
    except FILE_ERRORS:
        pass
    return b""


def model_choice(params):
    """Only recognize the pinned TUI's unversioned /model request for the default file."""
    edits = params.get("edits")
    if (
        params.keys() - {"edits", "filePath", "expectedVersion", "reloadUserConfig"}
        or params.get("filePath") is not None
        or params.get("expectedVersion") is not None
        or not isinstance(edits, list)
        or len(edits) != 2
    ):
        return None
    values = {}
    for edit in edits:
        if (
            not isinstance(edit, dict)
            or edit.keys() != {"keyPath", "mergeStrategy", "value"}
            or edit["mergeStrategy"] != "replace"
            or not isinstance(edit["keyPath"], str)
        ):
            return None
        values[edit["keyPath"]] = edit["value"]
    if values.keys() == MODEL_KEYS and valid_defaults(values):
        return values
    return None


def repair_write(path, values, before):
    """Recover a failed native replacement without changing any other settings."""
    raw = read_private(path, 65536)
    require(digest(raw) == before)
    text = raw.decode()
    expected = tomllib.loads(text)
    for key, value in values.items():
        if value is None:
            expected.pop(key, None)
        else:
            expected[key] = value
    # Edit only simple top-level assignments emitted by the CLI. Require a
    # lossless round trip of every other key, including managed MCP settings.
    root, bracket, tail = text.partition("[")
    root = re.sub(
        r'(?m)^[ \t]*(?:model|model_reasoning_effort)[ \t]*=[ \t]*"[\w.-]+"[ \t]*\n', "", root
    )
    candidate = model_lines(values) + root + bracket + tail
    require(tomllib.loads(candidate) == expected)
    require(read_private(path, 65536) == raw)
    atomic(path, candidate.encode())


def isolate_plugin_cache(home, scratch):
    # Startup can stage a marketplace and several plugin downloads at once.
    # Keep both trees on the same disposable filesystem for atomic renames,
    # away from config, login IPC, activity and usage under /run/session.
    cache = Path(tempfile.mkdtemp(prefix=".codex-cache-", dir=scratch))
    for folder in (".tmp", "plugins"):
        target = cache / folder
        target.mkdir(mode=0o700)
        (home / folder).symlink_to(target, target_is_directory=True)


def config(home):
    # The runtime home stays ephemeral. Retain only history and typed model choices.
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    for folder in ("sessions", "archived_sessions"):
        path = HISTORY / folder
        path.mkdir(mode=0o700, exist_ok=True)
        require(not path.is_symlink() and path.is_dir())
        link = home / folder
        if not link.is_symlink():
            link.symlink_to(path)
        require(link.readlink() == path)
    atomic(
        home / "config.toml",
        retained_defaults()
        + b"""check_for_update_on_startup = false
cli_auth_credentials_store = "file"
web_search = "disabled"
approval_policy = "on-request"
[analytics]
enabled = false
[features]
apps = false
shell_tool = true
[projects."/work"]
trust_level = "trusted"
[mcp_servers.mrassistant]
command = "/usr/bin/python3"
args = ["-IBu", "/opt/session/start.py", "mcp"]
required = true
startup_timeout_sec = 20
tool_timeout_sec = 60
""",
    )


def resume():
    try:
        current = uid((HISTORY / "last").read_text().strip())
        directory = HISTORY / "sessions"
        if any(
            f.is_file() and not f.is_symlink() and f.stat().st_size
            for f in directory.glob(f"*/*/*/rollout-*-{current}.jsonl")
        ):
            return ["resume", "--", current]
    except (OSError, Fault, ValueError):
        pass
    return []


class Bridge:
    def __init__(self, credentials, command):
        self.credentials = credentials
        self.activity = Activity()
        self.command = command
        self.opening = {}
        self.pending = {}
        self.armed = set()
        self.titles = set()
        self.tracking = {}
        self.totals = {}
        self.model = {}
        self.settings = {}
        self.saves = {}

    def track_save(self, req, params):
        values = model_choice(params)
        if values is None:
            return
        path = Path(os.environ["CODEX_HOME"]) / "config.toml"
        try:
            version = digest(read_private(path, 65536))
        except FILE_ERRORS:
            version = None
        self.saves[req["id"]] = (req, values, path, version)

    async def finish_save(self, msg):
        key = msg["id"]
        req, values, path, version = self.saves.pop(key)
        error = msg.get("error") or {}
        if (
            version is not None
            and error.get("code") == -32603
            and error.get("message")
            == f"failed to persist config.toml: failed to persist config at {path}"
        ):
            try:
                repair_write(path, values, version)
            except FILE_ERRORS:
                return msg
            # Re-submit once for Codex to reload, verify and issue its own
            # response. Never synthesize a successful config write.
            self.saves[key] = (req, values, path, None)
            await self.send(req)
            return None
        result = msg.get("result") or {}
        if result.get("status") in ("ok", "okOverridden") and result.get("filePath") == str(path):
            try:
                current = tomllib.loads(read_private(path, 65536).decode())
                require(all(current.get(k) == v for k, v in values.items()))
                atomic(HISTORY / DEFAULTS, encode(values))
            except FILE_ERRORS:
                return dict(
                    id=key,
                    error=dict(
                        code=-32603, message="Could not retain the model for the next session."
                    ),
                )
        return msg

    async def send(self, data):
        self.process.stdin.write(encode(data) + b"\n")
        await self.process.stdin.drain()

    async def internal(self, method, params, deferred):
        key = "manager-" + new_id()
        self.pending[key] = deferred
        await self.send(dict(method=method, params=params, id=key))

    async def receive(self):
        line = await self.process.stdout.readline()
        require(line, "unavailable")
        return decode(line)

    async def login(self, socket):
        first = decode((await socket.recv()).encode())
        require(first.get("method") == "initialize" and "id" in first, "version_unsupported")
        first["params"].setdefault("capabilities", {})["experimentalApi"] = True
        await self.send(first)
        initial = await self.receive()
        require(initial.get("id") == first["id"] and "result" in initial, "version_unsupported")
        await self.send({"method": "initialized"})
        auth = await asyncio.to_thread(self.credentials.codex)
        key = "manager-" + new_id()
        await self.send(
            {
                "method": "account/login/start",
                "params": {"type": "chatgptAuthTokens", **auth},
                "id": key,
            }
        )
        while True:
            result = await self.receive()
            if result.get("id") == key:
                require(
                    result.get("result", {}).get("type") == "chatgptAuthTokens", "sign_in_required"
                )
                break
            require("id" not in result, "version_unsupported")
        await socket.send(encode(initial).decode())

    async def client(self, socket):
        async for message in socket:
            req = decode(message.encode())
            method = req.get("method", "")
            if method == "initialized":
                continue
            params = req.get("params") or {}
            if (
                method.startswith(
                    (
                        "environment/",
                        "account/login",
                        "account/logout",
                        "remoteControl/",
                        "auth/login",
                    )
                )
                and method != "environment/list"
            ):
                if "id" in req:
                    await socket.send(
                        encode(
                            dict(id=req["id"], error={"code": -32601, "message": "Managed session"})
                        ).decode()
                    )
                continue
            if method == "config/batchWrite" and "id" in req:
                self.track_save(req, params)
            elif method in ("thread/start", "thread/resume", "thread/fork"):
                title = params.get("threadSource") == "thread_title"
                if title:
                    require(
                        params.get("ephemeral")
                        and params.get("environments") == []
                        and params.get("permissions") == ":read-only",
                        "version_unsupported",
                    )
                else:
                    params["cwd"] = WORK
                    params["approvalPolicy"] = "on-request"
                    params.pop("environments", None)
                req["params"] = params
                self.opening[req["id"]] = title
            elif method in ("turn/start", "thread/shellCommand", "thread/settings/update"):
                tid = params.get("threadId")
                require(
                    tid in self.armed or (method == "turn/start" and tid in self.titles), "denied"
                )
                if tid in self.armed:
                    for key in ("permissions", "sandboxPolicy", "environments", "approvalPolicy"):
                        params.pop(key, None)
                    if method == "turn/start":
                        params["cwd"] = WORK
                    if method == "thread/settings/update":
                        params["sandboxPolicy"] = POLICY
                        # The native /model picker sends the chosen model inside
                        # collaborationMode even when the top-level model is null.
                        mode = (params.get("collaborationMode") or {}).get("settings") or {}
                        if mode.get("model") or params.get("model"):
                            self.settings[req["id"]] = (
                                tid,
                                mode.get("model") or params["model"],
                                mode.get("reasoning_effort", params.get("effort")),
                            )
            self.activity.observe(True, req)
            await self.send(req)

    async def server(self, socket):
        while True:
            msg = await self.receive()
            self.activity.observe(False, msg)
            key = msg.get("id")
            method = msg.get("method")
            params = msg.get("params", {})
            if method == "account/chatgptAuthTokens/refresh":
                try:
                    auth = await asyncio.to_thread(self.credentials.codex, params)
                    await self.send({"id": key, "result": auth})
                except Fault:
                    await self.send(
                        {"id": key, "error": {"code": -32000, "message": "Sign-in required"}}
                    )
                    raise
                continue
            if not method and key in self.settings:
                tid, model, effort = self.settings.pop(key)
                if "result" in msg:
                    self.model[tid] = (model, effort)
            elif not method and key in self.saves:
                msg = await self.finish_save(msg)
                if msg is None:
                    continue
            elif not method and key in self.opening:
                title = self.opening.pop(key)
                require("result" in msg, "version_unsupported")
                result = msg["result"]
                thread = result["thread"]
                tid = uid(thread["id"])
                self.model[tid] = (result.get("model"), result.get("reasoningEffort"))
                if title:
                    require(
                        not thread.get("environments") and result["sandbox"]["type"] == "readOnly"
                    )
                    self.titles.add(tid)
                else:
                    require(
                        thread["cwd"] == WORK
                        and all(
                            e["environmentId"] == "local" and e["cwd"] == WORK
                            for e in thread.get("environments") or []
                        ),
                        "denied",
                    )
                    await self.internal(
                        "thread/settings/update", dict(threadId=tid, sandboxPolicy=POLICY), msg
                    )
                    continue
            elif not method and key in self.pending:
                require("result" in msg, "version_unsupported")
                msg = self.pending.pop(key)
                tid = msg["result"]["thread"]["id"]
                self.armed.add(tid)
                atomic(HISTORY / "last", tid.encode())
                self.activity.ready()
                ready()
            elif method == "thread/tokenUsage/updated":
                # Deduplicate repeated notifications. Each last count covers a
                # single model invocation, including tool round trips.
                info = params.get("tokenUsage") or {}
                tid, turn = params.get("threadId"), params.get("turnId")
                if info.get("total") != self.totals.get(tid):
                    self.totals[tid] = info.get("total")
                    usage = info.get("last") or {}
                    counters = self.tracking.setdefault(turn, {})
                    for k in (
                        "inputTokens",
                        "outputTokens",
                        "cachedInputTokens",
                        "reasoningOutputTokens",
                        "totalTokens",
                    ):
                        if type(usage.get(k)) is int:
                            counters[k] = counters.get(k, 0) + usage[k]
            elif method == "turn/completed":
                turn = params["turn"].get("id")
                usage = self.tracking.pop(turn, {})
                tid = params.get("threadId")
                model, effort = self.model.get(tid, (None, None))
                activity = "title" if tid in self.titles else "conversation"
                await asyncio.to_thread(report, turn, usage, model, effort, activity)
            await socket.send(encode(msg).decode())

    async def run(self, socket):
        self.activity.start()
        self.process = await asyncio.create_subprocess_exec(
            *self.command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=LIMIT,
            cwd=WORK,
        )
        try:
            await asyncio.wait_for(self.login(socket), 18)
            tasks = [asyncio.create_task(fn(socket)) for fn in (self.client, self.server)]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            if self.process.returncode is None:
                self.process.terminate()
                try:
                    await asyncio.wait_for(self.process.wait(), 3)
                except asyncio.TimeoutError:
                    self.process.kill()
                    await self.process.wait()


async def terminal():
    from websockets.legacy.server import unix_serve
    from websockets.exceptions import ConnectionClosed

    home = Path(os.environ["CODEX_HOME"])
    config(home)
    isolate_plugin_cache(home, Path("/scratch"))
    path = IDENTITY / "terminal.sock"
    path.unlink(missing_ok=True)
    connected = False
    done = asyncio.Event()
    failures = []

    async def connect(socket):
        nonlocal connected
        if connected:
            return
        connected = True
        try:
            bridge = Bridge(Credentials("codex"), ["codex", "app-server", "--listen", "stdio://"])
            await bridge.run(socket)
        except ConnectionClosed:
            pass
        except Fault as problem:
            failures.append(problem.reason)
        except Exception:
            failures.append("version_unsupported")
        finally:
            done.set()

    async with unix_serve(connect, path=str(path), max_size=LIMIT, compression=None):
        proc = await asyncio.create_subprocess_exec(
            "codex", "--remote", "unix://" + str(path), "--cd", WORK, *resume()
        )
        ended = asyncio.create_task(proc.wait())
        wait = asyncio.create_task(done.wait())
        await asyncio.wait((ended, wait), return_when=asyncio.FIRST_COMPLETED)
        if proc.returncode is None:
            proc.terminate()
            await proc.wait()
        wait.cancel()
    if failures:
        raise Fault(failures[0])
