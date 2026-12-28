"""Launch the installed native transport. Only the public file binding leaves it."""

import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import select
import stat
import subprocess
import tempfile
import uuid

from attachment_downloads import host_folder, mirror

ROOT_ID = re.compile(r"gateway-[a-f0-9]{64}")


def valid_host(host):
    return isinstance(host, str) and re.fullmatch(
        r"[a-zA-Z0-9_][a-zA-Z0-9_.@-]{0,179}", host
    )


def profile_root(binary, profile):
    result = subprocess.check_output(
        [binary, "auth", "status", "--profile", profile, "--json"],
        stdin=subprocess.DEVNULL,
        timeout=8,
    )
    root = json.loads(result).get("root")
    if not isinstance(root, str) or not ROOT_ID.fullmatch(root):
        raise ValueError("No stored profile. Use mrassistant login first.")
    return root


def aliases():
    return Path.home() / ".config/mrassistant/gateway/roots"


def _private(directory):
    st = os.fstat(directory)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError("Expected a private directory owned by this user.")


def destination(root):
    if not ROOT_ID.fullmatch(root):
        raise ValueError("Invalid installation identity")
    try:
        directory = os.open(aliases(), mirror.DIRECTORY)
    except FileNotFoundError:
        return root
    try:
        _private(directory)
        return _read_alias(directory, root)
    finally:
        os.close(directory)


def _read_alias(directory, root):
    try:
        fd = os.open(root, mirror.READ_FILE, dir_fd=directory)
    except FileNotFoundError:
        return root
    with os.fdopen(fd, "rb") as item:
        st = os.fstat(fd)
        if (
            st.st_uid != os.getuid()
            or st.st_nlink != 1
            or st.st_size > 180
            or not stat.S_ISREG(st.st_mode)
            or st.st_mode & 0o077
        ):
            raise ValueError("Unsafe file binding")
        host = item.read(181).decode("ascii")
        if not valid_host(host):
            raise ValueError("Invalid file binding")
        return host


@contextlib.contextmanager
def file_lock(host):
    """Serialize local readers for the entire watcher lifetime."""
    with contextlib.ExitStack() as stack:
        root = os.open(Path.home(), mirror.DIRECTORY)
        stack.callback(os.close, root)
        parts = ("mrassistant-artifacts", host_folder(host))
        root = stack.enter_context(mirror.directory(root, parts))
        _private(root)
        # Reserve a separate lock so the receiver can keep its own directory lock.
        lock = os.open(
            ".reader-lock",
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            dir_fd=root,
        )
        stack.callback(os.close, lock)
        info = os.fstat(lock)
        if (
            info.st_uid != os.getuid()
            or info.st_nlink != 1
            or not stat.S_ISREG(info.st_mode)
            or info.st_mode & 0o077
        ):
            raise ValueError("Unsafe reader lock")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Also check a pre-gateway receiver's lock before enabling uploads.
            fcntl.flock(root, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(root, fcntl.LOCK_UN)
        except BlockingIOError:
            raise ValueError(
                "Another reader is using this file mirror. Close it first."
            ) from None
        yield root


@contextlib.contextmanager
def transport(binary, profile, *, memory=None, no_browser=False, interactive=False):
    # One interactive recovery, only for the native transport's explicit
    # login-required exit. Neither network errors nor CLI calls open a browser.
    prompt = interactive and not memory
    while True:
        with _transport(binary, profile, memory, no_browser, prompt) as ready:
            if ready is not None:
                yield ready
                return
        result = subprocess.run([binary, "auth", "prompt", "--profile", profile])
        if result.returncode == 130:
            raise SystemExit(0)
        result.check_returncode()
        prompt = False


@contextlib.contextmanager
def _transport(binary, profile, memory, no_browser, prompt):
    with tempfile.TemporaryDirectory(prefix="mra-https-", dir="/tmp") as name:
        root = Path(name)
        home = root / "home"
        home.mkdir(mode=0o700)
        (home / ".prototype").write_text(str(uuid.uuid4()))
        cmd = [binary, "desktop-transport", "--profile", profile, "--home", home]
        if prompt:
            cmd.append("--interactive")
        if memory:
            cmd.extend(["--memory-only", memory])
        if no_browser:
            cmd.append("--no-browser")
        with subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True
        ) as worker:
            try:
                if not select.select([worker.stdout], [], [], 220 if memory else 40)[0]:
                    raise RuntimeError("The desktop login timed out.")
                data = worker.stdout.readline(1024)
                if not data and prompt and worker.wait(timeout=4) == 78:
                    yield None
                    return
                if not data.endswith(b"\n"):
                    raise RuntimeError("The private HTTPS transport could not start.")
                binding = json.loads(data)
                host = destination(binding["root"])
                cli = [str(binary), "prototype", "--dir", str(home)]
                status = json.loads(
                    subprocess.check_output([*cli, "status"], timeout=15)
                )
                if (
                    status.get("live", {}).get("installation")
                    != binding["installation"]
                ):
                    raise ValueError("Unexpected reader installation")
                marker = home / "gateway-reader"
                marker.touch(mode=0o600)
                if not memory:
                    marker.write_text(
                        json.dumps({"profile": profile, "root": binding["root"]})
                    )
                yield root, cli, status["live"], host, binding["root"]
            finally:
                worker.stdin.close()
                try:
                    # The transport may need up to 25s to finish an in-flight
                    # renewal and store its replacement in the OS keyring.
                    worker.wait(timeout=4 if memory else 27)
                except subprocess.TimeoutExpired:
                    worker.kill()
                    worker.wait()
