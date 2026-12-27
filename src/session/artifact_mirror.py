"""Receive published artifacts. The parent's stdin pipe stays open for the session."""

import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import signal
import stat
import socket
import sys
import threading
import time
from urllib.parse import quote

DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
READ_FILE = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
CHUNK = 128 * 1024
DIGEST = re.compile(r"[a-f0-9]{64}")


@contextlib.contextmanager
def directory(parent, components):
    """Traverse using directory descriptors; never follow a link at any level."""
    fd = os.dup(parent)
    try:
        for component in components:
            try:
                os.mkdir(component, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(component, DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextlib.contextmanager
def temporary(parent):
    name = ".part-" + secrets.token_hex(16)
    fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=parent)
    try:
        with os.fdopen(fd, "wb") as file:
            yield name, file
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name, dir_fd=parent)


def file_digest(parent, name):
    try:
        fd = os.open(name, READ_FILE, dir_fd=parent)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as file:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("destination is not a regular file")
        digest = hashlib.sha256()
        for block in iter(lambda: file.read(CHUNK), b""):
            digest.update(block)
        return digest.hexdigest()


def recorded_digest(state, key):
    try:
        fd = os.open(key, READ_FILE, dir_fd=state)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as file:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("invalid mirror state")
        return file.read(65).decode("ascii")


def destination(parts):
    # Never let a downloaded artifact enter the client upload queue, including
    # on case-insensitive macOS volumes. Preserve its original relative path.
    prefix = "published" if parts[0].casefold() == "uploads" else "files"
    return [prefix, *parts[:-1]]


def publish(root, tmp, parts, digest):
    key = hashlib.sha256("/".join(parts).encode()).hexdigest()
    leaf = parts[-1]
    with directory(root, [".state"]) as state:
        try:
            with directory(root, destination(parts)) as dest:
                current = file_digest(dest, leaf)
                if current is None:
                    # Preserve a file created independently during this transfer.
                    os.link(tmp, leaf, src_dir_fd=root, dst_dir_fd=dest)
                elif current != digest:
                    if current != recorded_digest(state, key):
                        raise FileExistsError("local edits")
                    os.replace(tmp, leaf, src_dir_fd=root, dst_dir_fd=dest)
        except (OSError, ValueError):
            # If an existing local file or component conflicts, keep both versions.
            with directory(root, ["versions", digest, *parts[:-1]]) as versions:
                if file_digest(versions, leaf) != digest:
                    os.link(tmp, leaf, src_dir_fd=root, dst_dir_fd=versions)
            return
        with temporary(state) as (name, file):
            file.write(digest.encode("ascii"))
            file.flush()
            os.replace(name, key, src_dir_fd=state, dst_dir_fd=state)


def path_parts(path):
    if not isinstance(path, str):
        raise ValueError("invalid artifact path")
    path.encode("utf-8", "strict")
    parts = path.split("/")
    if any(
        not p
        or p.startswith(".")
        or "\\" in p
        or any(ord(c) < 32 or ord(c) == 127 for c in p)
        for p in parts
    ):
        raise ValueError("invalid artifact path")
    return parts


def receive(source, requests, host_root):
    while True:
        line = source.readline(65537)
        if not line:
            raise EOFError("server stream closed")
        if len(line) > 65536 or not line.endswith(b"\n"):
            raise ValueError("invalid artifact header")
        header = json.loads(line)
        if not isinstance(header, dict):
            raise ValueError("invalid artifact header")
        parts = path_parts(header.get("path"))
        size, digest, context = (
            header.get("size"),
            header.get("sha256"),
            header.get("context"),
        )
        if (
            type(size) is not int
            or size < 0
            or not isinstance(digest, str)
            or not DIGEST.fullmatch(digest)
        ):
            raise ValueError("invalid artifact metadata")
        if not isinstance(context, str) or not re.fullmatch(
            r"[a-z0-9_-]{1,64}", context
        ):
            raise ValueError("invalid context")
        with directory(host_root, [context]) as root:
            with directory(root, [".state"]) as state:
                key = hashlib.sha256("/".join(parts).encode()).hexdigest()
                previous = recorded_digest(state, key)
            try:
                with directory(root, destination(parts)) as dest:
                    current = file_digest(dest, parts[-1])
            except (OSError, ValueError):
                current = "conflict"
            skip = current == previous == digest
            if current is not None and current not in (digest, previous):
                with directory(root, ["versions", digest, *parts[:-1]]) as versions:
                    skip = file_digest(versions, parts[-1]) == digest
            requests.write(b"skip\n" if skip else b"get\n")
            requests.flush()
            if skip:
                continue
            with temporary(root) as (tmp, file):
                checksum = hashlib.sha256()
                remaining = size
                while remaining:
                    block = source.read(min(CHUNK, remaining))
                    if not block:
                        raise EOFError("incomplete artifact")
                    file.write(block)
                    checksum.update(block)
                    remaining -= len(block)
                if checksum.hexdigest() != digest:
                    raise ValueError("artifact checksum mismatch")
                file.flush()
                publish(root, tmp, parts, digest)


def run(host, transport):
    # Encode profile names rather than treating remote-controlled text as a local path.
    host_dir = quote(host, safe="@-_.")
    if len(host_dir) > 180 or host_dir in ("", ".", ".."):
        host_dir = "host-" + hashlib.sha256(host.encode()).hexdigest()
    home = os.open(os.path.expanduser("~"), os.O_RDONLY | os.O_DIRECTORY)
    try:
        with directory(home, ["mrassistant-artifacts", host_dir]) as root:
            # One connection per local mirror; concurrent sessions take over on exit.
            fcntl.flock(root, fcntl.LOCK_EX)
            delay = 2
            warned = False
            while True:
                started = time.monotonic()
                try:
                    with socket.socket(socket.AF_UNIX) as conn:
                        conn.connect(transport)
                        with (
                            conn.makefile("rb") as source,
                            conn.makefile("wb") as requests,
                        ):
                            receive(source, requests, root)
                    raise EOFError("Artifact stream closed")
                except (OSError, ValueError, EOFError) as error:
                    if not warned:
                        print(
                            f"Artifact mirror: {error}; retrying in background.",
                            file=sys.stderr,
                        )
                        warned = True
                if time.monotonic() - started >= 60:
                    delay = 2
                time.sleep(delay)
                delay = min(delay * 2, 60)
    finally:
        os.close(home)


def stop_on_disconnect():
    # Closing connect (even abnormally) releases the lifetime pipe. Interrupt a
    # blocked read so the partial file and the gateway connection are cleaned up.
    os.read(0, 1)
    os.kill(os.getpid(), signal.SIGINT)


if __name__ == "__main__":
    try:
        threading.Thread(target=stop_on_disconnect, daemon=True).start()
        if len(sys.argv) != 4 or sys.argv[2] != "--socket":
            raise ValueError("A local transport socket is required")
        run(sys.argv[1], sys.argv[3])
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError) as error:
        print(f"Artifact mirror unavailable: {error}", file=sys.stderr)
