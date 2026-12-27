#!/usr/bin/env python3
"""Verify the embedded file listener in the actual mail runtime, without any account."""

import json
import os
from pathlib import Path
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time


def check(binary, directory):
    root = directory / "data"
    (root / "contexts").mkdir(parents=True, mode=0o700)
    endpoint = directory / "files.sock"
    transfer = directory / "registry.sock"
    # No real sync, provider or shell programs in the runtime PATH. Only the
    # embedded listener is permitted to run through the Python interpreter.
    runner = directory / "python3"
    runner.write_text(
        '#!/bin/sh\n[ "$1" = -IB ] && [ "$2" = -c ] && '
        '[ "$5" = "$MRASSISTANT_GATEWAY_FILES" ] || exit 1\nexec "$PYTHON" "$@"\n'
    )
    runner.chmod(0o700)
    env = dict(
        HOME=str(directory),
        PATH=str(directory),
        PYTHON=sys.executable,
        MRASSISTANT_DATA_DIR=str(root),
        MRASSISTANT_TRANSFER_SOCKET=str(transfer),
        MRASSISTANT_GATEWAY_FILES=str(endpoint),
    )
    with socket.socket(socket.AF_UNIX) as registry:
        registry.bind(str(transfer))
        registry.listen()
        registry.settimeout(8)
        process = subprocess.Popen(
            [binary, "file-runtime", "--root", root, "--socket", endpoint],
            cwd=directory,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            with registry.accept()[0] as channel:
                channel.settimeout(5)
                assert json.loads(channel.makefile("rb").readline(4096)) == {"op": "transfers"}
                channel.sendall(b"[]\n")
            deadline = time.monotonic() + 5
            while not endpoint.is_socket() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert endpoint.is_socket() and not stat.S_IMODE(endpoint.stat().st_mode) & 0o077
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(5)
                client.connect(str(endpoint))
                client.sendall(b'{"op":"status"}\n')
                assert not client.recv(1), "reader RPC must not be accepted by the file listener"
            assert process.poll() is None
        finally:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=5)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as path:
        check(Path(sys.argv[1]).resolve(strict=True), Path(path))
    print("Mail-only runtime opened a private file socket and rejected cross-channel requests")
