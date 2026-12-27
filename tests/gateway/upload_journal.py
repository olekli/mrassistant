#!/usr/bin/env python3
"""Exercise the mail runtime's exact embedded Python across publication failures."""

import errno
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

SOURCE = Path(__file__).resolve().parents[2] / "src"


class Journal(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.workspace = str(uuid.uuid4())
        self.base = self.root / "contexts" / "personal"
        self.files = self.base / "files"
        self.uploads = self.files / "uploads"
        self.stage = self.files / ".gateway-uploads"
        self.uploads.mkdir(parents=True)
        self.marker = self.base / ".mrassistant-workspace"
        self.marker.write_text(self.workspace)
        self.original = self.uploads / "scan.pdf"
        self.numbered = self.uploads / "scan (2).pdf"
        self.original.write_bytes(b"earlier")
        self.payload = b"\xff\x01\x00real file contents"
        digest = hashlib.sha256(self.payload).hexdigest()
        fields = self.workspace, "9", "personal", "scan.pdf", str(len(self.payload)), digest
        self.key = hashlib.sha256(b"".join(v.encode() + b"\0" for v in fields)).hexdigest()
        self.request = json.dumps(
            dict(
                file=dict(
                    op="upload",
                    context="personal",
                    filename="scan.pdf",
                    sha256=digest,
                    size=len(self.payload),
                ),
                transfer=self.key,
                workspace=self.workspace,
                revision=9,
            )
        ).encode()
        self.restart()

    def restart(self):
        self.runtime = dict(__name__="test_gateway_files")
        for name in ("transfer_registry", "file_transfer", "artifact_stream", "gateway_files"):
            path = SOURCE / (name + ".py")
            exec(compile(path.read_bytes(), str(path), "exec"), self.runtime)
        self.runtime["file_bindings"] = lambda: dict(personal=(self.workspace, 9))
        self.runtime["cleanup_staging"](self.root)

    def transfer(self):
        return self.runtime["receive_upload"](
            self.root, self.request, BytesIO(self.payload + b"MRA1 END\n")
        )

    def out_of_space(self, step):
        replace = os.replace

        def fail(src, dest, **kw):
            if dest.startswith(step + "-"):
                raise OSError(errno.ENOSPC, "Synthetic full disk")
            return replace(src, dest, **kw)

        with patch.object(os, "replace", fail), self.assertRaises(OSError) as exc:
            self.transfer()
        self.assertEqual(exc.exception.errno, errno.ENOSPC)
        self.assertFalse(
            any(f.name.startswith(("part-", "receipt-")) for f in self.stage.iterdir())
        )
        self.assertEqual(self.original.read_bytes(), b"earlier")

    def test_full_before_link(self):
        self.out_of_space("intent")
        self.assertFalse(self.numbered.exists())
        self.assertFalse(list(self.stage.iterdir()))
        self.assertEqual(self.transfer()["filename"], self.numbered.name)

    def test_full_after_link_and_lost_ack(self):
        self.out_of_space("received")
        self.assertEqual(self.numbered.read_bytes(), self.payload)
        self.original.unlink()
        self.restart()
        result = self.transfer()
        self.assertEqual(result["transfer"], self.key)
        self.assertEqual(result["filename"], self.numbered.name)
        self.assertEqual(self.transfer(), result)
        self.assertEqual(list(self.uploads.iterdir()), [self.numbered])
        self.assertEqual([f.name for f in self.stage.iterdir()], ["received-" + self.key])

    def test_interrupted_link(self):
        with patch.object(os, "link", side_effect=OSError(errno.ENOSPC, "Synthetic full disk")):
            with self.assertRaises(OSError):
                self.transfer()
        self.assertFalse(self.numbered.exists())
        self.original.unlink()
        self.restart()
        self.assertEqual(self.transfer()["filename"], self.numbered.name)
        self.assertEqual(list(self.uploads.iterdir()), [self.numbered])

    def test_edited_or_deleted_destination_is_not_recreated(self):
        self.transfer()
        self.numbered.write_bytes(b"edited")
        self.restart()
        with self.assertRaises(ValueError):
            self.transfer()
        self.assertEqual(self.numbered.read_bytes(), b"edited")
        self.numbered.unlink()
        with self.assertRaises(FileNotFoundError):
            self.transfer()
        self.assertEqual(list(self.uploads.iterdir()), [self.original])

    def test_reassignment_midstream(self):
        def read(source, output, size, digest):
            output.write(source.read(size))
            digest.update(self.payload)
            self.marker.write_text(str(uuid.uuid4()))

        self.runtime["copy_bytes"] = read
        with self.assertRaises(ValueError):
            self.transfer()
        self.assertFalse(list(self.stage.iterdir()))
        self.assertEqual(list(self.uploads.iterdir()), [self.original])


if __name__ == "__main__":
    unittest.main()
