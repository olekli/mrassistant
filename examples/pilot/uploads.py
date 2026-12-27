"""Upload stable, user-placed files from session drop folders through the selected transport."""

import contextlib
import fcntl
import hashlib
import json
import os
import re
import stat
import select
import socket
import subprocess
import tempfile
import threading
import time
import unicodedata
from pathlib import Path

from attachment_downloads import host_folder, mirror

CONTEXT = re.compile(r"[a-z][a-z0-9_-]{0,31}")
INTERVAL = 2
ERRORS = (OSError, ValueError, subprocess.SubprocessError, RecursionError)


def _signature(info):
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.getuid()
    ):
        return None
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def eligible_name(name: str) -> bool:
    """Apply the same leaf-name restrictions in the picker and watcher."""
    return (
        isinstance(name, str)
        and bool(name)
        and name.isprintable()
        and not name.startswith(".")
        and "/" not in name
        and "\\" not in name
        and len(unicodedata.normalize("NFC", name).encode()) <= 240
        and not name.lower().endswith(("~", ".part", ".partial", ".crdownload", ".tmp"))
    )


def _versions(folder):
    with os.scandir(folder) as entries:
        for entry in entries:
            name = entry.name
            if name.startswith(".") or not name.isprintable():
                continue
            try:
                version = _signature(entry.stat(follow_symlinks=False))
            except OSError:
                continue
            yield name, version if eligible_name(name) else None


@contextlib.contextmanager
def _folders(host, context, *, create):
    if not CONTEXT.fullmatch(context):
        raise ValueError("Invalid context name")
    with contextlib.ExitStack() as stack:

        def folder(parent, name):
            if create:
                return stack.enter_context(mirror.directory(parent, [name]))
            child = os.open(name, mirror.DIRECTORY, dir_fd=parent)
            stack.callback(os.close, child)
            return child

        root = os.open(Path.home(), mirror.DIRECTORY)
        stack.callback(os.close, root)
        for part in ("mrassistant-artifacts", host_folder(host), context):
            root = folder(root, part)
        receipts = folder(root, ".upload-receipts")
        files = folder(root, "files")
        initializing = create and not _receipt(receipts, "initialized", None)
        if initializing:
            # Serialize the first baseline with the picker. Release this
            # directory lock before any copying or network activity.
            fcntl.flock(files, fcntl.LOCK_EX)
        if create:
            try:
                os.mkdir("uploads", 0o700, dir_fd=files)
            except FileExistsError:
                pass
            else:
                # A file dropped as soon as the folder appears is new.
                _record(receipts, "initialized", ready=True)
        uploads = os.open("uploads", mirror.DIRECTORY, dir_fd=files)
        stack.callback(os.close, uploads)
        if initializing:
            _initialize(uploads, receipts)
            fcntl.flock(files, fcntl.LOCK_UN)
        yield uploads, receipts


def _receipt(folder, key, version):
    try:
        fd = os.open(key, mirror.READ_FILE, dir_fd=folder)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "rb") as file:
        if _signature(os.fstat(fd)) is None:
            raise ValueError("Invalid upload receipt")
        data = json.loads(file.read(4096))
        if isinstance(data, dict) and data.get("version") == version:
            return data
        return {}


def _record(folder, key, **data):
    with mirror.temporary(folder) as (tmp, file):
        file.write(json.dumps(data).encode("ascii"))
        file.flush()
        os.replace(tmp, key, src_dir_fd=folder, dst_dir_fd=folder)


def _key(name):
    return hashlib.sha256(name.encode()).hexdigest()


def _initialize(folder, receipts):
    # Before uploads existed, artifacts could already have populated this
    # folder, including locally edited copies. Leave those revisions alone.
    if _receipt(receipts, "initialized", None):
        return
    for name, version in _versions(folder):
        if version:
            _record(receipts, _key(name), version=version, status="pre-existing")
    _record(receipts, "initialized", ready=True)


def _check_file(folder, name, version):
    if (
        not version
        or _signature(os.stat(name, dir_fd=folder, follow_symlinks=False)) != version
    ):
        raise ValueError("File changed or is no longer eligible. Select it again.")


def _copy_version(folder, name, version, target, *, checksum=None, stop=None):
    _check_file(folder, name, version)
    with os.fdopen(os.open(name, mirror.READ_FILE, dir_fd=folder), "rb") as source:
        if _signature(os.fstat(source.fileno())) != version:
            raise ValueError("File changed. Select it again.")
        remaining = version[2]
        while remaining:
            chunk = source.read(min(mirror.CHUNK, remaining))
            if not chunk or (stop is not None and stop.is_set()):
                raise ValueError("Interrupted file copy.")
            target.write(chunk)
            if checksum is not None:
                checksum.update(chunk)
            remaining -= len(chunk)
    _check_file(folder, name, version)


def _copy_name(name, number):
    if number == 1:
        return name
    stem, dot, extension = name.rpartition(".")
    suffix = f" ({number})"
    if (
        not stem
        or not extension
        or len((stem[0] + suffix + dot + extension).encode()) > 240
    ):
        stem, dot, extension = name, "", ""
    tail = suffix + dot + extension
    # Keep a complete UTF-8 stem and leave room for the numbering.
    return stem.encode()[: 240 - len(tail.encode())].decode("utf-8", "ignore") + tail


def stage_upload(host: str, context: str, source: Path, version: list) -> str:
    """Queue one selected revision locally. Only the normal watcher can send it."""
    if not eligible_name(source.name) or ".." in source.parts:
        raise ValueError(
            "Choose a visible file with a supported name of at most 240 UTF-8 bytes."
        )
    with contextlib.ExitStack() as stack:
        # Pin every component, including the folder the picker displayed.
        parent = os.open(source.anchor or ".", mirror.DIRECTORY)
        stack.callback(os.close, parent)
        parents = source.parent.parts
        for part in parents[1:] if source.anchor else parents:
            parent = os.open(part, mirror.DIRECTORY, dir_fd=parent)
            stack.callback(os.close, parent)
        _check_file(parent, source.name, version)
        folder, receipts = stack.enter_context(_folders(host, context, create=True))
        if os.path.samestat(os.fstat(parent), os.fstat(folder)):
            # Opt in this file alone, even if it predates the uploader.
            # Use the directory's spelling on case-insensitive filesystems.
            fcntl.flock(folder, fcntl.LOCK_EX)
            for name, current in _versions(folder):
                if current == version:
                    key = _key(name)
                    if _receipt(receipts, key, version).get("status") == "pre-existing":
                        _check_file(folder, name, version)
                        _record(receipts, key, version=version, status="pending")
                    return name
            raise ValueError("File changed. Select it again.")

        with mirror.temporary(folder) as (tmp, target):
            _copy_version(parent, source.name, version, target)
            target.flush()
            os.fsync(target.fileno())
            _check_file(parent, source.name, version)
            _check_file(folder, tmp, _signature(os.fstat(target.fileno())))
            name = unicodedata.normalize("NFC", source.name)
            for number in range(1, 10000):
                candidate = _copy_name(name, number)
                try:
                    os.link(
                        tmp,
                        candidate,
                        src_dir_fd=folder,
                        dst_dir_fd=folder,
                        follow_symlinks=False,
                    )
                except FileExistsError:
                    continue
                return candidate
            raise FileExistsError(
                "No unused upload filename. Rename the file and try again."
            )


def upload_receipt(host, context, name) -> dict:
    """Read only the server acknowledgement for the file currently on disk."""
    if not eligible_name(name):
        raise ValueError("Invalid upload filename.")
    try:
        with _folders(host, context, create=False) as (folder, receipts):
            version = _signature(os.stat(name, dir_fd=folder, follow_symlinks=False))
            if version is None:
                return {}
            record = _receipt(receipts, _key(name), version)
            if not record and not name.isascii():
                # macOS may return a decomposed spelling during scandir.
                for actual, current in _versions(folder):
                    if current == version:
                        record = _receipt(receipts, _key(actual), version)
                        break
            if record.get("status") == "uploaded":
                target = record.get("filename")
                if not _destination(unicodedata.normalize("NFC", name), target):
                    raise ValueError("Invalid upload receipt")
                if (
                    _signature(os.stat(name, dir_fd=folder, follow_symlinks=False))
                    == version
                ):
                    return {"status": "uploaded", "filename": target}
    except FileNotFoundError:
        pass
    return {}


def _gateway_send(path, snapshot, stop):
    deadline = time.monotonic() + 600

    def wait(reading):
        while not stop.is_set() and time.monotonic() < deadline:
            r, w, _ = select.select(
                [conn] if reading else [], [] if reading else [conn], [], 0.1
            )
            if r or w:
                return
        raise TimeoutError("Upload interrupted")

    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(1)
        conn.connect(str(path))
        conn.setblocking(False)
        while chunk := snapshot.read(mirror.CHUNK):
            pending = memoryview(chunk)
            while pending:
                wait(False)
                try:
                    sent = conn.send(pending)
                except BlockingIOError:
                    continue
                if sent == 0:
                    raise OSError("Upload interrupted")
                pending = pending[sent:]
        conn.shutdown(socket.SHUT_WR)
        line = bytearray()
        while len(line) < 4096:
            wait(True)
            try:
                reply = conn.recv(4096 - len(line))
            except BlockingIOError:
                continue
            if not reply:
                break
            line.extend(reply)
            if b"\n" in reply:
                if line.endswith(b"\n"):
                    return json.loads(line)
                break
        raise OSError("Upload unconfirmed")


def _destination(name, actual):
    if actual == name:
        return True
    stem, dot, extension = name.rpartition(".")
    if not stem or not extension:
        stem, dot, extension = name, "", ""
    suffix = re.escape(dot + extension)
    return (
        isinstance(actual, str)
        and re.fullmatch(
            re.escape(stem) + r" \(([2-9]|[1-9][0-9]{1,3})\)" + suffix, actual
        )
        is not None
    )


def _transfer(context, folder, name, version, stop, transport):
    # Capture one revision before contacting the gateway. Replacing the source during
    # the copy must never publish a mixture of two versions.
    size = version[2]
    remote = unicodedata.normalize("NFC", name)
    request = dict(
        op="upload", context=context, filename=remote, size=size, sha256="0" * 64
    )
    with tempfile.TemporaryFile() as snapshot:
        snapshot.seek(len(json.dumps(request)) + 1)
        checksum = hashlib.sha256()
        _copy_version(folder, name, version, snapshot, checksum=checksum, stop=stop)
        request["sha256"] = checksum.hexdigest()
        snapshot.seek(0)
        snapshot.write(json.dumps(request).encode("ascii") + b"\n")
        snapshot.seek(0)
        ack = _gateway_send(transport, snapshot, stop)
    if (
        not isinstance(ack, dict)
        or ack.get("sha256") != request["sha256"]
        or type(ack.get("size")) is not int
        or ack["size"] != size
        or not _destination(remote, ack.get("filename"))
    ):
        raise ValueError("Invalid upload acknowledgement")
    return ack


def _scan(host, context, previous, stop, transport):
    """Wait for two identical observations. Retry failures per file."""
    current = {}
    with _folders(host, context, create=True) as (folder, receipts):
        # Only senders take this lock. The picker can queue another file
        # while an earlier transfer is waiting for the gateway.
        fcntl.flock(receipts, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for name, version in _versions(folder):
            if stop.is_set():
                break
            if version is None:
                continue
            key = _key(name)
            old, retry_at, delay = previous.get(name, (None, 0, 0))
            if old != version:
                current[name] = (version, 0, 0)
                continue
            if time.monotonic() < retry_at:
                current[name] = previous[name]
                continue
            try:
                status = _receipt(receipts, key, version).get("status")
                if status == "pre-existing":
                    # The picker may opt in this revision without editing it.
                    current[name] = (version, 0, 0)
                    continue
                if status != "uploaded":
                    ack = _transfer(context, folder, name, version, stop, transport)
                    _record(
                        receipts,
                        key,
                        version=version,
                        status="uploaded",
                        filename=ack["filename"],
                        sha256=ack["sha256"],
                    )
                current[name] = (version, float("inf"), 0)
            except ERRORS:
                delay = min(60, max(5, delay * 2))
                current[name] = (version, time.monotonic() + delay, delay)
    return current


@contextlib.contextmanager
def background_uploads(host, contexts, refresh=None, *, transport):
    """Only a live server with scoped session tools advertises upload contexts."""
    if refresh is None and not (
        isinstance(contexts, list)
        and 1 <= len(contexts) <= 32
        and all(isinstance(c, str) and CONTEXT.fullmatch(c) for c in contexts)
    ):
        yield
        return
    stop = threading.Event()

    def run():
        state = {context: {} for context in (contexts or [])} if not refresh else {}
        while not stop.is_set():
            if refresh:
                try:
                    current = refresh()
                    if not (
                        isinstance(current, list)
                        and len(current) <= 32
                        and all(
                            isinstance(c, str) and CONTEXT.fullmatch(c) for c in current
                        )
                    ):
                        raise ValueError("Invalid upload registry")
                    state = {c: state.get(c, {}) for c in current}
                except ERRORS + (KeyError, TypeError):
                    stop.wait(INTERVAL)
                    continue
            for context, previous in state.items():
                if stop.is_set():
                    return
                # A blocked directory or another running client must not hold
                # up other contexts, session downloads, or the interactive UI.
                with contextlib.suppress(*ERRORS):
                    state[context] = _scan(host, context, previous, stop, transport)
            stop.wait(INTERVAL)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join(timeout=1)


def upload_status(host, context):
    """Show receipts for the files here now, without initiating transfers."""
    try:
        with _folders(host, context, create=False) as (folder, receipts):
            print(
                Path.home()
                / "mrassistant-artifacts"
                / host_folder(host)
                / context
                / "files/uploads"
            )
            rows = sorted(_versions(folder))
            if not rows:
                print("No files.")
            for name, version in rows:
                if version is None:
                    print("skipped", name)
                    continue
                record = _receipt(receipts, _key(name), version)
                target = record.get("filename")
                if record.get("status") == "uploaded" and isinstance(target, str):
                    print(
                        "uploaded",
                        name,
                        "→",
                        target if target.isprintable() else repr(target),
                    )
                elif record.get("status") == "pre-existing":
                    print("kept local", name)
                else:
                    print("unconfirmed", name)
    except FileNotFoundError:
        print("No upload folder. Open the app with a session-enabled context first.")
        return 1
    return 0
