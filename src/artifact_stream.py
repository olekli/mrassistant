"""Write published context artifacts to the connected client's binary stream."""

from contextlib import contextmanager, ExitStack
import errno
import hashlib
import json
import os
import re
import select
import shutil
import stat
import sys
import tempfile

DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
CHUNK = 256 * 1024
# An item can vanish or become a symlink during enumeration.
SKIP = {errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EACCES, errno.EISDIR}


@contextmanager
def directory(parent, name):
    fd = os.open(name, DIRECTORY, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def visible_name(name):
    return (
        not name.startswith(".")
        and "\\" not in name
        and not any(ord(c) < 32 or ord(c) == 127 for c in name)
        and os.fsencode(name).decode("utf-8", "replace") == name
    )


def signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def publish(context, parent, name, path, previous, output, requests, verify):
    # Open relative to a pinned directory and validate the opened inode itself.
    fd = os.open(name, FILE, dir_fd=parent)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        os.close(fd)
        return None
    with os.fdopen(fd, "rb") as source:
        version = signature(info)
        if previous == version:
            return version
        # A concurrent change must never invalidate a header already on the wire.
        with tempfile.TemporaryFile() as snapshot:
            digest = hashlib.sha256()
            remaining = info.st_size
            while remaining:
                chunk = source.read(min(remaining, CHUNK))
                if not chunk:
                    return None
                snapshot.write(chunk)
                digest.update(chunk)
                remaining -= len(chunk)
            if signature(os.fstat(fd)) != version:
                return None
            if verify:
                verify()
            header = {"context": context, "path": path, "sha256": digest.hexdigest(), "size": info.st_size}
            output.write(json.dumps(header).encode("ascii") + b"\n")
            output.flush()
            request = requests.readline(6)
            if not request:
                raise EOFError
            if request == b"get\n":
                if verify:
                    verify()
                snapshot.seek(0)
                shutil.copyfileobj(snapshot, output, CHUNK)
                output.flush()
            elif request != b"skip\n":
                raise ValueError("invalid artifact stream response")
        return version


def scan(context, parent, prefix, previous, current, output, requests, verify):
    with os.scandir(parent) as entries:
        for entry in entries:
            name = entry.name
            if not visible_name(name):
                continue
            path = prefix + name
            try:
                if entry.is_dir(follow_symlinks=False):
                    with directory(parent, name) as child:
                        scan(context, child, path + "/", previous, current, output, requests, verify)
                elif entry.is_file(follow_symlinks=False):
                    version = publish(context, parent, name, path, previous.get(path), output, requests, verify)
                    if version is not None:
                        current[path] = version
            except OSError as error:
                if error.errno not in SKIP:
                    raise


def stream(root, output, requests=None):
    if requests is None:
        requests = sys.stdin.buffer
    # The configured data root is trusted. All lookups below it reject symlinks.
    with ExitStack() as stack:
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, root_fd)
        contexts = stack.enter_context(directory(root_fd, "contexts"))
        hangup = select.poll()
        hangup.register(output.fileno(), select.POLLERR | select.POLLHUP)
        hangup.register(requests.fileno(), select.POLLERR | select.POLLHUP)
        previous = {}
        while True:
            current = {}
            active = file_bindings() if os.environ.get("MRASSISTANT_TRANSFER_SOCKET") else None
            with os.scandir(contexts) as entries:
                for entry in entries:
                    context = entry.name
                    # Match contexts::validate_id and the context workspace marker.
                    if not re.fullmatch(r"[a-z0-9_-]{1,64}", context):
                        continue
                    try:
                        with directory(contexts, context) as ctx:
                            if active is not None:
                                if context not in active:
                                    continue
                                check_binding(ctx, active[context][0])
                            else:
                                marker = os.stat("AGENTS.md", dir_fd=ctx, follow_symlinks=False)
                                if not stat.S_ISREG(marker.st_mode):
                                    continue
                            with directory(ctx, "files") as files, directory(files, "artifacts") as artifacts:
                                if active is not None:
                                    owned(files)
                                    owned(artifacts)
                                current[context] = {}
                                def verify(ctx=ctx, context=context, binding=active and active[context]):
                                    try:
                                        verify_binding(ctx, context, *binding)
                                    except (OSError, ValueError, KeyError) as error:
                                        # A header may already be on the wire. Abort
                                        # instead of confusing a filename with file data.
                                        raise RuntimeError("Stale transfer") from error

                                scan(context, artifacts, "", previous.get(context, {}), current[context],
                                     output, requests, verify if active is not None else None)
                    except ValueError:
                        continue
                    except OSError as error:
                        if error.errno not in SKIP:
                            raise
            previous = current
            if hangup.poll(2000):
                return


if __name__ == "__main__":
    try:
        stream(sys.argv[1], sys.stdout.buffer)
    except EOFError:
        pass
    except BrokenPipeError:
        # Avoid a second flush when Python finalizes its buffered stdout.
        os._exit(0)
