"""Embedded in the file commands. The private socket is never mounted in a terminal."""

import json
import os
import re
import socket
import stat
import uuid
from contextlib import ExitStack, suppress

TRANSFER_SOCKET = os.environ.get("MRASSISTANT_TRANSFER_SOCKET")
MARKER = ".mrassistant-workspace"
TRANSFER_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def transfer_call(op, **args):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(8)
        conn.connect(TRANSFER_SOCKET)
        conn.sendall(json.dumps(dict(op=op, **args)).encode() + b"\n")
        with conn.makefile("rb") as response:
            frame = response.readline(1024 * 1024)
    if not frame.endswith(b"\n"):
        raise ValueError("File service unavailable")
    return json.loads(frame)


def owned(fd):
    entry = os.fstat(fd)
    if entry.st_uid != os.geteuid() or entry.st_mode & 0o022:
        raise ValueError("Unsafe transfer directory ownership")
    return entry


def check_binding(ctx, workspace):
    owned(ctx)
    fd = os.open(MARKER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=ctx)
    try:
        item = owned(fd)
        if (
            not stat.S_ISREG(item.st_mode)
            or item.st_nlink != 1
            or os.read(fd, 100) != workspace.encode("ascii")
        ):
            raise ValueError("Workspace identity changed")
    finally:
        os.close(fd)


def file_bindings():
    items = transfer_call("transfers")
    if not isinstance(items, list) or len(items) > 32:
        raise ValueError("Invalid transfer inventory")
    return {entry["context"]: (entry["workspace"], entry["revision"]) for entry in items if entry["ready"]}


def transfer_catalog():
    return {context: value[0] for context, value in file_bindings().items()}


def verify_binding(ctx, context, workspace, revision):
    if file_bindings().get(context) != (workspace, revision):
        raise ValueError("Transfer registration changed")
    check_binding(ctx, workspace)


def authorize_files(ctx, files, context, workspace=None):
    if TRANSFER_SOCKET:
        actual = transfer_catalog().get(context)
        if not actual or (workspace is not None and actual != workspace):
            raise ValueError("Transfer unavailable for this context")
        check_binding(ctx, actual)
        owned(files)


def register_files(root, request):
    context, workspace = request["context"], request["workspace"]
    if (
        not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", context)
        or context == "briefing"
        or str(uuid.UUID(workspace)) != workspace
    ):
        raise ValueError("Invalid registry entry")
    initialize = not request["existing"]
    with ExitStack() as stack:
        parent = None
        for index, name in enumerate((root, "contexts", context, "files")):
            if initialize and index:
                with suppress(FileExistsError):
                    os.mkdir(name, 0o700, dir_fd=parent)
                    os.fsync(parent)
            parent = os.open(name, TRANSFER_DIR, dir_fd=parent)
            stack.callback(os.close, parent)
            if index:
                owned(parent)
            if index == 2:
                if initialize:
                    with suppress(FileExistsError):
                        fd = os.open(
                            MARKER,
                            os.O_WRONLY | os.O_NOFOLLOW | os.O_CREAT | os.O_EXCL,
                            0o600,
                            dir_fd=parent,
                        )
                        with os.fdopen(fd, "wb") as file:
                            file.write(workspace.encode("ascii"))
                            file.flush()
                            os.fsync(file.fileno())
                        os.fsync(parent)
                check_binding(parent, workspace)
    if not request["ready"]:
        if transfer_call(
            "transfer_ready", context=context, workspace=workspace, revision=request["revision"]
        ) != {"ok": True}:
            raise ValueError("Transfer registration expired")


def reconcile_files(root):
    for entry in transfer_call("transfers"):
        try:
            register_files(root, entry)
        except (OSError, ValueError, TypeError, KeyError):
            # One bad folder must not prevent registration of other contexts.
            continue
