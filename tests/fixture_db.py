"""Disposable PostgreSQL, state and terminal helpers for integration tests."""

import contextlib
import fcntl
import os
from pathlib import Path
import secrets
import subprocess
import time
import uuid
from pilot import DB_ENV, workspace as desktop_workspace

DATABASE = "mrassistant_prototype"


def workspace(root, cli, env, **options):
    # All offline tests install this stub in their own temporary directory.
    stub = Path(env["PATH"].split(os.pathsep)[0]) / "codex"
    if not stub.is_relative_to(root) or not stub.is_file():
        raise ValueError("Use a synthetic terminal stub")
    return desktop_workspace(root, cli, env, **options, offline_command=[str(stub)])


def docker(*args, env=None):
    return subprocess.check_output(
        ["docker", *args], env=env, text=True, timeout=120
    ).strip()


@contextlib.contextmanager
def database(root, disposable=True):
    """Create a random, loopback-only database for one synthetic test."""
    root.mkdir(mode=0o700, exist_ok=True)
    if root.is_symlink() or root.stat().st_mode & 0o077:
        raise ValueError("Choose a private pilot directory (0700)")
    with (root / "launcher.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(
                "The pilot is already running in this directory"
            ) from exc
        # A launcher killed without its children can leave state-serve alive.
        # Avoid starting or stopping its database in that case.
        server_lock = root / "home/server.lock"
        if server_lock.exists():
            with server_lock.open("a") as server:
                try:
                    fcntl.flock(server, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise RuntimeError(
                        "An existing pilot service still owns this directory"
                    ) from exc
        with _database(root, disposable) as instance:
            yield instance


@contextlib.contextmanager
def _database(root, disposable):
    if not disposable or (root / "database.json").exists():
        raise ValueError("A fresh disposable database is required")
    identity = uuid.uuid4().hex
    password = secrets.token_hex(24)
    container = docker(
        "run",
        "-d",
        "--rm",
        "--label",
        "mrassistant_pilot=" + identity,
        "--name",
        "mrassistant-pilot-" + identity[:12],
        "-p",
        "127.0.0.1::5432",
        "-e",
        "POSTGRES_PASSWORD",
        "-e",
        "POSTGRES_DB=" + DATABASE,
        "postgres@sha256:f2f98726820d0342055351c6e9d36e705f5bfffb3dd53ff556325114b08afb6d",
        env=dict(os.environ, POSTGRES_PASSWORD=password),
    )
    try:
        port = docker("port", container, "5432/tcp").split(":")[-1]
        deadline = time.monotonic() + 40
        while subprocess.call(
            [
                "docker",
                "exec",
                container,
                "pg_isready",
                "-U",
                "postgres",
                "-h",
                "127.0.0.1",
                "-d",
                DATABASE,
            ],
            stdout=subprocess.DEVNULL,
        ):
            if time.monotonic() >= deadline:
                raise TimeoutError("PostgreSQL startup")
            time.sleep(0.25)
        yield (
            {DB_ENV: f"postgresql://postgres:{password}@127.0.0.1:{port}/{DATABASE}"},
            container,
        )
    finally:
        docker("stop", container)


def wait_ready(cli, service):
    deadline = time.monotonic() + 15
    while subprocess.call(
        [*cli, "status"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    ):
        if service.poll() is not None or time.monotonic() >= deadline:
            raise RuntimeError("Pilot failed to start")
        time.sleep(0.1)


@contextlib.contextmanager
def serve(cli, db, *options):
    server = subprocess.Popen([*cli, "state-serve", *options], env={**os.environ, **db})
    try:
        wait_ready(cli, server)
        yield server
    finally:
        if server.poll() is None:
            server.terminate()
            server.wait(timeout=10)
