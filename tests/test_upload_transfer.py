"""Exercise the SSH file-transfer wire protocol against disposable workspaces."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

TRANSFER = Path(__file__).resolve().parents[1] / "src/file_transfer.py"


class UploadTransferTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.context = self.root / "contexts/work"
        self.context.mkdir(parents=True)
        (self.context / "AGENTS.md").write_text("Work")
        self.files = self.context / "files"
        self.uploads = self.files / "uploads"

    def transfer(self, header, data=b"", *, ok=True):
        result = subprocess.run(
            [sys.executable, "-IB", TRANSFER, self.root],
            input=json.dumps(header).encode("ascii") + b"\n" + data,
            capture_output=True,
            timeout=8,
        )
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")

    def upload(self, name, data=b"body", *, ok=True, **fields):
        header = {
            "op": "upload", "context": "work", "filename": name,
            "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
        }
        header.update(fields)
        result = self.transfer(header, data, ok=ok)
        if ok:
            self.assertEqual(result.count(b"\n"), 1)
            receipt = json.loads(result)
            filename = receipt["filename"]
            self.assertEqual(receipt, {
                "filename": filename, "size": len(data), "sha256": header["sha256"]
            })
            self.assertEqual((self.uploads / filename).read_bytes(), data)
            return filename

    def test_ack_replay_and_versioning(self):
        original = "Prüfung 1.v2.pdf"
        newer = "Prüfung 1.v2 (2).pdf"
        data = bytes(range(256)) * 2049
        self.assertEqual(self.upload(original, data), original)
        self.assertEqual(self.upload(original, data[::-1]), newer)
        self.assertEqual(self.upload(original, data), original)
        self.assertEqual(self.upload(original, data[::-1]), newer)
        self.assertEqual(self.upload("sample", b""), "sample")
        self.assertEqual(self.upload("sample"), "sample (2)")
        self.assertEqual({p.name for p in self.uploads.iterdir()},
                         {original, newer, "sample", "sample (2)"})
        self.assertEqual(stat.S_IMODE(self.uploads.stat().st_mode), 0o700)
        for file in self.uploads.iterdir():
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
            self.assertEqual(file.stat().st_nlink, 1)
        self.assertEqual(list(self.files.iterdir()), [self.uploads])

    def test_concurrent_retries(self):
        payloads = [bytes([n % 3]) * 300_000 for n in range(12)]
        with ThreadPoolExecutor(max_workers=6) as pool:
            names = list(pool.map(lambda data: self.upload("plan.csv", data), payloads))
        self.assertEqual(set(names), {"plan.csv", "plan (2).csv", "plan (3).csv"})
        self.assertEqual(names, names[:3] * 4)
        self.assertEqual({p.name for p in self.uploads.iterdir()}, set(names))
        self.assertEqual(list(self.files.iterdir()), [self.uploads])

    def test_reject_incomplete_or_corrupt_transfer(self):
        for fields in ({"size": 0}, {"size": 8}, {"size": False}, {"size": -1},
                       {"sha256": "0"*64}, {"sha256": "bad"}, {"sha256": None}):
            with self.subTest(fields=fields):
                self.upload("file", ok=False, **fields)
                self.assertEqual(list(self.files.iterdir()), [self.uploads])
                self.assertEqual(list(self.uploads.iterdir()), [])

    def test_only_visible_single_names_in_existing_context(self):
        for name in ("", ".", "..", ".env", "nested/f", "../out", "a\\b", "a\x7f",
                     "a\x80", "a\n", "a\0", "é"*121, "\ud800", None):
            with self.subTest(name=name):
                self.upload(name, ok=False)
        self.upload("safe", ok=False, path="artifacts/unsafe")
        self.upload("safe", ok=False, context="missing")
        self.upload("safe", ok=False, context="../work")
        marker = self.context / "AGENTS.md"
        marker.unlink()
        self.upload("safe", ok=False)
        (self.root / "marker").touch()
        marker.symlink_to(self.root / "marker")
        self.upload("safe", ok=False)
        self.assertFalse(self.files.exists())

    def test_no_follow_or_reuse_of_links_and_special_files(self):
        self.files.symlink_to(self.root)
        self.upload("file", ok=False)
        self.assertFalse((self.root / "uploads").exists())
        self.files.unlink()
        self.files.mkdir()
        self.uploads.symlink_to(self.root)
        self.upload("file", ok=False)
        self.assertFalse((self.root / "file").exists())
        self.uploads.unlink()
        self.uploads.mkdir()
        outside = self.root / "private"
        outside.write_bytes(b"body")
        (self.uploads / "link").symlink_to(outside)
        os.link(outside, self.uploads / "hardlink")
        os.mkfifo(self.uploads / "pipe")
        for name in ("link", "hardlink", "pipe"):
            with self.subTest(name=name):
                self.upload(name, ok=False)
        self.assertEqual(outside.read_bytes(), b"body")
        self.assertEqual(list(self.files.iterdir()), [self.uploads])

    def test_manual_protocol_still_refuses_overwrite(self):
        data = b"\x00\xff"
        header = {"op": "put", "context": "work", "path": "nested/file", "size": len(data)}
        self.assertEqual(self.transfer(header, data), b"ok\n")
        self.transfer(header, data, ok=False)
        self.assertEqual(self.transfer(dict(header, op="get")), b"2\n" + data)


if __name__ == "__main__":
    unittest.main()
