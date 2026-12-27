"""Receive explicit session attachment requests over the reader's private tunnel."""

import base64
import contextlib
import errno
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import socket
import stat
import threading
import time
import unicodedata
import uuid
from pathlib import Path
from urllib.parse import quote

# The installed launcher bundles the helper alongside this file. Never search
# the user's working directory for code when running from a checkout.
_script = Path(__file__).resolve().with_name("artifact_mirror.py")
if not _script.is_file():
    _script = _script.parents[2] / "src/session/artifact_mirror.py"
_spec = importlib.util.spec_from_file_location("artifact_mirror", _script)
mirror = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mirror)

MAX_FRAME = 16 * 1024 * 1024
MAX_ATTACHMENT = 10 * 1024 * 1024
DOWNLOAD_ERRORS = (OSError, ValueError, TypeError, KeyError, RecursionError)


def _rpc(path, op, **args):
    envelope = {"version": 7, "request": {"op": op, **args}}
    with socket.socket(socket.AF_UNIX) as stream:
        stream.settimeout(30)
        stream.connect(str(path))
        stream.sendall(json.dumps(envelope).encode() + b"\n")
        with stream.makefile("rb") as reader:
            data = reader.readline(MAX_FRAME)
    if not data.endswith(b"\n"):
        raise ValueError("Incomplete download response")
    reply = json.loads(data)
    if (
        not isinstance(reply, dict)
        or reply.get("version") != 7
        or "error" in reply
        or "result" not in reply
    ):
        raise ValueError("Attachment service unavailable")
    return reply["result"]


def _write(parent, name, data):
    # Publish a complete private file only if no other writer got there first.
    with mirror.temporary(parent) as (tmp, file):
        file.write(data)
        file.flush()
        os.fsync(file.fileno())
        os.link(tmp, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)


def host_folder(host):
    """Match the profile encoding used by the artifact mirror."""
    host_dir = quote(host, safe="@-_.")
    if len(host_dir) > 180 or host_dir in ("", ".", ".."):
        return "host-" + hashlib.sha256(host.encode()).hexdigest()
    return host_dir


def numbered_name(filename, copy):
    """Keep the original filename for copy 1, then number before the last suffix."""
    # macOS can return decomposed accents for names from an earlier download.
    label = unicodedata.normalize("NFC", filename)
    if (
        not re.fullmatch(r"[\w .()+-]+", label)
        or label.strip(" .-") != label
        or len(label.encode()) > 180
        or type(copy) is not int
        or not 1 <= copy <= 9999
    ):
        raise ValueError("Invalid attachment name or copy number")
    if copy == 1:
        return filename
    stem, dot, extension = filename.rpartition(".")
    if not stem or not extension:
        stem, dot, extension = filename, "", ""
    return f"{stem} ({copy}){dot}{extension}"


def save_attachment(directory_fd, filename, data, digest):
    """Return (filename, copy number) after saving or reusing identical bytes."""
    if len(data) > MAX_ATTACHMENT or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Invalid attachment size or checksum")
    for copy in range(1, 10000):
        name = numbered_name(filename, copy)
        try:
            existing = mirror.file_digest(directory_fd, name)
            if existing is None:
                try:
                    _write(directory_fd, name, data)
                    return name, copy
                except FileExistsError:
                    # A second reader may have just published the same file.
                    existing = mirror.file_digest(directory_fd, name)
            if existing == digest:
                return name, copy
        except ValueError as error:
            raise FileExistsError("Unexpected local file type") from error
    raise FileExistsError("No unused attachment filename")


def _save(root, result):
    context = result["context"]
    token = result["attachment_id"]
    filename = result["filename"]
    digest = result["sha256"]
    size = result["size"]
    encoded = result["data"]
    if (
        not re.fullmatch(r"[a-z0-9_-]{1,64}", context)
        or not mirror.DIGEST.fullmatch(token)
        or not mirror.DIGEST.fullmatch(digest)
        or type(size) is not int
        or not 0 <= size <= MAX_ATTACHMENT
        or not isinstance(encoded, str)
        or len(encoded) != 4 * ((size + 2) // 3)
    ):
        raise ValueError("Invalid attachment metadata")
    data = base64.b64decode(encoded, validate=True)
    if len(data) != size:
        raise ValueError("Attachment size mismatch")
    parts = [context, "files", "attachments"]
    with mirror.directory(root, parts) as dest:
        name, copy = save_attachment(dest, filename, data, digest)
    return Path(*parts, name), copy


def _reason(error):
    # Never transmit exception text, local paths or details of the laptop.
    if not isinstance(error, OSError):
        return "integrity"
    if isinstance(error, PermissionError) or error.errno == errno.EROFS:
        return "permissions"
    if error.errno in (errno.ENOSPC, errno.EDQUOT):
        return "no_space"
    if isinstance(error, (FileExistsError, NotADirectoryError, IsADirectoryError)) or (
        error.errno == errno.ELOOP
    ):
        return "conflict"
    return "storage"


def _receipt(pending, key):
    # Read one byte beyond the longest valid record to detect truncation.
    # Older clients saved the digest alone. Don't guess their destination.
    try:
        fd = os.open(key, mirror.READ_FILE, dir_fd=pending)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise FileExistsError("Unexpected receipt file type")
        record = re.fullmatch(rb"([a-f0-9]{64})(?::([1-9][0-9]{0,3}))?", file.read(70))
    if not record:
        raise ValueError("Invalid download receipt")
    return record[1].decode("ascii"), int(record[2]) if record[2] else None


def download_pending(socket_path, host, home=None, *, retries=None):
    """Run one polling cycle. Return the new paths after verifying local storage."""
    queue = _rpc(socket_path, "attachment_downloads")
    if not isinstance(queue, dict):
        raise ValueError("Invalid attachment queue")
    receipts = queue.get("receipts") is True
    jobs = queue["items"]
    if not isinstance(jobs, list) or len(jobs) > 64:
        raise ValueError("Invalid attachment queue")
    keys = []
    for job in jobs:
        key = job.get("id") if isinstance(job, dict) else None
        # A malformed ID must not become a local path, be echoed in a report,
        # or prevent collecting unrelated valid requests in this batch.
        if isinstance(key, str) and len(key) == 36:
            with contextlib.suppress(ValueError):
                if str(uuid.UUID(key)) == key and key not in keys:
                    keys.append(key)

    # Back off expensive transfers individually. New jobs still run on the
    # next poll, even if a different destination has been blocked for hours.
    if retries is not None:
        for stale in retries.keys() - set(keys):
            del retries[stale]
        now = time.monotonic()
        keys = [key for key in keys if key not in retries or retries[key][0] <= now]
    if not keys:
        return []

    def failed(key, reason):
        if retries is not None:
            delay = min(60, retries.get(key, (0, 2.5))[1] * 2)
            retries[key] = time.monotonic() + delay, delay
        if receipts:
            with contextlib.suppress(*DOWNLOAD_ERRORS):
                _rpc(socket_path, "attachment_failed", id=key, reason=reason)

    host_dir = host_folder(host)
    folders = ["mrassistant-artifacts", host_dir]
    home = Path.home() if home is None else Path(home)
    paths = []
    with contextlib.ExitStack() as stack:
        try:
            fd = os.open(home, mirror.DIRECTORY)
            stack.callback(os.close, fd)
            root = stack.enter_context(mirror.directory(fd, folders))
            pending = stack.enter_context(mirror.directory(root, [".attachment-receipts"]))
            fcntl.flock(pending, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return []  # Another open reader is already handling these downloads.
        except OSError as error:
            for key in keys:
                failed(key, _reason(error))
            return []
        for key in keys:
            try:
                saved = _receipt(pending, key)
                if saved is not None:
                    digest, copy = saved
                else:
                    try:
                        result = _rpc(socket_path, "attachment_fetch", id=key)
                    except DOWNLOAD_ERRORS:
                        failed(key, "transfer")
                        continue
                    relative, copy = _save(root, result)
                    digest = result["sha256"]
                    paths.append(home.joinpath(*folders, relative))
                    marker = f"{digest}:{copy}" if receipts else digest
                    # A marker is only a retry optimization. Even if writing
                    # it fails after a verified save, still try the ACK.
                    with contextlib.suppress(OSError):
                        _write(pending, key, marker.encode("ascii"))
                        saved = digest, copy
            except DOWNLOAD_ERRORS as error:
                failed(key, _reason(error))
                continue

            ack = {"id": key, "sha256": digest}
            if receipts and copy is not None:
                ack["destination"] = {"host": host_dir, "copy": copy}
            # A lost ACK is not a failed save. Retry just the ACK next time.
            with contextlib.suppress(*DOWNLOAD_ERRORS):
                _rpc(socket_path, "attachment_received", **ack)
                if saved is not None:
                    os.unlink(key, dir_fd=pending)
    return paths


@contextlib.contextmanager
def background_downloads(socket_path, host):
    """Keep downloads independent of pane switches and the active provider."""
    stop = threading.Event()

    def run():
        delay = 2.5
        retries = {}
        while not stop.is_set():
            try:
                download_pending(socket_path, host, retries=retries)
                delay = 2.5
            except DOWNLOAD_ERRORS:
                # Leave the terminal to the reader. Pending transfers survive
                # disconnects and versions without download support.
                delay = min(delay * 2, 60)
            stop.wait(delay)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join(timeout=0.1)
