"""Test the real native credential backend. Only run inside the disposable keyring container."""

import contextlib
import fcntl
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import uuid

sys.path.insert(0, str(Path(__file__).parent))
from exercise import Lab, MARK, read_exact, ticket, wait
from fixture import STRACE


def cli(lab, *cmd):
    result = subprocess.run(
        [lab.client, *cmd], env=lab.env, stdin=subprocess.DEVNULL, capture_output=True, timeout=12
    )
    public = (result.stdout + result.stderr).decode()
    assert STRACE not in public and all(token not in public for token in lab.idp.tokens)
    assert not result.returncode, public
    return public


def status(lab):
    return json.loads(cli(lab, "auth", "status", "--json"))


def login(lab, success=True, cancel=False):
    with lab.desktop(["login", lab.site, "--no-browser"], memory=False) as proc:
        lab.authorize(proc, negative=cancel)
        output, error = proc.communicate(timeout=15)
        assert STRACE.encode() not in output + error
        assert (proc.returncode == 0) == success, error
    return error.decode()


def saved(lab):
    profile = lab.folder / ".config/mrassistant/gateway/default.json"
    assert profile.is_file() and not profile.stat().st_mode & 0o077
    record = profile.read_text()
    assert STRACE not in record and not any(token in record for token in lab.idp.tokens)
    return json.loads(record)


def launch(stack, lab, home):
    home.mkdir(exist_ok=True, mode=0o700)
    return stack.enter_context(lab.desktop(memory=False, home=home))


def check(lab):
    assert not status(lab)["signed_in"]
    assert "cancelled" in login(lab, success=False, cancel=True)
    lab.idp.grant = False
    assert "lacks mrassistant access" in login(lab, success=False)
    assert not lab.idp.refresh
    lab.idp.grant = True
    login(lab)
    assert len(lab.idp.refresh) == 1 and status(lab)["signed_in"]
    # A user can adopt an SSH mirror without changing their login binding.
    info = status(lab)
    assert info["files"] == info["root"]
    alias = lab.folder / ".config/mrassistant/gateway/roots" / info["root"]
    alias.parent.mkdir(mode=0o700)
    alias.write_text("test@ssh.test")
    alias.chmod(0o600)
    assert status(lab)["root"] == info["root"] and status(lab)["files"] == "test@ssh.test"
    assert "~/mrassistant-artifacts/test@ssh.test/" in cli(lab, "auth", "status")
    alias.write_text("../outside")
    with subprocess.Popen(
        [lab.client, "auth", "status"], env=lab.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as proc:
        assert proc.wait(timeout=5) != 0
    alias.unlink()
    original = saved(lab)
    assert not original["rotating"]
    assert abs(original["login_until"] - time.time() - 30 * 86400) < 20
    assert not (lab.folder / "mrassistant-artifacts").exists()
    second = lab.root / "other"
    with contextlib.ExitStack() as stack:
        # Both sessions share exactly one rotating refresh credential.
        workers = [launch(stack, lab, home) for home in (lab.home, second)]
        for worker in workers:
            line = worker.stdout.readline()
            assert line, worker.stderr.read()
            assert json.loads(line)["root"] == status(lab)["root"]
            for name in ("cmdline", "environ"):
                content = Path(f"/proc/{worker.pid}/{name}").read_bytes()
                assert STRACE.encode() not in content
                assert not any(token.encode() in content for token in lab.idp.tokens)
        assert lab.idp.rotations == 2 and lab.idp.replays == 0 and len(lab.idp.refresh) == 1
        assert not saved(lab)["rotating"]
        assert lab.rpc("status") == lab.rpc("status", home=second)
        with socket.socket(socket.AF_UNIX) as term:
            term.settimeout(4)
            term.connect(str(lab.home / "session.sock"))
            term.sendall(b"MRA1 " + ticket(lab).encode())
            assert read_exact(term, 3 + len(MARK)) == b"OK\n" + MARK.encode()
            cli(lab, "logout")
            assert not term.recv(1)
        assert not status(lab)["signed_in"] and not lab.idp.refresh
        for home in (lab.home, second):
            wait(lambda: (home / "login-required").is_file())
            assert "Sign in" in lab.rpc("changes", home=home)["error"]
        # Another reader can already be rotating the new login on our first
        # watch tick. Never announce recovery while still using the old login.
        profile = lab.folder / ".config/mrassistant/gateway/default.json"
        signed_out = saved(lab)
        with profile.with_suffix(".lock").open("r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            pending = dict(signed_out, signed_in=True, rotating=True, epoch=str(uuid.uuid4()))
            profile.write_text(json.dumps(pending))
            try:
                time.sleep(1.3)  # longer than the one-second profile watch
                assert all((h / "login-required").exists() for h in (lab.home, second))
            finally:
                profile.write_text(json.dumps(signed_out))
        count = len(lab.calls)
        login(lab)
        for home in (lab.home, second):
            wait(lambda: not (home / "login-required").exists())
            assert "result" in lab.rpc("changes", home=home)
        assert not any(c["op"] not in ("status", "changes") for c in lab.calls[count:])
        assert original["epoch"] != saved(lab)["epoch"]
    # Lost refresh response. A new process must not retry the old grant.
    lab.idp.lose_rotation = True
    home = lab.root / "failed"
    home.mkdir(mode=0o700)
    with lab.desktop(memory=False, home=home) as worker:
        assert worker.wait(timeout=12) != 0
    count = lab.idp.rotations
    assert saved(lab)["rotating"] and not status(lab)["signed_in"]
    with lab.desktop(memory=False, home=home) as worker:
        assert worker.wait(timeout=12) != 0
    assert lab.idp.rotations == count and lab.idp.replays == 0
    lab.idp.lose_rotation = False
    login(lab)
    assert status(lab)["signed_in"]
    assert not saved(lab)["rotating"]
    # The local maximum login age does not slide when refresh credentials rotate.
    profile = lab.folder / ".config/mrassistant/gateway/default.json"
    old = saved(lab)
    old["login_until"] = int(time.time()) - 1
    profile.write_text(json.dumps(old))
    count = lab.idp.rotations
    with lab.desktop(memory=False, home=lab.root / "other") as worker:
        assert worker.wait(timeout=12) != 0
    assert not status(lab)["signed_in"] and lab.idp.rotations == count
    login(lab)
    # Even offline, logout must disable the profile and clear the local key.
    lab.issuer.shutdown()
    lab.issuer.server_close()
    assert "Could not confirm" in cli(lab, "logout")
    assert not status(lab)["signed_in"]
    result = subprocess.run(
        ["secret-tool", "search", "service", "net.mrassistant.desktop"],
        env=lab.env,
        capture_output=True,
        timeout=8,
    )
    assert STRACE.encode() not in result.stdout + result.stderr
    assert not result.stdout
    lab.check_logs()
    print(
        "Private Secret Service login, rejection, concurrent refresh, logout, resume, lost rotation and offline cleanup passed"
    )


if __name__ == "__main__":
    assert os.geteuid() == 11001 and Path("/.dockerenv").is_file(), "Run in keyring.sh only"
    from login_ui import check_login_ui

    with tempfile.TemporaryDirectory() as name:
        with Lab(Path(name), *(Path(path) for path in sys.argv[1:]), life=90) as lab:
            check_login_ui(lab, cli, status)
    with tempfile.TemporaryDirectory() as name:
        with Lab(Path(name), *(Path(path) for path in sys.argv[1:]), life=90) as lab:
            check(lab)
