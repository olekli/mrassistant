"""Private operator files. Destructive writes always require a separate command."""

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile

import yaml


ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"


class Error(Exception):
    """Safe, operator-facing diagnostic."""


def need(condition, reason):
    if not condition:
        raise Error(reason)


def encode(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()


def digest(value):
    return hashlib.sha256(
        value if isinstance(value, bytes) else encode(value)
    ).hexdigest()


def durable(directory):
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic(path, value):
    data = value if isinstance(value, bytes) else encode(value) + b"\n"
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        try:
            os.fchmod(f.fileno(), 0o600)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            f.close()
            os.replace(f.name, path)
            durable(path.parent)
        finally:
            Path(f.name).unlink(missing_ok=True)


def checked(path, directory=False):
    st = path.lstat()
    kind = (
        stat.S_ISDIR(st.st_mode)
        if directory
        else stat.S_ISREG(st.st_mode) and st.st_nlink == 1
    )
    need(
        kind
        and st.st_uid == os.geteuid()
        and st.st_mode & 0o077 == 0
        and path.resolve() == path.absolute(),
        f"Require a private, owned {'directory' if directory else 'file'} without symlinks at {path}",
    )
    return path


def read(path):
    return checked(path).read_bytes()


def obj(path, default=None):
    if default is not None and not path.exists():
        return default
    return json.loads(read(path))


@contextlib.contextmanager
def locked(base):
    checked(base, True)
    fd = os.open(base / "operation.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Error("Another operator command is running") from None
        yield
    finally:
        os.close(fd)


class UniqueLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        result = {}
        for k, v in node.value:
            key = self.construct_object(k)
            need(
                isinstance(key, str) and key not in result,
                "Invalid or duplicate YAML key",
            )
            result[key] = self.construct_object(v, deep=deep)
        return result

    def compose_node(self, parent, index):
        need(not self.check_event(yaml.AliasEvent), "YAML aliases are unsupported")
        return super().compose_node(parent, index)


def unique(raw):
    need(len(raw) < 131072, "Oversized settings")
    try:
        return yaml.load(raw, Loader=UniqueLoader)
    except (yaml.YAMLError, RecursionError):
        raise Error(
            "Invalid YAML syntax. Check site.yaml without exposing its contents."
        ) from None
