"""Synthetic laptop downloads. No real home, app, SSH connection or mailbox."""

import base64
import errno
import hashlib
import io
import json
import stat
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "examples/pilot"))

import attachment_downloads as downloads


class DownloadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.host = "user@host/alias"
        self.socket = self.home / "state.sock"
        self.data = b"\x00\xff\x80\x01"
        self.key = str(uuid.uuid4())
        self.item = {
            "context": "prints",
            "filename": "Büro.pdf",
            "attachment_id": "a" * 64,
            "size": len(self.data),
            "sha256": hashlib.sha256(self.data).hexdigest(),
            "data": base64.b64encode(self.data).decode(),
        }
        self.context = self.home / "mrassistant-artifacts/user@host%2Falias/prints"
        self.leaf = Path("attachments", self.item["filename"])
        self.dest = self.context / "files" / self.leaf
        self.marker = self.context.parent / ".attachment-receipts" / self.key
        self.queue = [{"id": self.key}]
        self.fetches = 0
        self.receipts = []
        self.failures = []
        self.capable = True
        self.fail_ack = False
        self.fetch_error = None

    def rpc(self, path, op, **args):
        self.assertEqual(path, self.socket)
        if op == "attachment_downloads":
            queue = {"items": list(self.queue)}
            if self.capable:
                queue["receipts"] = True
            return queue
        if op == "attachment_fetch":
            self.fetches += 1
            if args["id"] == self.key and self.fetch_error:
                raise self.fetch_error
            return self.item.copy()
        if op == "attachment_failed":
            self.assertTrue(self.capable)
            self.failures.append(args)
            return {}
        self.assertEqual(op, "attachment_received")
        self.receipts.append(args)
        if self.fail_ack:
            raise OSError("Lost connection")
        self.queue.remove({"id": args["id"]})
        return {}

    def poll(self, retries=None):
        with patch.object(downloads, "_rpc", self.rpc):
            return downloads.download_pending(self.socket, self.host, self.home, retries=retries)

    def test_old_server_wire_protocol_and_verified_save(self):
        responses = [{"items": self.queue}, self.item, {}]
        with patch.object(downloads.socket, "socket") as sockets:
            stream = sockets.return_value.__enter__.return_value
            stream.makefile.side_effect = [
                io.BytesIO(json.dumps({"version": 7, "result": value}).encode() + b"\n")
                for value in responses
            ]
            paths = downloads.download_pending(self.socket, self.host, self.home)
        self.assertEqual(paths, [self.dest])
        self.assertEqual(self.dest.read_bytes(), self.data)
        self.assertEqual(stat.S_IMODE(self.dest.stat().st_mode), 0o600)
        self.assertEqual(sockets.call_count, 3)
        self.assertEqual(
            [call.args for call in stream.connect.call_args_list], [(str(self.socket),)] * 3
        )
        sent = [json.loads(call.args[0]) for call in stream.sendall.call_args_list]
        expected = [
            {"op": "attachment_downloads"},
            {"op": "attachment_fetch", "id": self.key},
            {"op": "attachment_received", "id": self.key, "sha256": self.item["sha256"]},
        ]
        self.assertEqual(sent, [{"version": 7, "request": req} for req in expected])

    def test_numbered_copy_survives_ack_retry_and_local_edits(self):
        self.dest.parent.mkdir(parents=True)
        self.dest.write_bytes(b"edited")
        copy = self.dest.with_name("Büro (2).pdf")
        self.fail_ack = True
        self.assertEqual(self.poll(), [copy])
        self.assertEqual(copy.read_bytes(), self.data)
        self.assertEqual(stat.S_IMODE(self.marker.stat().st_mode), 0o600)
        self.assertNotIn(str(self.home), self.marker.read_text())
        copy.write_bytes(b"more edits")
        self.fail_ack = False
        self.assertEqual(self.poll(), [])
        self.assertEqual(self.fetches, 1)
        ack = {
            "id": self.key,
            "sha256": self.item["sha256"],
            "destination": {"host": "user@host%2Falias", "copy": 2},
        }
        self.assertEqual(self.receipts, [ack, ack])
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.failures)
        self.assertEqual(self.dest.read_bytes(), b"edited")
        self.assertEqual(copy.read_bytes(), b"more edits")
        self.queue = [{"id": str(uuid.uuid4())}]
        third = self.dest.with_name("Büro (3).pdf")
        self.assertEqual(self.poll(), [third])
        self.assertEqual(third.read_bytes(), self.data)
        inode = third.stat().st_ino
        self.queue = [{"id": str(uuid.uuid4())}]
        self.assertEqual(self.poll(), [third])
        self.assertEqual(third.stat().st_ino, inode)
        self.assertEqual(self.receipts[-1]["destination"]["copy"], 3)
        self.assertFalse(list(self.home.rglob(".part-*")))

    def test_legacy_digest_only_retry_has_no_guessed_destination(self):
        self.capable = False
        self.fail_ack = True
        self.assertEqual(self.poll(), [self.dest])
        self.assertEqual(self.marker.read_text(), self.item["sha256"])
        self.capable = True
        self.fail_ack = False
        self.assertEqual(self.poll(), [])
        self.assertEqual(self.fetches, 1)
        self.assertEqual(self.receipts, [{"id": self.key, "sha256": self.item["sha256"]}] * 2)
        self.assertFalse(self.failures)

    def test_failure_is_per_job_and_new_requests_do_not_wait_for_retry(self):
        self.fetch_error = ConnectionError("Do not echo this connection detail")
        other = str(uuid.uuid4())
        self.queue.append({"id": other})
        retries = {}
        with patch.object(downloads.time, "monotonic", return_value=100):
            self.assertEqual(self.poll(retries), [self.dest])
            self.assertEqual(self.failures, [{"id": self.key, "reason": "transfer"}])
            self.assertEqual(self.receipts[0]["id"], other)
            self.assertEqual(
                self.receipts[0]["destination"], {"host": "user@host%2Falias", "copy": 1}
            )
            self.queue.append({"id": str(uuid.uuid4())})
            self.assertEqual(self.poll(retries), [self.dest])
            self.assertEqual(self.fetches, 3)
            self.assertEqual(len(self.failures), 1)
        self.fetch_error = None
        with patch.object(downloads.time, "monotonic", return_value=110):
            self.assertEqual(self.poll(retries), [self.dest])
        self.assertEqual(self.receipts[-1]["id"], self.key)
        self.assertFalse(self.queue)

    def test_local_failures_are_redacted_and_old_servers_see_none(self):
        for error, reason in (
            (OSError(errno.EIO, str(self.home)), "storage"),
            (OSError(errno.EROFS, str(self.home)), "permissions"),
            (PermissionError(str(self.home)), "permissions"),
            (OSError(errno.ENOSPC, str(self.home)), "no_space"),
            (OSError(errno.EDQUOT, str(self.home)), "no_space"),
            (FileExistsError(str(self.home)), "conflict"),
            (ValueError(str(self.home)), "integrity"),
        ):
            with self.subTest(error=error), patch.object(downloads, "_save", side_effect=error):
                self.assertEqual(self.poll(), [])
                self.assertEqual(self.failures.pop(), {"id": self.key, "reason": reason})
        self.capable = False
        with patch.object(downloads, "_save", side_effect=PermissionError()):
            self.assertEqual(self.poll(), [])
        self.assertFalse(self.failures)
        self.assertFalse(self.receipts)

    def test_mirror_naming(self):
        self.assertEqual(downloads.host_folder(self.host), "user@host%2Falias")
        self.assertRegex(downloads.host_folder(".."), r"^host-[0-9a-f]{64}$")
        for original, copy in (
            ("Plan.pdf", "Plan (2).pdf"),
            ("Plan.final.pdf", "Plan.final (2).pdf"),
            ("README", "README (2)"),
            ("Bu\u0308ro.pdf", "Bu\u0308ro (2).pdf"),
        ):
            self.assertEqual(downloads.numbered_name(original, 1), original)
            self.assertEqual(downloads.numbered_name(original, 2), copy)
        for invalid in (False, 0, 10000):
            with self.assertRaises(ValueError):
                downloads.numbered_name("x", invalid)

    def test_conflicting_creation_during_atomic_save(self):
        write = downloads._write

        def race(parent, name, data):
            if name == self.dest.name:
                self.dest.write_bytes(b"created elsewhere")
            return write(parent, name, data)

        copy = self.dest.with_name("Büro (2).pdf")
        with patch.object(downloads, "_write", side_effect=race):
            self.assertEqual(self.poll(), [copy])
        self.assertEqual(self.dest.read_bytes(), b"created elsewhere")
        self.assertEqual(copy.read_bytes(), self.data)
        self.assertEqual(self.receipts[0]["destination"]["copy"], 2)

    def test_malformed_or_linked_receipts_cannot_acknowledge(self):
        self.marker.parent.mkdir(parents=True)
        for suffix in (":0", ":10000", ":1/other"):
            self.marker.write_text(self.item["sha256"] + suffix)
            self.assertEqual(self.poll(), [])
            self.assertEqual(self.failures.pop()["reason"], "integrity")
        self.marker.unlink()
        other = self.home / "other"
        other.write_text(self.item["sha256"])
        self.marker.symlink_to(other)
        self.assertEqual(self.poll(), [])
        self.assertEqual(self.failures.pop()["reason"], "conflict")
        self.assertFalse(self.receipts)
        self.assertEqual(self.fetches, 0)
        self.assertTrue(self.marker.is_symlink())

    def test_metadata_size_and_checksum_must_match(self):
        for field, value in (
            ("context", "../other"),
            ("attachment_id", ".."),
            ("filename", "../../other"),
            ("filename", "a\\b"),
            ("filename", ".profile"),
            ("filename", "control\n"),
            ("size", -1),
            ("size", len(self.data) - 1),
            ("sha256", "0" * 64),
            ("data", "!" * 8),
        ):
            with self.subTest(field=field, value=value), patch.dict(self.item, {field: value}):
                self.assertEqual(self.poll(), [])
                self.assertEqual(self.failures.pop(), {"id": self.key, "reason": "integrity"})
        with patch.object(downloads, "MAX_ATTACHMENT", 3):
            self.assertEqual(self.poll(), [])
        self.assertFalse(self.receipts)
        self.assertFalse([p for p in self.home.rglob("*") if p.is_file()])

    def test_reject_links_at_each_level_and_never_acknowledge(self):
        outside = self.home / "other"
        outside.mkdir()
        path = self.home
        for component in self.dest.relative_to(self.home).parts:
            path = path / component
            with self.subTest(path=path):
                path.symlink_to(outside, target_is_directory=True)
                self.assertEqual(self.poll(), [])
                self.assertEqual(self.failures.pop(), {"id": self.key, "reason": "conflict"})
                path.unlink()
                if path != self.dest:
                    path.mkdir()
        self.assertFalse(self.receipts)
        self.assertFalse(list(outside.iterdir()))

    def test_idle_and_invalid_requests_never_fetch(self):
        self.queue = []
        self.assertEqual(self.poll(), [])
        self.assertFalse(list(self.home.iterdir()))
        self.queue = [{"id": "../unsafe"}]
        self.assertEqual(self.poll(), [])
        self.assertEqual(self.fetches, 0)
        self.assertFalse(self.receipts)
        self.queue.append({"id": self.key})
        self.assertEqual(self.poll(), [self.dest])
        self.assertEqual(self.fetches, 1)
        self.assertFalse(self.failures)

    def test_bad_wire_responses_fail_before_writing(self):
        for data in (
            b'{"version":6,"result":{}}\n',
            b'{"version":7,"result":{}}',
            b'{"version":7,"error":"unavailable"}\n',
            b" " * 64 + b"{}\n",
        ):
            with self.subTest(data=data), patch.object(downloads.socket, "socket") as sockets:
                stream = sockets.return_value.__enter__.return_value
                stream.makefile.return_value = io.BytesIO(data)
                with patch.object(downloads, "MAX_FRAME", 64), self.assertRaises(ValueError):
                    downloads.download_pending(self.socket, self.host, self.home)
        self.assertFalse(list(self.home.iterdir()))

    def test_background_worker_stops_during_backoff(self):
        started = threading.Event()
        threads = []

        def disconnected(path, host, *, retries):
            threads.append(threading.current_thread())
            started.set()
            raise ConnectionError

        with patch.object(downloads, "download_pending", disconnected):
            with downloads.background_downloads(self.socket, self.host):
                self.assertTrue(started.wait(2))
        (worker,) = threads
        self.assertTrue(worker.daemon)
        self.assertFalse(worker.is_alive())


if __name__ == "__main__":
    unittest.main()
