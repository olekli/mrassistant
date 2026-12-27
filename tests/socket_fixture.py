"""Unix-socket stand-ins for the native desktop transport in isolated tests."""

import contextlib
import json
import os
import socketserver
import subprocess
import sys
import tempfile
import threading
from pathlib import Path


BINDING = "gateway-" + "7" * 64


def profile_binary(home):
    binary = home / "fixture-profile"
    binary.write_text(
        f"#!{sys.executable}\n"
        "import sys, json\n"
        "assert sys.argv[1:] == ['auth', 'status', '--profile', 'fixture', '--json']\n"
        f"print(json.dumps(dict(root={BINDING!r})))\n"
    )
    binary.chmod(0o700)
    return binary


@contextlib.contextmanager
def endpoint(handler):
    class Service(socketserver.BaseRequestHandler):
        def handle(self):
            handler(self.request)

    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        path = str(Path(name) / "transfer.sock")
        with socketserver.UnixStreamServer(path, Service) as server:
            worker = threading.Thread(target=server.serve_forever, args=(0.02,))
            worker.start()
            try:
                yield path
            finally:
                server.shutdown()
                worker.join()


def upload_endpoint(root, log=None):
    """Invoke the original byte handler with an optional simulated receipt fault."""
    cmd = [sys.executable, "-IB", Path(__file__).with_name("transfer_fixture.py"), root]

    def handler(stream):
        mode = os.environ.get("TEST_MODE") if log else None
        if log:
            with log.open("a") as out:
                print(json.dumps(mode or "received"), file=out)
        if mode == "offline":
            return
        if mode == "hang":
            # Deliberately hold the ACK until the client disconnects.
            stream.settimeout(4)
            while stream.recv(4096):
                pass
            import select

            poll = select.poll()
            poll.register(stream, select.POLLHUP)
            if poll.poll(3000):
                log.with_name("closed").touch()
            return
        reply = subprocess.check_output(cmd, stdin=stream, timeout=6)
        if mode:
            reply = (
                json.dumps({**json.loads(reply), **json.loads(mode)}) + "\n"
            ).encode()
        stream.sendall(reply)

    return endpoint(handler)
