"""One WASI CPython process per explicitly selected upload. No native fallback."""

import os
import platform
import resource
import subprocess
import sys
from pathlib import Path
from threading import BoundedSemaphore

RUNTIME = Path("/opt/upload-python")
MAX_INPUT = 10 * 1024 * 1024
MAX_CODE = 8000
MAX_TEXT = 12_000
MAX_OUTPUT = 4 * MAX_TEXT
MEMORY = 96 * 1024 * 1024
FUEL = 2_000_000_000
TIMEOUT = 4
_SLOTS = BoundedSemaphore(2)


def _engine(wasmtime):
    # Same configuration for image compilation and deserialization. Use
    # the architecture baseline, independent of the build machine's CPU.
    config = wasmtime.Config()
    config.target = f"{platform.machine()}-unknown-linux-gnu"
    config.consume_fuel = True
    config.parallel_compilation = False
    config.memory_reservation = MEMORY
    config.memory_may_move = False
    config.memory_guard_size = 65536
    return wasmtime.Engine(config)


def _worker(runtime, size):
    # This process has a private stdin pipe and a bounded anonymous stdout
    # file. The only directory visible inside WASI is the packaged stdlib.
    for kind, limit in (
        (resource.RLIMIT_AS, 384 * 1024 * 1024),
        (resource.RLIMIT_CORE, 0),
        (resource.RLIMIT_CPU, 3),
        (resource.RLIMIT_FSIZE, MAX_OUTPUT + 1),
        (resource.RLIMIT_NOFILE, 64),
    ):
        resource.setrlimit(kind, (limit, limit))

    # Keep source out of process arguments. Unbuffered reads leave exactly
    # the original upload on fd 0 for the interpreter inside WebAssembly.
    source = bytearray()
    while len(source) < size:
        chunk = os.read(0, size - len(source))
        if not chunk:
            raise ValueError("Incomplete decoder")
        source.extend(chunk)

    sys.path.insert(0, str(runtime))
    import wasmtime

    engine = _engine(wasmtime)
    # A serialized module contains native machine code. Only load the trusted
    # image artifact, never a path or a module supplied by a session.
    module = wasmtime.Module.deserialize_file(engine, str(runtime / "python.cwasm"))
    wasi = wasmtime.WasiConfig()
    wasi.preopen_dir(str(runtime / "lib"), "/usr/local/lib", fs_mutable=False)
    wasi.inherit_stdin()
    wasi.inherit_stdout()
    wasi.argv = [
        "/usr/local/bin/python", "-ISB", "-c",
        "import sys\ndata = sys.stdin.buffer.read()\n" + source.decode("utf-8"),
    ]
    with wasmtime.Store(engine) as store:
        store.set_wasi(wasi)
        store.set_limits(memory_size=MEMORY, instances=1, memories=1, tables=1)
        store.set_fuel(FUEL)
        linker = wasmtime.Linker(engine)
        linker.define_wasi()
        instance = linker.instantiate(store, module)
        instance.exports(store)["_start"](store)


def run(data: bytes, code: str) -> dict:
    if type(data) is not bytes or len(data) > MAX_INPUT:
        return {"problem": "Upload decoding requires at most 10 MiB."}
    if type(code) is not str or not code.strip() or len(code) > MAX_CODE or "\0" in code:
        return {"problem": "Provide Python source of at most 8000 UTF-8 bytes."}
    try:
        source = code.encode("utf-8")
    except UnicodeError:
        source = b""
    if not 0 < len(source) <= MAX_CODE:
        return {"problem": "Provide Python source of at most 8000 UTF-8 bytes."}
    if not (RUNTIME / "python.cwasm").is_file() or not hasattr(os, "memfd_create"):
        return {"problem": "Isolated Python decoding is unavailable."}
    # The mailbox server is threaded. Do not accumulate a queue of uploads
    # waiting for a worker or let concurrent requests exhaust the container.
    if not _SLOTS.acquire(blocking=False):
        return {"problem": "Upload decoding is busy. Please retry."}
    failed = {"problem": "Isolated Python decoding failed or exceeded its limits."}
    try:
        # A memfd lets the kernel bound stdout even for repeated large writes.
        # No script, upload, or result is persisted to the filesystem.
        with os.fdopen(os.memfd_create("decoder-output"), "rb") as output:
            result = subprocess.run(
                [sys.executable, "-ISB", str(Path(__file__).resolve()), str(RUNTIME), str(len(source))],
                input=source + data,
                stdout=output,
                stderr=subprocess.DEVNULL,
                env={"MALLOC_ARENA_MAX": "1", "TOKIO_WORKER_THREADS": "1"},
                cwd="/",
                timeout=TIMEOUT,
            )
            output.seek(0)
            raw = output.read(MAX_OUTPUT + 1)
    except (OSError, subprocess.TimeoutExpired):
        return failed
    finally:
        _SLOTS.release()
    if result.returncode and len(raw) <= MAX_OUTPUT:
        return failed
    text = raw[:MAX_OUTPUT].decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(c for c in text if c in "\t\n" or c.isprintable())
    return {"text": text[:MAX_TEXT], "truncated": len(raw) > MAX_OUTPUT or len(text) > MAX_TEXT}


if __name__ == "__main__":
    _worker(Path(sys.argv[1]), int(sys.argv[2]))
