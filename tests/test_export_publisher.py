"""Unix publisher regressions with disposable files and no mail authority."""
import base64
import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import export_publisher as publisher


class Publication(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "contexts/prints/files/artifacts/exports"
        self.folder.mkdir(parents=True)
        self.data = b"id,city\n31,K\xc3\xb6ln\n"
        self.claim = dict(id=str(uuid4()), context="prints", filename="result.csv",
                          size=len(self.data), data=base64.b64encode(self.data).decode(),
                          sha256=hashlib.sha256(self.data).hexdigest())

    def test_conflict_retry_and_permissions(self):
        path = self.folder / "result.csv"
        path.write_text("manual copy")
        self.assertEqual(publisher.publish(self.root, self.claim), 2)
        numbered = self.folder / "result (2).csv"
        self.assertEqual(numbered.read_bytes(), self.data)
        self.assertEqual(numbered.stat().st_mode & 0o777, 0o600)
        self.assertEqual(publisher.publish(self.root, self.claim), 2)
        self.assertEqual(path.read_text(), "manual copy")
        self.assertCountEqual(self.folder.iterdir(), [path, numbered])

    def test_untrusted_path_types(self):
        private = self.root / "private"
        private.write_bytes(self.data)
        (self.folder / "result.csv").symlink_to(private)
        os.link(private, self.folder / "result (2).csv")
        os.mkfifo(self.folder / "result (3).csv")
        (self.folder / "result (4).csv").mkdir()
        self.assertEqual(publisher.publish(self.root, self.claim), 5)
        self.assertEqual(private.read_bytes(), self.data)
        away = self.root / "away"
        self.folder.rename(away)
        self.folder.symlink_to(away)
        with self.assertRaises(OSError):
            publisher.publish(self.root, self.claim)

    def test_fail_closed_and_no_partial_files(self):
        for change in (dict(size=True), dict(size=1), dict(filename=".secret.pdf"),
                       dict(context="../prints"), dict(filename="../foo.json"),
                       dict(data="Q" * len(self.claim["data"])), dict(sha256="0" * 64),
                       dict(filename="x.js"), dict(filename="a\tb.csv"), dict(filemode=777)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                publisher.publish(self.root, self.claim | change)
        with patch.object(os, "link", side_effect=OSError), self.assertRaises(OSError):
            publisher.publish(self.root, self.claim)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_lost_ack_records_the_same_copy(self):
        replies = [self.claim, OSError("lost ACK"), self.claim, {}]
        with patch.object(publisher, "exchange", side_effect=replies) as exchange:
            with self.assertRaises(OSError):
                publisher.once(self.root, "dummy")
            publisher.once(self.root, "dummy")
        calls = exchange.call_args_list
        self.assertEqual(calls[1], calls[3])
        self.assertEqual(calls[3].args[1], dict(op="ack", id=self.claim["id"],
                                                sha256=self.claim["sha256"], copy=1))
        self.assertEqual(list(self.folder.iterdir()), [self.folder / "result.csv"])


if __name__ == "__main__":
    unittest.main()
