"""Login-free supervisor and the manager's three fixed exec operations."""

from __future__ import annotations

import asyncio
import fcntl
import os
import pty
import resource
import select
import signal
import struct
import subprocess
import sys
import termios
import time
import threading
from pathlib import Path
from zoneinfo import ZoneInfo

from mra_sessions.common import (
    COORDINATOR,
    IDENTITY,
    PROVIDERS,
    Fault,
    Remote,
    atomic,
    decode,
    digest,
    encode,
    fields,
    require,
    tls,
)
from mra_sessions.identity import ec, key_bytes, request

HERE = Path("/opt/session")
TM = ["tmux", "-S", str(IDENTITY / "tmux"), "-f", str(HERE / "tmux.conf")]
HOME = IDENTITY / "home"
BEGIN = "<!-- mrassistant:start "
END = "<!-- mrassistant:end -->"


def instructions(path, context, description):
    """Replace only a matching managed prefix. Preserve any user-owned suffix."""
    require(
        isinstance(description, str)
        and len(description.encode()) <= 32768
        and BEGIN not in description
        and END not in description,
        "conflict",
    )
    body = (
        "# "
        + context
        + "\n\n"
        + (HERE / "AGENTS.md").read_text().strip()
        + "\n\n"
        + description.strip()
        + "\n"
    )
    suffix = ""
    if path.exists() or path.is_symlink():
        require(
            path.is_file()
            and not path.is_symlink()
            and path.stat().st_nlink == 1
            and path.stat().st_size <= 262144,
            "conflict",
        )
        text = path.read_text()
        header, _, content = text.partition("\n")
        existing, sep, suffix = content.partition(END)
        require(
            sep
            and header == BEGIN + digest(existing.encode()) + " -->"
            and BEGIN not in suffix
            and END not in suffix,
            "conflict",
        )
    signed = BEGIN + digest(body.encode()) + " -->\n" + body + END + (suffix or "\n")
    atomic(path, signed.encode())


def environment(timezone="Etc/UTC"):
    provider = os.environ["MRA_PROVIDER"]
    require(provider in PROVIDERS)
    return dict(
        PATH="/usr/local/bin:/usr/bin:/bin",
        HOME=str(HOME),
        CODEX_HOME=str(HOME / ".codex"),
        LANG="C.UTF-8",
        TERM="xterm-256color",
        COLORTERM="truecolor",
        MRA_PROVIDER=provider,
        PYTHONDONTWRITEBYTECODE="1",
        TMPDIR="/scratch",
        TZ=ZoneInfo(timezone).key,
    )


def status():
    proc = subprocess.run([*TM, "has-session", "-t", "work"], capture_output=True, timeout=3)
    if (IDENTITY / "failure").is_file():
        return {"error": (IDENTITY / "failure").read_text()[:48]}
    from model_activity import snapshot

    return {"ready": proc.returncode == 0 and (IDENTITY / "ready").exists(), "activity": snapshot()}


def install():
    data = decode(sys.stdin.buffer.readline(65537))
    fields(data, ("certificate", "ca"))
    require(len(data["certificate"]) < 4096 and len(data["ca"]) < 8192)
    atomic(IDENTITY / "ca.pem", data["ca"].encode())
    atomic(IDENTITY / "client.pem", data["certificate"].encode())
    tls(IDENTITY)
    atomic(IDENTITY / "installed", b"yes")
    print("ok")


def supervise():
    require(
        Path.cwd() == Path("/work")
        and os.getuid() == 1004
        and not Path("/var/run/secrets/kubernetes.io/serviceaccount").exists()
    )
    # Inherit hard limits across the CLI, tmux and every shell child.
    for kind, maximum in [
        (resource.RLIMIT_NPROC, 384),
        (resource.RLIMIT_FSIZE, 128 * 1024 * 1024),
        (resource.RLIMIT_NOFILE, 4096),
    ]:
        hard = resource.getrlimit(kind)[1]
        cap = maximum if hard == resource.RLIM_INFINITY else min(maximum, hard)
        resource.setrlimit(kind, (cap, cap))
    HOME.mkdir(mode=0o700)
    atomic(IDENTITY / "client.key", key_bytes(ec.generate_private_key(ec.SECP256R1())))
    end = time.monotonic() + 100
    while not (IDENTITY / "installed").exists():
        require(time.monotonic() < end, "unavailable")
        time.sleep(0.2)
    coordinator = Remote(COORDINATOR, IDENTITY)
    data = coordinator.post("/v1/start", {})
    require(data["provider"] == os.environ["MRA_PROVIDER"], "denied")
    instructions(Path("/work/AGENTS.md"), data["context"], data["description"])
    command = [sys.executable, "-IBu", str(HERE / "start.py"), "terminal"]
    subprocess.run(
        [
            *TM,
            "new-session",
            "-d",
            "-s",
            "work",
            "-x",
            "140",
            "-y",
            "38",
            "-c",
            "/work",
            "--",
            *command,
        ],
        env=environment(data.get("timezone", "Etc/UTC")),
        check=True,
        timeout=6,
    )
    # Do not advertise readiness until the scoped MCP endpoint also answers.
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    require(coordinator.post("/mcp", rpc).get("result") == {}, "unavailable")
    done = False
    halt = threading.Event()
    if data.get("git"):
        from workspace import checkpoints

        threading.Thread(target=checkpoints, args=(halt,), daemon=True).start()

    def stop(*_):
        nonlocal done
        done = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    next_check = time.monotonic() + 5
    last_volume_check = 0
    while not done:
        time.sleep(0.4)
        if time.monotonic() < next_check:
            continue
        next_check = time.monotonic() + 5
        if subprocess.run(
            [*TM, "has-session", "-t", "work"], capture_output=True, timeout=3
        ).returncode:
            break
        if time.monotonic() - last_volume_check > 15:
            last_volume_check = time.monotonic()
            for volume, limit in (("/work", 1024 * 1024), ("/history", 512 * 1024)):
                size = subprocess.run(
                    ["du", "-skx", volume], capture_output=True, timeout=6, check=True
                )
                if int(size.stdout.split()[0]) > limit:
                    atomic(IDENTITY / "failure", b"storage_limit")
                    done = True
        for pending in sorted((IDENTITY / "usage").glob("*"))[:3]:
            try:
                if not pending.is_symlink() and pending.is_file() and pending.stat().st_size < 4096:
                    coordinator.post("/v1/usage", decode(pending.read_bytes()))
                    pending.unlink()
            except Exception:
                break
    halt.set()
    subprocess.run([*TM, "kill-server"], capture_output=True, timeout=4)


def terminal():
    try:
        if os.environ["MRA_PROVIDER"] == "codex":
            from codex_bridge import terminal as codex

            asyncio.run(codex())
        else:
            from vibe_bridge import terminal as vibe

            vibe()
    except Exception as exc:
        atomic(
            IDENTITY / "failure", (exc.reason if isinstance(exc, Fault) else "unavailable").encode()
        )
        time.sleep(6)
        raise


def attach():
    """Input is framed stdin and resize. Output is always raw terminal bytes."""
    require(status().get("ready"), "unavailable")
    pid, fd = pty.fork()
    if not pid:
        os.execvpe(TM[0], [*TM, "attach-session", "-d", "-t", "work"], environment())
    try:
        buffer = bytearray()
        while True:
            readable, _, _ = select.select([0, fd], [], [])
            if fd in readable:
                try:
                    data = os.read(fd, 16384)
                except OSError:
                    return
                if not data:
                    return
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()
            if 0 in readable:
                data = os.read(0, 16384)
                if not data:
                    return
                buffer.extend(data)
                while len(buffer) >= 5:
                    op, size = struct.unpack_from("!cI", buffer)
                    require(1 <= size <= 16384)
                    if len(buffer) < size + 5:
                        break
                    value = bytes(buffer[5 : 5 + size])
                    del buffer[: 5 + size]
                    if op == b"R" and size == 4:
                        rows, cols = struct.unpack("!HH", value)
                        require(1 <= rows <= 1024 and 1 <= cols <= 4096)
                        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
                    else:
                        require(op == b"I")
                        while value:
                            value = value[os.write(fd, value) :]
    finally:
        os.close(fd)
        try:
            os.kill(pid, signal.SIGHUP)
        except ProcessLookupError:
            pass


def run(op):
    if op == "csr":
        print(request(IDENTITY / "client.key"), end="")
    elif op == "status":
        print(encode(status()).decode())
    elif op == "install":
        install()
    elif op == "checkpoint":
        from workspace import Bridge, checkpoint_if_changed, collect

        checkpoint_if_changed(Bridge(), collect(Path("/work")), "Closing checkpoint", closing=True)
        print("ok")
    elif op == "attach":
        attach()
    elif op == "terminal":
        terminal()
    elif op == "supervise":
        supervise()
    else:
        raise Fault("denied")
