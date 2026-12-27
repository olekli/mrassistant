"""Resident, private upload and published-file listener.

Embedded after transfer_registry, file_transfer and artifact_stream by the mail
runtime. This socket cannot dispatch the legacy file-transfer put/get methods.
"""

import socketserver
import struct
import threading
import unicodedata


def unique_object(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Duplicate field")
    return result


def validated_upload(raw):
    record = json.loads(raw, object_pairs_hook=unique_object)
    if not isinstance(record, dict) or set(record) != {"file", "workspace", "revision", "transfer"}:
        raise ValueError("Invalid publication")
    file = record["file"]
    if not isinstance(file, dict) or set(file) != {"op", "context", "filename", "size", "sha256"}:
        raise ValueError("Invalid upload header")
    workspace, revision = record["workspace"], record["revision"]
    context, name, size, expected = file["context"], file["filename"], file["size"], file["sha256"]
    if (
        file["op"] != "upload"
        or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", context)
        or type(size) is not int
        or not 0 <= size <= 512 * 1024 * 1024
        or not re.fullmatch(r"[0-9a-f]{64}", expected)
        or not isinstance(name, str)
        or not name
        or not name.isprintable()
        or name.startswith(".")
        or "/" in name
        or "\\" in name
        or len(name.encode()) > 240
        or unicodedata.normalize("NFC", name) != name
        or type(revision) is not int
        or revision < 1
        or str(uuid.UUID(workspace)) != workspace
    ):
        raise ValueError("Invalid upload")
    identity = hashlib.sha256()
    for part in (workspace, str(revision), context, name, str(size), expected):
        identity.update(part.encode() + b"\0")
    if record["transfer"] != identity.hexdigest():
        raise ValueError("Wrong upload identity")
    return context, workspace, revision, name, size, expected, record["transfer"]


def receipt_name(stage, record):
    try:
        fd = os.open(record, FILE, dir_fd=stage)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as source:
        info = owned(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 1 <= info.st_size <= 255:
            raise ValueError("Invalid receipt")
        actual = source.read(256).decode()
    if not visible_name(actual) or "/" in actual:
        raise ValueError("Invalid receipt filename")
    return actual


def reserve_name(stage, intent, target, name, size, expected):
    for candidate in upload_candidates(name):
        try:
            if not matches(target, candidate, size, expected):
                continue
        except FileNotFoundError:
            pass
        pending = "receipt-" + secrets.token_hex(16)
        try:
            fd = os.open(pending, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=stage)
            with os.fdopen(fd, "wb") as file:
                file.write(candidate.encode())
                file.flush()
                os.fsync(fd)
            os.replace(pending, intent, src_dir_fd=stage, dst_dir_fd=stage)
            os.fsync(stage)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(pending, dir_fd=stage)
        return candidate


def publish_once(stage, tmp, target, name, size, expected, identity):
    # The uploads directory lock serializes HTTPS and SSH publication. Keep the
    # chosen name durable *before* linking: a crash or ENOSPC after publication
    # must never cause a retry to create a second file under a newly free name.
    receipt = "received-" + identity
    actual = receipt_name(stage, receipt)
    if actual is not None:
        if not matches(target, actual, size, expected):
            raise ValueError("Previously received upload has changed")
        return actual

    intent = "intent-" + identity
    actual = receipt_name(stage, intent) or reserve_name(
        stage, intent, target, name, size, expected
    )
    with suppress(FileExistsError):
        os.link(tmp, actual, src_dir_fd=stage, dst_dir_fd=target, follow_symlinks=False)
    os.fsync(target)
    os.unlink(tmp, dir_fd=stage)
    os.fsync(stage)
    if not matches(target, actual, size, expected):
        raise ValueError("Upload not verified")
    os.replace(intent, receipt, src_dir_fd=stage, dst_dir_fd=stage)
    os.fsync(stage)
    return actual


def receive_upload(root, raw, source):
    context, workspace, revision, name, size, expected, identity = validated_upload(raw)
    with ExitStack() as stack:
        root_fd = os.open(root, DIR)
        stack.callback(os.close, root_fd)
        contexts = transfer_directory(stack, root_fd, "contexts")
        ctx = transfer_directory(stack, contexts, context)
        verify_binding(ctx, context, workspace, revision)
        files = transfer_directory(stack, ctx, "files")
        owned(files)
        target = transfer_directory(stack, files, "uploads", create=True)
        stage = transfer_directory(stack, files, ".gateway-uploads", create=True)
        owned(target)
        owned(stage)
        os.fsync(files)
        tmp = "part-" + secrets.token_hex(16)
        digest = hashlib.sha256()
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=stage)
        try:
            with os.fdopen(fd, "wb") as output:
                copy_bytes(source, output, size, digest)
                if (
                    source.read(9) != b"MRA1 END\n"
                    or source.read(1)
                    or digest.hexdigest() != expected
                ):
                    raise ValueError("Incomplete upload")
                output.flush()
                os.fsync(fd)
            fcntl.flock(target, fcntl.LOCK_EX)
            # Repeat registry and path checks after the stream and publication lock.
            verify_binding(ctx, context, workspace, revision)
            for parent, leaf, opened in (
                (contexts, context, ctx),
                (ctx, "files", files),
                (files, "uploads", target),
                (files, ".gateway-uploads", stage),
            ):
                if not os.path.samestat(
                    os.stat(leaf, dir_fd=parent, follow_symlinks=False), owned(opened)
                ):
                    raise ValueError("Destination moved")
            actual = publish_once(stage, tmp, target, name, size, expected, identity)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(tmp, dir_fd=stage)
            os.fsync(stage)
        return dict(filename=actual, sha256=expected, size=size, transfer=identity)


class FileRequest(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            self.request.settimeout(30)
            _, uid, _ = struct.unpack(
                "3i", self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            )
            if uid != os.geteuid():
                return
            raw = self.rfile.readline(4096)
            if not raw.endswith(b"\n"):
                return
            if raw == b"ARTIFACTS\n":
                self.request.settimeout(120)
                stream(self.server.root, self.wfile, self.rfile)
            else:
                reply = receive_upload(self.server.root, raw, self.rfile)
                self.wfile.write(json.dumps(reply).encode("ascii") + b"\n")
        except (OSError, EOFError, ValueError, KeyError, TypeError, RuntimeError, AttributeError):
            return


class FileServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def process_request(self, request, address):
        if not self.capacity.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except Exception:
            self.capacity.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.capacity.release()

    def handle_error(self, request, client_address):
        print("File connection interrupted", file=sys.stderr)


def cleanup_staging(root):
    # Only the single supervised listener owns these private partials.
    with ExitStack() as outer:
        rootfd = os.open(root, DIR)
        outer.callback(os.close, rootfd)
        contexts = transfer_directory(outer, rootfd, "contexts")
        for context, (workspace, _) in file_bindings().items():
            if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", context):
                continue
            try:
                with ExitStack() as stack:
                    ctx = transfer_directory(stack, contexts, context)
                    check_binding(ctx, workspace)
                    files = transfer_directory(stack, ctx, "files")
                    owned(files)
                    stage = transfer_directory(stack, files, ".gateway-uploads")
                    owned(stage)
                    for name in os.listdir(stage):
                        if re.fullmatch(r"(part|receipt)-[0-9a-f]{32}", name):
                            os.unlink(name, dir_fd=stage)
                    os.fsync(stage)
            except (OSError, ValueError):
                continue


def gateway_files(root, path):
    if (
        not TRANSFER_SOCKET
        or not os.path.isabs(path)
        or not stat.S_ISDIR(os.lstat(os.path.dirname(path)).st_mode)
    ):
        raise ValueError("Require a private file socket and state registry")
    os.umask(0o077)
    with open(path + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if os.path.lexists(path):
            if not stat.S_ISSOCK(os.lstat(path).st_mode):
                raise ValueError("Unsafe socket")
            os.unlink(path)
        # The state registry and transfer directory may still be starting.
        # Fail closed until both can supply the authoritative bindings.
        import time
        for attempt in range(90):
            try:
                cleanup_staging(root)
                break
            except (FileNotFoundError, ConnectionError):
                if attempt==89:
                    raise
                time.sleep(1)
        with FileServer(path, FileRequest) as server:
            server.root = root
            server.capacity = threading.BoundedSemaphore(8)
            server.serve_forever()


if __name__ == "mra_gateway_files":
    try:
        gateway_files(sys.argv[1], sys.argv[2])
    except Exception:
        sys.exit("File listener unavailable")
