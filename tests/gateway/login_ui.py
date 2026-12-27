"""PTY tests inside the offline Secret Service container. No real browser."""
from contextlib import contextmanager
import fcntl
import io
import os
import pty
import re
import select
import signal
import subprocess
import termios
import time
from types import SimpleNamespace

from fixture import STRACE, encode, wait


def fixture(lab):
    message = dict(
        id="3", fingerprint="3" * 64, thread="t3", route="classified",
        to="reader@example.test", cc="", subject="Login fixture", timestamp=1797670803,
        date="Sat, 19 Dec 2026 10:00:03 +0100", summary="Synthetic message",
        contexts=["pilot"], triage_contexts=["pilot"], reviewed_contexts=[],
        seen=False, reviewed=False, ignored=False, similar_ignored=False, revision=13
    )
    message["from"] = "friend@example.test"
    snapshot = dict(
        page=dict(generation=1, context_filter=True, context="pilot", ids=["3"], total=1),
        messages=[message], todos=[], projects=[],
        status=dict(live={}, automatic=False, pending=0, held=0, updates=0),
    )
    lab.timing_payloads = {
        op: encode(dict(version=7, result=result)) + b"\n"
        for op, result in dict(
            list=snapshot, archive=snapshot, changes=1, bodies=["Welcome to the reader"], outbox=[]
        ).items()
    }


def foreground():
    os.setsid()
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


@contextmanager
def app(lab):
    master, slave = pty.openpty()
    termios.tcsetwinsize(slave, (38, 156))
    with subprocess.Popen(
        [lab.client, "app", "--standalone"],
        env=dict(lab.env, TERM="xterm-256color", LC_ALL="C.UTF-8"),
        stdin=slave, stdout=slave, stderr=slave, preexec_fn=foreground,
    ) as proc:
        seen = bytearray()

        def expect(text):
            start = time.monotonic()
            plain = b""
            while time.monotonic() - start < 15:
                if select.select([master], [], [], 0.1)[0]:
                    seen.extend(os.read(master, 65536))
                    plain = re.sub(rb"\x1b\[[0-9;?]*[a-zA-Z]", b"", bytes(seen))
                    assert STRACE.encode() not in plain and b"code_challenge=" not in plain
                    assert b"wrong@example" not in plain
                    assert all(token.encode() not in plain for token in lab.idp.tokens)
                    if text.encode() in plain:
                        seen.clear()
                        return
                if proc.poll() is not None:
                    break
            raise AssertionError(f"Missing {text!r} in the test terminal. Exit {proc.poll()}: {plain[-500:]!r}")

        def keys(text):
            os.write(master, text.encode())

        try:
            yield keys, expect, proc
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGTERM)
            os.close(slave)
            os.close(master)


def check_login_ui(lab, cli, status):
    fixture(lab)
    browser = lab.folder / "browser-request"

    def authorize():
        wait(lambda: browser.exists() and browser.stat().st_size)
        lab.authorize(SimpleNamespace(stderr=io.BytesIO(browser.read_bytes())))
        browser.unlink()

    with app(lab) as (keys, expect, proc):
        expect("HTTPS address")
        keys("\x1b")
        assert proc.wait(timeout=8) == 0
    assert not status(lab)["signed_in"] and not browser.exists()
    with app(lab) as (keys, expect, proc):
        expect("HTTPS address")
        keys("http://gateway.invalid\r")
        expect("HTTPS origin")
        # A paste replaces the whole field. A pasted credential or path
        # must neither contact the gateway nor enter the display.
        keys("\x1b[200~https://wrong@example.test/path\x1b[201~")
        expect("Paste an HTTPS")
        keys("\x1b[200~" + lab.site + "\x1b[201~\r")
        expect("Login service")
        assert not browser.exists()
        keys("\r")
        authorize()
        expect("Login fixture")
        keys("A")
        expect("Ack")
        keys(":config\rlogin\r")
        expect("Open browser")
        keys("\x1b")
        expect("Login cancelled")
        assert not browser.exists() and status(lab)["signed_in"]
        keys(":login\r")
        expect("Open browser")
        keys("\r")
        wait(lambda: browser.exists() and browser.stat().st_size)
        browser.unlink()
        keys("\x1b")
        expect("Login cancelled")
        assert status(lab)["signed_in"] and len(lab.idp.refresh) == 1
        cli(lab, "logout")
        expect(":login")
        previous = len(lab.calls)
        keys(":login\r")
        expect("Open browser")
        keys("\r")
        authorize()
        expect("Signed in")
        wait(lambda: status(lab)["signed_in"])
        # The existing transport adopts only its own profile. Wait for the
        # first page request after reauthentication, then review prior input.
        wait(lambda: any(call["op"] == "archive" for call in lab.calls[previous:]))
        keys("W")
        expect("Apply 1 choice")
        keys("\x1b")
        expect("Apply all")
        keys(":q\r")
        expect("Discard")
        keys("y")
        assert proc.wait(timeout=12) == 0
    assert not any(call["op"] == "review" for call in lab.calls)
    cli(lab, "logout")
    assert not lab.idp.refresh
    with app(lab) as (keys, expect, proc):
        expect("Open browser")
        assert not browser.exists()
        keys("\x1b")
        assert proc.wait(timeout=8) == 0
    assert not status(lab)["signed_in"]
    print("Startup, browser sign-in, cancellation, expired login and retained Triage choice passed")
