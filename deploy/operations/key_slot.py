"""Execute inside the stopped writer's restricted volume Pod. Only public keys leave it."""

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import re
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization as ser

sys.path.insert(0, "/opt/session")
from mra_sessions.common import atomic, sync_directory, require
from mra_sessions.git_sync import DeployKey

ROOT = Path("/store")


def public(path):
    meta = path.lstat()
    require(
        stat.S_ISREG(meta.st_mode)
        and meta.st_nlink == 1
        and meta.st_uid == os.getuid()
        and meta.st_size < 8192
    )
    path.chmod(0o600)
    key = ser.load_ssh_private_key(path.read_bytes(), None)
    require(isinstance(key, Ed25519PrivateKey))
    return (
        key.public_key()
        .public_bytes(ser.Encoding.OpenSSH, ser.PublicFormat.OpenSSH)
        .decode()
    )


def switch(plan):
    info = plan["before"]
    old = info["public_key"]
    next_key = plan.get("public")
    require(re.fullmatch("[a-f0-9]{32}", plan["nonce"]))
    path = ROOT / "deploy-key"
    pending = ROOT / (".pending-" + plan["nonce"])
    current = public(path)
    if current == next_key:
        require(plan.get("installed") and not pending.exists())
        return current
    require(current == old)
    if not os.path.lexists(pending):
        require(not next_key)
        atomic(
            pending,
            Ed25519PrivateKey.generate().private_bytes(
                ser.Encoding.PEM, ser.PrivateFormat.OpenSSH, ser.NoEncryption()
            ),
        )
    actual = public(pending)
    require(actual != old and next_key in (None, actual))
    if plan.get("installed"):
        target = DeployKey(plan["endpoint"], ROOT, info)
        target.path = pending
        # A read against the exact private repository must succeed using
        # only this key and the previously pinned host. Never write a ref.
        subprocess.run(
            ["git", "ls-remote", target.url, "HEAD"],
            cwd="/tmp",
            check=True,
            timeout=24,
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": "/nonexistent",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_TERMINAL_PROMPT": "0",
                **target.credentials(),
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        os.replace(pending, path)
        sync_directory(ROOT)
    return actual


if __name__ == "__main__":
    try:
        print(switch(json.load(sys.stdin)))
    except Exception:
        sys.exit("Deploy key not confirmed")
