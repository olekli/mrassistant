#!/usr/bin/env python3
"""Check mirror binding compatibility, private upload receipts and real artifact receivers."""

import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
from unittest.mock import patch

from fixture import Lab, CONTEXT, FILENAME, wait

import connect
import gateway
import uploads


@contextlib.contextmanager
def refused():
    try:
        yield
    except (OSError, ValueError):
        return
    raise AssertionError("Unsafe binding or transfer was accepted")


def files(lab, alias):
    old = "fixture@ssh"
    home = lab.folder
    ctx = home / "mrassistant-artifacts" / old / CONTEXT
    root = ctx / "files"
    with patch.dict(os.environ, HOME=str(home)), contextlib.ExitStack() as run:
        with gateway.file_lock(old):
            pass
        # A revision already staged by the legacy client stays queued.
        source = home / FILENAME
        data = os.urandom(128 * 1024 + 25)
        source.write_bytes(data)
        name = uploads.stage_upload(old, CONTEXT, source, uploads._signature(source.stat()))
        pending = root / "uploads" / name
        before = pending.stat()
        assert name == FILENAME and pending.read_bytes() == data
        assert gateway.destination(alias) == alias
        gateway.aliases().mkdir(mode=0o700,parents=True)
        binding = gateway.aliases() / alias
        binding.write_text(old)
        binding.chmod(0o600)
        assert gateway.destination(alias) == old
        assert os.path.samestat(pending.stat(), before) and not (lab.files / "uploads").exists()
        print(
            "Existing binding and retained upload queue passed"
        )

        # Nothing in this workflow may invoke the old remote command.
        trap = home / "ssh"
        trap.write_text('#!/bin/sh\ntouch "$HOME/used-ssh"\nexit 92\n')
        trap.chmod(0o700)
        run.enter_context(patch.dict(os.environ, PATH=str(home) + ":" + os.environ["PATH"]))
        run.enter_context(gateway.file_lock(old))
        with refused(), gateway.file_lock(gateway.destination(alias)):
            pass
        remote = lab.files / "uploads"
        remote.mkdir(mode=0o700)
        (remote / name).write_bytes(b"keep")
        (root / "uploads" / "unsafe").symlink_to(source)
        stop = threading.Event()
        previous = uploads._scan(old, CONTEXT, {}, stop, lab.home / "upload.sock")
        assert list(remote.iterdir()) == [remote / name]
        uploads._scan(old, CONTEXT, previous, stop, lab.home / "upload.sock")
        actual = FILENAME.replace(".pdf", " (2).pdf")
        receipt = uploads.upload_receipt(old, CONTEXT, name)
        assert receipt == {"status": "uploaded", "filename": actual}
        assert (remote / actual).read_bytes() == data and (remote / name).read_bytes() == b"keep"
        assert not (remote / "unsafe").exists()
        print("Two stable scans, real upload receiver, numbered conflict and receipt passed")

        # A fresh server artifact is distinct from an upload even when the path
        # looks like a client drop folder on a case-insensitive filesystem.
        artifacts = lab.files / "artifacts"
        (artifacts / "Uploads").mkdir()
        (artifacts / "Uploads" / "trap").write_bytes(data)
        published = artifacts / FILENAME
        published.write_bytes(data)
        run.enter_context(connect.artifact_mirror(old, lab.home / "artifacts.sock"))
        copy = root / FILENAME
        wait(lambda: copy.read_bytes() == data)
        wait(lambda: (ctx / "published/Uploads/trap").read_bytes() == data)
        copy.write_bytes(b"private edit")
        updated = b"new bytes"
        published.write_bytes(updated)
        conflict = ctx / "versions" / hashlib.sha256(updated).hexdigest() / name
        wait(lambda: conflict.read_bytes() == updated)
        assert copy.read_bytes() == b"private edit"
        published.unlink()
        assert not (home / "used-ssh").exists()
        assert not any(ctx.rglob(".part-*"))
    with patch.dict(os.environ, HOME=str(home)):
        with gateway.file_lock(old):
            assert conflict.read_bytes() == updated and pending.read_bytes() == data
            assert uploads.upload_receipt(old, CONTEXT, name) == receipt
        bad = "gateway-" + "f" * 64
        (gateway.aliases() / bad).symlink_to(gateway.aliases() / alias)
        with refused():
            gateway.destination(bad)
    print(
        "Mirror updates, local edits, versions, no echo into uploads and release of the file lock passed"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", required=True)
    parser.add_argument("--client", required=True)
    parser.add_argument("--traefik", required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as name:
        with Lab(Path(name), args.client, args.gateway, args.traefik) as lab, lab.desktop() as app:
            files(lab, json.loads(app.stdout.readline())["root"])
            lab.check_logs()


if __name__ == "__main__":
    main()
