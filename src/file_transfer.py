"""Handle one manual transfer or a mirrored upload over the caller's SSH channel."""

from contextlib import ExitStack
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import sys

DIR = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
CHUNK = 256 * 1024


def transfer_directory(stack, parent, name, create=False):
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
    fd = os.open(name, DIR, dir_fd=parent)
    stack.callback(os.close, fd)
    return fd


def copy_bytes(source, dest, length, digest=None):
    while length:
        data = source.read(min(length, CHUNK))
        if not data:
            raise ValueError("file transfer interrupted")
        dest.write(data)
        if digest is not None:
            digest.update(data)
        length -= len(data)


def matches(parent, name, size, expected):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("unsafe upload destination")
        if info.st_size != size:
            return False
        digest = hashlib.sha256()
        for block in iter(lambda: source.read(CHUNK), b""):
            digest.update(block)
        final = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if not os.path.samestat(info, final) or info.st_ctime_ns != final.st_ctime_ns:
            raise ValueError("upload destination changed")
        return digest.hexdigest() == expected


def upload_candidates(name):
    stem, dot, extension = name.rpartition(".")
    if not stem or not extension:
        stem, dot, extension = name, "", ""
    for number in range(1, 10000):
        yield name if number == 1 else f"{stem} ({number}){dot}{extension}"
    raise FileExistsError("no available upload filename")


def publish_upload(files, tmp, parent, name, size, expected):
    # Serialize only publication, through removal of the temporary link in
    # upload(). A concurrent retry must see the final inode with just one link.
    # The request's ExitStack closes the directory and releases this lock.
    fcntl.flock(parent, fcntl.LOCK_EX)
    for candidate in upload_candidates(name):
        try:
            os.link(tmp, candidate, src_dir_fd=files, dst_dir_fd=parent, follow_symlinks=False)
        except FileExistsError:
            if not matches(parent, candidate, size, expected):
                continue
        return candidate


def upload(files, parent, name, size, expected=None):
    if type(size) is not int or size < 0:
        raise ValueError("invalid upload length")
    digest = hashlib.sha256() if expected is not None else None
    # Incomplete transfers stay outside both artifacts/ and uploads/.
    tmp = ".upload-" + secrets.token_hex(16)
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=files)
    try:
        with os.fdopen(fd, "wb") as target:
            copy_bytes(sys.stdin.buffer, target, size, digest)
            if sys.stdin.buffer.read(1):
                raise ValueError("local file changed size during upload")
            if digest is not None:
                if digest.hexdigest() != expected:
                    raise ValueError("upload checksum mismatch")
                target.flush()
                os.fsync(target.fileno())
        if expected is None:
            os.link(tmp, name, src_dir_fd=files, dst_dir_fd=parent, follow_symlinks=False)
        else:
            name = publish_upload(files, tmp, parent, name, size, expected)
    finally:
        os.unlink(tmp, dir_fd=files)
        os.fsync(files)
        os.fsync(parent)
    if expected is None:
        print("ok", flush=True)
    else:
        print(json.dumps({"filename": name, "sha256": expected, "size": size}), flush=True)


def download(parent, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("expected a regular file with a single link")
        out = sys.stdout.buffer
        out.write(f"{info.st_size}\n".encode("ascii"))
        copy_bytes(source, out, info.st_size)
        final = os.fstat(fd)
        if (info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (
            final.st_size, final.st_mtime_ns, final.st_ctime_ns
        ):
            raise ValueError("file changed during download")
        out.flush()


def serve(root):
    line = sys.stdin.buffer.readline(64 * 1024)
    if not line.endswith(b"\n"):
        raise ValueError("incomplete or oversized file request")
    request = json.loads(line)
    op = request["op"]
    context = request["context"]
    if op not in ("put", "get", "upload") or not re.fullmatch(r"[a-z0-9_-]{1,64}", context):
        raise ValueError("invalid operation or context")
    expected = None
    if op == "upload":
        name, expected = request["filename"], request["sha256"]
        if (not isinstance(name, str) or not name.isprintable() or name.startswith(".") or "/" in name
                or len(name.encode("utf-8")) > 240 or "path" in request
                or not re.fullmatch(r"[0-9a-f]{64}", expected)):
            raise ValueError("invalid upload metadata")
        path = "uploads/" + name
    else:
        path = request["path"]
    parts = path.split("/")
    if (any(p in ("", ".", "..") for p in parts) or "\\" in path
            or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in path)):
        raise ValueError("expected a relative path within the context files directory")
    with ExitStack() as stack:
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, root_fd)
        contexts = transfer_directory(stack, root_fd, "contexts")
        ctx = transfer_directory(stack, contexts, context)
        if os.environ.get("MRASSISTANT_TRANSFER_SOCKET"):
            files = transfer_directory(stack, ctx, "files")
            authorize_files(ctx, files, context)
        else:
            marker = os.stat("AGENTS.md", dir_fd=ctx, follow_symlinks=False)
            if not stat.S_ISREG(marker.st_mode):
                raise ValueError("unknown or incomplete context")
            files = transfer_directory(stack, ctx, "files", create=op != "get")
        parent = files
        for component in parts[:-1]:
            parent = transfer_directory(stack, parent, component, create=op != "get")
            if os.environ.get("MRASSISTANT_TRANSFER_SOCKET"):
                owned(parent)
        if op != "get":
            upload(files, parent, parts[-1], request["size"], expected)
        else:
            download(parent, parts[-1])


if __name__ == "__main__":
    try:
        serve(sys.argv[1])
    except (OSError, ValueError, KeyError, TypeError) as error:
        sys.exit(f"file transfer: {error}")
