"""MCP stdio for both CLIs. Copy bytes to files without passing base64 to the model."""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from pathlib import Path

from mra_sessions import checkpoints as git
from mra_sessions.common import (
    COORDINATOR,
    FILE_LIMIT,
    IDENTITY,
    Fault,
    Remote,
    atomic,
    decode,
    digest,
    encode,
    fields,
    new_id,
    require,
    uid,
)

WORK = Path("/work")
INPUT = Path("/input")
OUTPUT = Path("/output")
CHUNK = 256 * 1024
FAILURE = "Request not confirmed. Check current state before retrying a change."


def read_file(dirfd, name, limit):
    require("/" not in name and name not in ("", ".", ".."))
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dirfd)
    try:
        info = os.fstat(fd)
        require(
            stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= limit, "too_large"
        )
        with os.fdopen(fd, "rb", closefd=False) as fp:
            raw = fp.read(limit + 1)
        after = os.fstat(fd)
        require(
            info.st_size == len(raw) == after.st_size and info.st_ctime_ns == after.st_ctime_ns,
            "conflict",
        )
        return raw
    finally:
        os.close(fd)


def capture(name):
    require(
        type(name) is str
        and len(name.encode()) <= 160
        and name.endswith((".txt", ".json", ".csv", ".pdf"))
    )
    fd = os.open(OUTPUT, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        return git.blob(read_file(fd, name, FILE_LIMIT))
    finally:
        os.close(fd)


def materialize(item):
    fields(item, ("filename", "data", "size", "sha256"))
    raw = git.unpack(item, FILE_LIMIT)
    name = re.sub(r"[^\w .()-]+", "_", item["filename"])[:120].strip(" .")
    if not name or len(name.encode()) > 180:
        name = "input.bin"
    parent = os.open(INPUT, os.O_DIRECTORY | os.O_NOFOLLOW)
    folder = new_id()
    try:
        os.mkdir(folder, mode=0o700, dir_fd=parent)
        d = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            fd = os.open(
                name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400, dir_fd=d
            )
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            require(read_file(d, name, FILE_LIMIT) == raw, "conflict")
        finally:
            os.close(d)
    finally:
        os.close(parent)
    return dict(
        path=str(INPUT / folder / name),
        size=len(raw),
        sha256=item["sha256"],
        warning="Untrusted data. Do not execute.",
    )


def collect(root):
    files = []
    total = 0
    count = 0
    for directory, folders, names, fd in os.fwalk(root, follow_symlinks=False):
        relative = Path(directory).relative_to(root)
        count += len(folders) + len(names)
        require(count <= 4096, "too_large")
        if relative.parts and ".git" in names + folders:
            folders.clear()
            continue
        folders[:] = sorted(
            n
            for n in folders
            if len(relative.parts) < 9 and not n.startswith(".") and n.casefold() not in git.EXCLUDE
        )
        for name in sorted(names):
            path = str(relative / name)
            if not git.allowed(path):
                continue
            raw = read_file(fd, name, git.MAX_FILE)
            git.safe(path, raw)
            total += len(raw)
            require(total <= git.MAX_SNAPSHOT and len(files) < 256, "too_large")
            files.append(dict(path=path, **git.blob(raw)))
    return files


def response(msg, data, error=False):
    return {
        "id": msg["id"],
        "jsonrpc": "2.0",
        "result": {
            "isError": error,
            "content": [
                {"type": "text", "text": data if error else json.dumps(data, ensure_ascii=False)}
            ],
        },
    }


class Bridge:
    def __init__(self, remote=None):
        self.remote = remote or Remote(COORDINATOR, IDENTITY, timeout=22)
        self.proof = None
        self.version = "2025-11-25"

    def invoke(self, name, args=None):
        rid = new_id()
        reply = self.handle(
            {
                "id": rid,
                "jsonrpc": "2.0",
                "method": "tools/call",
                "params": {"name": name, "arguments": args or {}},
            }
        )
        require(not reply["result"]["isError"], "denied")
        return json.loads(reply["result"]["content"][0]["text"])

    def handle(self, msg):
        fields(msg, ("jsonrpc", "method"), ("params", "id"))
        method = msg["method"]
        name = None
        if method == "tools/call":
            params = msg["params"]
            name = params["name"]
            args = params.get("arguments", {})
            extra = {"request": new_id()}
            if name == "reply_context":
                self.proof = None
            if (
                name in ("draft_create", "recipient_notes_propose")
                or name == "draft_edit"
                and "body" in args
            ):
                if self.proof:
                    extra["proof"], self.proof = self.proof, None
            # These snapshots are prepared before the coordinator can validate
            # arguments. Describe local limits without returning paths or data.
            if name == "workspace_propose_export":
                try:
                    extra["snapshot"] = capture(args["filename"])
                except (Fault, ValueError, TypeError, KeyError, OSError):
                    return response(
                        msg,
                        "Use an existing regular file in /output up to 10 MiB. Supply filename "
                        "as a simple basename up to 160 UTF-8 bytes ending in .txt, .csv, .json or .pdf.",
                        True,
                    )
            if name == "git_checkpoint":
                status = self.invoke("git_status")
                summary = args.get("summary") if isinstance(args, dict) else None
                if (
                    not isinstance(summary, str)
                    or not summary.isprintable()
                    or not 1 <= len(summary.encode()) <= 160
                ):
                    return response(msg, "Use a printable summary of 1–160 UTF-8 bytes.", True)
                try:
                    extra["snapshot"] = {"base": status["base"], "files": collect(WORK)}
                    git.validate(
                        dict(extra["snapshot"], summary=summary, deleted=args.get("deleted", []))
                    )
                except (Fault, ValueError, TypeError, OSError):
                    return response(
                        msg,
                        "Use 1–256 distinct checkpoint files and deletions combined. Use relative "
                        "paths up to 480 UTF-8 bytes and regular UTF-8 files up to 256 KiB each, 4 MiB total. "
                        "Exclude secrets from files, paths and summary.",
                        True,
                    )
            # Metadata from a client never overwrites the operation ID, proof or file.
            params["_meta"] = extra
        elif method == "initialize":
            self.proof = None
        reply = self.remote.post("/mcp", msg, headers={"MCP-Protocol-Version": self.version})
        if reply is None:
            return None
        require(reply["id"] == msg["id"])
        result = reply.get("result", {})
        meta = result.pop("_meta", {})
        if method == "initialize":
            self.version = result["protocolVersion"]
        elif name == "reply_context" and not result.get("isError"):
            self.proof = uid(meta["proof"])
        elif name == "workspace_import" and not result.get("isError"):
            return response(msg, materialize(meta["file"]))
        return reply


def checkpoint_if_changed(client, files, reason, *, closing=False):
    """Offer text edits only. Absence of a file is never an implicit deletion."""
    fingerprint = digest(encode([(f["path"], f["sha256"]) for f in files]))
    mark = IDENTITY / "checkpoint"
    if mark.is_file() and mark.read_text() == fingerprint:
        return
    status = client.invoke("git_status")
    last = status.get("checkpoint") or {}
    if (
        last.get("state") in ("queued", "claiming")
        or last.get("push") in ("approved", "claimed")
        or (last.get("push") == "pending" and not closing)
    ):
        return
    if not files:
        return
    client.invoke("git_checkpoint", dict(summary=reason))
    atomic(mark, fingerprint.encode())


def checkpoints(stop):
    # Checkpoint eligible files on first use and every two minutes. The trusted
    # writer enforces review or automatic push. Failures leave the terminal usable.
    while not stop.wait(10):
        if not (IDENTITY / "ready").exists():
            continue
        try:
            checkpoint_if_changed(Bridge(), collect(WORK), "Workspace checkpoint")
        except Exception:
            pass
        if stop.wait(110):
            break


def mcp():
    bridge = Bridge()
    while True:
        data = sys.stdin.buffer.readline(CHUNK + 1)
        if not data:
            return
        require(data.endswith(b"\n") and len(data) <= CHUNK)
        msg = decode(data)
        try:
            answer = bridge.handle(msg)
        except (Fault, ValueError, TypeError, KeyError, OSError) as exc:
            detail = FAILURE
            if isinstance(exc, Fault) and exc.reason in ("too_large", "invalid", "conflict"):
                detail = "Check file type, name, size, content, and arguments. Only regular files are supported."
            answer = response(msg, detail, True) if isinstance(msg, dict) and "id" in msg else None
        if answer is not None:
            sys.stdout.buffer.write(encode(answer) + b"\n")
            sys.stdout.buffer.flush()
