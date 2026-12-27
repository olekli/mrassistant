"""Exercise the native reader's private terminal and file sockets on a synthetic test installation."""

import contextlib
import hashlib
import json
import os
from pathlib import Path
import select
import socket
import struct
import subprocess
import sys
import tempfile
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import desktop
from desktop import check


def encode(d):
    return json.dumps(d).encode() + b"\n"


def wait(checker, reason, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = checker()
        if result:
            return result
        time.sleep(0.6)
    raise RuntimeError(reason)


class Transport:
    def __init__(self, home):
        self.home = home

    def connection(self, name):
        stream = socket.socket(socket.AF_UNIX)
        stream.settimeout(22)
        stream.connect(str(self.home / (name + ".sock")))
        return stream

    def operation(self, op, ctx="misc", deny=False, **args):
        operation = {"op": op, "context": ctx, **args}
        packet = {
            "version": 7,
            "request": {"op": "session_control", "operation": operation},
        }
        with self.connection("state") as sock:
            sock.sendall(encode(packet))
            result = json.loads(sock.makefile("rb").readline())
        if deny:
            check("error" in result, "Unsafe action accepted")
        else:
            check("error" not in result, "Unconfirmed operation " + op)
        return result.get("result")

    def upload(self):
        data = b"K\xf6ln \x80"
        info = dict(
            op="upload",
            context="misc",
            filename="encoded.txt",
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
        )
        with self.connection("upload") as sock:
            sock.sendall(encode(info) + data)
            sock.shutdown(socket.SHUT_WR)
            line = sock.makefile("rb").readline()
            check(line, "Missing upload acknowledgement")
            receipt = json.loads(line)
            check(
                receipt["sha256"] == info["sha256"] and receipt["size"] == len(data),
                "Corrupt upload",
            )
        print("Verified raw upload receipt", flush=True)

    def download(self, label):
        with self.connection("artifacts") as sock:
            with sock.makefile("rb") as stream:
                for _ in range(24):
                    h = json.loads(stream.readline())
                    check(h["context"] == "misc", "Unexpected file")
                    sock.sendall(b"get\n")
                    data = stream.read(h["size"])
                    check(
                        hashlib.sha256(data).hexdigest() == h["sha256"],
                        "Invalid mirror bytes",
                    )
                    if data == (label + " · Köln €").encode():
                        print(
                            "Verified original export after the session changed its working copy",
                            flush=True,
                        )
                        return
        raise RuntimeError("Missing reviewed export")

    def attach(self, provider):
        seen = [None]

        def ticket():
            v = self.operation("inspect")
            if seen[0] and v["state"] in ("closed", "draining"):
                raise RuntimeError("Session stopped · " + str(v.get("reason")))
            if v.get("connected") or v["state"] in ("starting", "draining"):
                return
            req = self.operation(
                "open",
                provider=provider,
                takeover=None,
                switch_from=v.get("lease")
                if v.get("provider", provider) != provider
                else None,
            )
            seen[0] = req.get("lease")
            return req.get("ticket")

        key = wait(ticket, "Timed out obtaining an attach ticket", 100)
        return self.use_ticket(key, provider)

    def use_ticket(self, key, provider):
        term = self.connection("session")
        try:
            term.sendall(b"MRA1 " + key.encode())
            check(
                term.recv(3, socket.MSG_WAITALL) == b"OK\n",
                "Private socket failed to attach",
            )
            self.frame(term, b"R", struct.pack("!HH", 40, 135))
            data = term.recv(65536)
            check(data, "No terminal output")
            print("Attached to", provider, "through WSS", flush=True)
            return term
        except BaseException:
            term.close()
            raise

    def frame(self, term, kind, data):
        term.sendall(struct.pack("!cI", kind, len(data)) + data)

    def dual(self):
        v = self.operation("inspect")
        check(set(v["providers"]) == {"codex", "vibe"}, "Both providers required")
        restricted = self.operation("inspect", ctx="restricted")
        check(restricted["providers"] == ["vibe"], "Incorrect strict provider set")
        self.operation("open", ctx="restricted", provider="codex", deny=True)
        p1 = "codex"
        p2 = "vibe"
        for primary, other in ((p1, p2), (p2, p1)):
            wait(
                lambda: self.operation("inspect")["sign_in"].get(primary) == "ready",
                "Test owner unavailable",
            )
            with self.attach(primary) as term:
                now = self.operation("inspect")
                lease = now["lease"]
                try:
                    self.operation(
                        "open", provider=primary, takeover=str(uuid.uuid4()), deny=True
                    )
                    req = self.operation(
                        "open", provider=primary, takeover=now["connection"]
                    )
                    with self.use_ticket(req["ticket"], primary) as new:
                        wait(
                            lambda: (
                                self.operation("inspect").get("connection")
                                not in (None, now["connection"])
                            ),
                            "Takeover stalled",
                        )
                        check(
                            self.operation("inspect")["lease"] == lease,
                            "Changed lease on takeover",
                        )
                finally:
                    self.operation("stop", lease=lease)
            wait(
                lambda: self.operation("inspect")["state"] == "closed",
                "Stopping old provider stalled",
                90,
            )
            self.operation("open", provider=other, deny=True)
        print(
            "Verified both providers, explicit takeover, stale handle denial and provider switch"
        )

    def git(self, mode):
        def pending():
            for row in self.operation("reviews")["items"]:
                if row["kind"] == "git" and row["state"] == (
                    "pending" if mode == "review" else "complete"
                ):
                    if (
                        mode == "automatic"
                        and row["details"].get("authorization") != "automatic"
                    ):
                        continue
                    return self.operation("detail", id=row["id"])

        item = wait(pending, "Missing synthetic Git checkpoint", 165)
        details = item["details"]
        check(
            details["repository"].startswith("test-forge/ws-")
            and len(details["repository"]) == 46,
            "Unexpected repository",
        )
        check(
            "encoded.txt" not in details["diff"]
            and "uploads/" not in details["diff"]
            and "private/" not in details["diff"],
            "Unsafe path in diff",
        )
        if mode == "review":
            check(details.get("authorization") is None, "Expected manual review")
            self.operation(
                "review", id=item["id"], sha256="0" * 64, approve=True, deny=True
            )
            self.operation("review", id=item["id"], sha256=item["sha256"], approve=True)
            wait(
                lambda: self.operation("detail", id=item["id"])["state"] == "complete",
                "Synthetic push failed",
                100,
            )
        print("Verified", mode, "checkpoint and push receipt", flush=True)

    def trial(self, hold, keep, git, selected=None):
        v = self.operation("inspect")
        provider = selected or v["providers"][0]
        check(provider in v["providers"], "Provider unavailable")
        other = "vibe" if provider == "codex" else "codex"
        if hold or other not in v["providers"]:
            self.operation("open", provider=other, deny=True)
        self.upload()
        if hold:
            self.operation("open", provider=provider, deny=True)
            print("Verified disabled provider and launch hold")
            return
        wait(
            lambda: self.operation("inspect")["sign_in"].get(provider) == "ready",
            "Wait for a healthy synthetic issuer",
            80,
        )
        lease = None
        try:
            with self.attach(provider) as terminal:
                info = self.operation("inspect")
                lease = info["lease"]
                busy = self.operation("open", provider=provider)
                check(not busy.get("ticket"), "Unexpected takeover")
            wait(
                lambda: not self.operation("inspect").get("connected"),
                "Detached session remained busy",
            )
            with self.attach(provider) as terminal:
                check(
                    self.operation("inspect")["lease"] == lease,
                    "Detached lease changed on reconnect",
                )
                print("Verified detach, contention and reconnect", flush=True)
                if git:
                    self.git(git)
                    return
                if keep:
                    return
                time.sleep(2)
                self.frame(
                    terminal, b"I", b"GuideCanary exercise the synthetic workspace"
                )
                time.sleep(0.4)
                self.frame(terminal, b"I", b"\r")

                def review():
                    if select.select([terminal], [], [], 0.1)[0]:
                        check(terminal.recv(65536), "Session disconnected early")
                    return next(
                        (
                            row
                            for row in self.operation("reviews")["items"]
                            if row["kind"] == "export" and row["state"] == "pending"
                        ),
                        None,
                    )

                item = wait(review, "No synthetic export request", 95)
                self.operation(
                    "review",
                    ctx="orders",
                    deny=True,
                    id=item["id"],
                    sha256=item["sha256"],
                    approve=True,
                )
                self.operation(
                    "review", id=item["id"], sha256=item["sha256"], approve=True
                )
                self.download("misc-" + provider)
                time.sleep(4)
                print("Cross-context denial and reviewed download passed", flush=True)
        finally:
            if lease and not keep:
                current = self.operation("inspect")
                if current.get("lease") == lease and current["state"] in (
                    "starting",
                    "running",
                ):
                    self.operation("stop", lease=lease)


def run(a):
    def trial(transport):
        if a.dual:
            transport.dual()
        else:
            transport.trial(a.negative, a.keep, a.test_git, a.with_provider)

    exercise(a, trial)


def exercise(a, action):
    client = desktop.Client(a)
    client.main(keep=True)
    try:
        with tempfile.TemporaryDirectory(dir="/tmp") as name:
            home = Path(name)
            (home / ".prototype").write_text(str(uuid.uuid4()))
            cmd = [
                client.binary,
                "desktop-transport",
                "--profile",
                client.profile,
                "--home",
                home,
            ]
            with subprocess.Popen(
                cmd,
                env=client.env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ) as proc:
                try:
                    check(
                        select.select([proc.stdout], [], [], 25)[0]
                        and proc.stdout.readline(),
                        "No native transport",
                    )
                    action(Transport(home))
                finally:
                    proc.stdin.close()
                    try:
                        proc.wait(timeout=4)
                    except subprocess.TimeoutExpired:
                        proc.terminate()
    finally:
        client.logout()


if __name__ == "__main__":
    run(desktop.arguments())
