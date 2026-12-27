"""Trusted Work-side publisher. Consume only reader-approved immutable bytes."""
import base64
import hashlib
import json
import os
import re
import secrets
import socket
import stat
import sys
import time
import uuid
from contextlib import ExitStack, suppress

DIR = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
LIMIT = 10 * 1024 * 1024


def allowed(name):
    return len(name.encode()) <= 160 and re.fullmatch(
        r"[a-zA-Z0-9ÄÖÜäöüß][a-zA-Z0-9ÄÖÜäöüß ._()-]*\.(txt|csv|json|pdf)", name
    )


def matches(parent, name, size, digest):
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != size:
        return False

    def version(st):
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_nlink

    with os.fdopen(os.open(name, READ, dir_fd=parent), "rb") as file:
        if version(os.fstat(file.fileno())) != version(info):
            return False
        return (hashlib.sha256(file.read(size + 1)).hexdigest() == digest
                and version(os.fstat(file.fileno())) == version(info)
                and version(os.stat(name, dir_fd=parent, follow_symlinks=False)) == version(info))


def publish(root, claim, workspace=None):
    if set(claim) != {"id", "context", "filename", "size", "sha256", "data"}:
        raise ValueError
    uuid.UUID(claim["id"])
    context, name, size = claim["context"], claim["filename"], claim["size"]
    if (not re.fullmatch("[a-z][a-z0-9_-]{0,31}", context) or not allowed(name)
            or type(size) is not int or not 0 <= size <= LIMIT
            or len(claim["data"]) != (size + 2) // 3 * 4):
        raise ValueError
    data = base64.b64decode(claim["data"], validate=True)
    digest = hashlib.sha256(data).hexdigest()
    if len(data) != size or digest != claim["sha256"]:
        raise ValueError

    with ExitStack() as stack:
        parent = None
        for index, part in enumerate((root, "contexts", context, "files", "artifacts", "exports")):
            if index >= 3:
                with suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=parent)
                    os.fsync(parent)
            parent = os.open(part, DIR, dir_fd=parent)
            stack.callback(os.close, parent)
            if workspace and index:
                owned(parent)
                if index == 2:
                    ctx = parent
                if index == 3:
                    authorize_files(ctx, parent, context, workspace)
        stem, extension = name.rsplit(".", 1)
        tmp = ".export-" + secrets.token_hex(16)
        flags = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY
        fd = os.open(tmp, flags, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as target:
                target.write(data)
                target.flush()
                os.fsync(target.fileno())
            for copy in range(1, 10000):
                candidate = name if copy == 1 else f"{stem} ({copy}).{extension}"
                try:
                    os.link(tmp, candidate, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                except FileExistsError:
                    # Claim redelivery after a lost ACK must find the same file.
                    if not matches(parent, candidate, size, digest):
                        continue
                break
            else:
                raise FileExistsError
        finally:
            os.unlink(tmp, dir_fd=parent)
            os.fsync(parent)
        if not matches(parent, candidate, size, digest):
            raise OSError("Unverified publication")
        return copy


def exchange(path, payload):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(12)
        conn.connect(path)
        conn.sendall(json.dumps(payload).encode() + b"\n")
        with conn.makefile("rb") as response:
            frame = response.readline(16 * 1024 * 1024)
    if not frame.endswith(b"\n"):
        raise ValueError
    return json.loads(frame)


def once(root, path):
    claim = exchange(path, {"op": "claim"})
    if claim is None:
        return
    receipt = {}
    workspace = None
    if os.environ.get("MRASSISTANT_TRANSFER_SOCKET"):
        receipt["receipt"] = claim.pop("receipt")
        workspace = claim.pop("workspace")
    try:
        index = publish(root, claim, workspace)
    except (OSError, ValueError, TypeError, KeyError):
        index = None
    exchange(path, {"op": "ack", "id": claim["id"], "sha256": claim["sha256"], "copy": index, **receipt})


def main(root, path):
    while True:
        try:
            if os.environ.get("MRASSISTANT_TRANSFER_SOCKET"):
                reconcile_files(root)
            once(root, path)
            if os.environ.get("MRASSISTANT_TRANSFER_SOCKET"):
                with open("/tmp/mra-publisher-ready", "w") as flag:
                    flag.write(str(time.time()))
        except (OSError, ValueError, TypeError, KeyError):
            # Leave an unacknowledged claim to expire or reconcile. Never log bytes.
            time.sleep(3)
        time.sleep(1)


if __name__ == "__main__":
    main(*sys.argv[1:])
