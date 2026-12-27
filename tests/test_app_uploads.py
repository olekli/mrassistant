"""Run the app's uploader through a local stand-in for the HTTPS transport."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
PILOT = ROOT / "examples/pilot"
sys.path.insert(0, str(PILOT))
import uploads

from socket_fixture import BINDING as HOST, profile_binary, upload_endpoint


class AppUploadsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = self.home = Path(tmp.name)
        env = patch.dict(
            os.environ,
            HOME=tmp.name,
            PATH=tmp.name,
            TEST_MODE="",
            TRANSFER=str(ROOT / "src/file_transfer.py"),
        )
        env.start()
        self.addCleanup(env.stop)
        self.binary = profile_binary(home)
        self.socket = self.enterContext(
            upload_endpoint(home / "remote", home / "calls")
        )
        self.mirror = home / "mrassistant-artifacts" / quote(HOST, safe="@-_.")
        self.drop = self.mirror / "work/files/uploads"
        self.server = home / "remote/contexts"
        for name in ("work", "other", "blocked"):
            (self.server / name).mkdir(parents=True)
            (self.server / name / "AGENTS.md").write_text(name)
        self.remote = self.server / "work/files/uploads"
        self.state = {}
        self.stop = threading.Event()

    def scan(self, *, advance=0):
        # Advance only the uploader's backoff clock, never subprocess timeouts.
        clock = SimpleNamespace(monotonic=lambda: time.monotonic() + advance)
        with patch.object(uploads, "time", clock):
            self.state = uploads._scan(HOST, "work", self.state, self.stop, self.socket)

    def calls(self):
        log = self.home / "calls"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    def status(self, *args, context="work", ok=True):
        result = subprocess.run(
            [
                sys.executable,
                "-IB",
                PILOT / "connect.py",
                "--binary",
                self.binary,
                "--profile",
                "fixture",
                "--upload-status",
                context,
                *args,
            ],
            text=True,
            capture_output=True,
            timeout=5,
        )
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return result.stdout

    def wait(self, ready):
        deadline = time.monotonic() + 5
        while not ready():
            self.assertLess(time.monotonic(), deadline, "Uploader did not update")
            time.sleep(0.02)

    def stage(self, source, context="work"):
        return uploads.stage_upload(
            HOST, context, source, uploads._signature(source.lstat())
        )

    def test_picker_stages_private_copy_then_observes_watcher_receipt(self):
        source = self.home / "Pru\u0308fung.dat"
        data = bytes(range(256)) * 1025
        source.write_bytes(data)
        source.chmod(0o644)
        name = "Prüfung.dat"

        def receipt():
            return uploads.upload_receipt(HOST, "work", name)

        self.assertEqual(receipt(), {})
        self.assertFalse(self.mirror.exists())
        self.assertEqual(self.stage(source), name)
        queued = self.drop / name
        source.write_text("changed after staging")
        self.assertEqual(queued.read_bytes(), data)
        self.assertEqual(queued.stat().st_mode & 0o777, 0o600)
        self.assertEqual(queued.stat().st_nlink, 1)
        self.assertEqual(receipt(), {})
        self.remote.mkdir(parents=True)
        (self.remote / name).write_text("different")
        self.scan()
        self.assertEqual(self.calls(), [])
        self.scan()
        self.assertEqual(
            receipt(), {"status": "uploaded", "filename": "Prüfung (2).dat"}
        )
        self.assertEqual((self.remote / "Prüfung (2).dat").read_bytes(), data)
        self.assertEqual(uploads.upload_receipt(HOST, "other", name), {})
        self.assertEqual(self.stage(queued), name)
        self.scan()
        self.assertEqual(len(self.calls()), 1)
        queued.write_text("new revision")
        self.assertEqual(receipt(), {})
        queued.unlink()
        self.assertEqual(receipt(), {})

    def test_picker_preserves_other_preexisting_files_and_can_opt_in_one(self):
        self.drop.mkdir(parents=True)
        first = self.drop / "first"
        second = self.drop / "second"
        for path in (first, second, self.drop / "private"):
            path.write_text(path.name)
        self.assertEqual(self.stage(first), "first")  # before the watcher starts
        self.scan()
        self.scan()
        self.assertEqual(os.listdir(self.remote), ["first"])
        self.assertEqual(uploads.upload_receipt(HOST, "work", "second"), {})
        self.assertEqual(
            self.stage(second), "second"
        )  # after the watcher saw the baseline
        self.scan()
        self.scan()
        self.assertEqual(sorted(os.listdir(self.remote)), ["first", "second"])
        self.assertEqual(sorted(os.listdir(self.drop)), ["first", "private", "second"])
        self.assertEqual(len(self.calls()), 2)

    def test_picker_never_reports_an_unrelated_receipt(self):
        source = self.home / "note"
        source.write_text("selected")
        name = self.stage(source)
        receipt = self.mirror / "work/.upload-receipts" / uploads._key(name)
        version = uploads._signature((self.drop / name).lstat())
        receipt.write_text(
            json.dumps(dict(version=version, status="uploaded", filename="../note"))
        )
        with self.assertRaisesRegex(ValueError, "Invalid upload receipt"):
            uploads.upload_receipt(HOST, "work", name)
        receipt.unlink()
        receipt.symlink_to(source)
        with self.assertRaises(OSError):
            uploads.upload_receipt(HOST, "work", name)
        self.assertEqual(self.calls(), [])

    def test_picker_does_not_replace_a_conflict_or_follow_destination_links(self):
        self.scan()
        original = self.drop / "data.tar.gz"
        original.write_text("old")
        (self.drop / "data.tar (2).gz").symlink_to(original)
        source = self.home / original.name
        source.write_text("new")
        self.assertEqual(self.stage(source), "data.tar (3).gz")
        self.assertEqual(original.read_text(), "old")
        self.assertTrue((self.drop / "data.tar (2).gz").is_symlink())
        self.assertEqual((self.drop / "data.tar (3).gz").read_text(), "new")
        self.assertEqual(self.stage(source), "data.tar (4).gz")
        (self.mirror / "blocked").symlink_to(self.mirror / "work")
        with self.assertRaises(OSError):
            self.stage(source, "blocked")
        self.assertEqual(self.calls(), [])

    def test_picker_checks_eligibility_and_selected_revision(self):
        for name in (
            "",
            ".hidden",
            "../outside",
            "bad/name",
            "back\\slash",
            "line\nbreak",
            "busy.PART",
            "temp.tmp",
            "backup~",
            "a" * 241,
        ):
            self.assertFalse(uploads.eligible_name(name))
            with self.assertRaises(ValueError):
                uploads.upload_receipt(HOST, "work", name)
        folder = self.home / "chosen"
        folder.mkdir()
        source = folder / "data"
        source.write_text("before")
        before = uploads._signature(source.lstat())
        source.write_text("changed")
        with self.assertRaises(ValueError):
            uploads.stage_upload(HOST, "work", source, before)
        (self.home / "link").symlink_to(source)
        (self.home / "alias").symlink_to(folder)
        os.mkfifo(self.home / "pipe")
        for path in (
            folder,
            self.home / "link",
            self.home / "alias/data",
            self.home / "pipe",
        ):
            with self.assertRaises((ValueError, OSError)):
                self.stage(path)
        os.link(source, self.home / "hardlink")
        with self.assertRaises(ValueError):
            self.stage(source)
        self.assertFalse(self.mirror.exists())

    def test_picker_never_publishes_an_incomplete_or_replaced_revision(self):
        source = self.home / "file"
        source.write_text("original")

        def change_during_copy(_):
            self.scan()
            self.scan()
            self.assertFalse(
                any(uploads.eligible_name(n) for n in os.listdir(self.drop))
            )
            source.write_text("replacement")

        with patch.object(uploads.os, "fsync", change_during_copy):
            with self.assertRaisesRegex(ValueError, "changed"):
                self.stage(source)
        self.assertEqual(os.listdir(self.drop), [])
        self.assertEqual(self.calls(), [])

    def test_picker_has_no_workspace_import_size_cap_and_numbers_long_names(self):
        source = self.home / ("ä" * 118 + ".txt")
        with source.open("wb") as file:
            file.truncate(10 * 1024 * 1024 + 1)
        self.assertTrue(uploads.eligible_name(source.name))
        with ThreadPoolExecutor(max_workers=2) as pool:
            names = list(pool.map(self.stage, [source, source]))
        self.assertIn(source.name, names)
        self.assertIn("ä" * 116 + " (2).txt", names)
        for name in names:
            self.assertTrue(uploads.eligible_name(name))
            self.assertEqual((self.drop / name).stat().st_size, source.stat().st_size)
        self.assertEqual(self.calls(), [])

    def test_picker_can_stage_during_a_watcher_transfer(self):
        self.scan()
        (self.drop / "first").write_text("one")
        self.scan()
        source = self.home / "second"
        source.write_text("two")
        send = uploads._gateway_send

        def send_after_staging(*args):
            self.assertEqual(self.stage(source), "second")
            return send(*args)

        with patch.object(uploads, "_gateway_send", send_after_staging):
            self.scan()
        self.scan()
        self.scan()
        self.assertEqual(sorted(os.listdir(self.remote)), ["first", "second"])
        self.assertEqual(len(self.calls()), 2)

    def test_create_stabilize_edit_reopen_delete(self):
        self.assertIn("No upload folder", self.status(ok=False))
        self.status(context="../work", ok=False)
        self.status("--cli", "list", ok=False)
        self.assertFalse(self.mirror.exists())
        self.scan()
        self.assertIn("No files.", self.status())
        file = self.drop / "Pru\u0308fung.txt"
        file.write_bytes(b"partial")
        self.scan()
        data = bytes(range(256)) * 1025
        file.write_bytes(data)
        self.scan()
        self.assertIn("unconfirmed", self.status())
        self.assertEqual(self.calls(), [])
        self.scan()
        self.assertEqual((self.remote / "Prüfung.txt").read_bytes(), data)
        self.assertIn("→ Prüfung.txt", self.status())
        self.assertEqual(self.calls(), ["received"])
        self.state.clear()  # A restarted app reuses its receipt.
        self.scan()
        self.scan()
        self.assertEqual(len(self.calls()), 1)
        file.write_text("changed")
        self.assertIn("unconfirmed", self.status())
        self.scan()
        self.scan()
        self.assertIn("→ Prüfung (2).txt", self.status())
        self.assertEqual((self.remote / "Prüfung (2).txt").read_text(), "changed")
        self.assertEqual((self.remote / "Prüfung.txt").read_bytes(), data)
        self.assertEqual(file.read_text(), "changed")
        file.unlink()
        self.scan()
        self.assertEqual(len(list(self.remote.iterdir())), 2)

    def test_bad_ack_retries_without_duplicating_remote_file(self):
        self.scan()
        (self.drop / "note").write_bytes(b"n")
        self.scan()
        invalid = (
            {"sha256": "0" * 64},
            {"size": True},
            {"filename": "../note"},
            {"filename": "other"},
            {"filename": ""},
        )
        for attempt, bad in enumerate(invalid):
            with patch.dict(os.environ, TEST_MODE=json.dumps(bad)):
                self.scan(advance=attempt * 61)
            self.assertIn("unconfirmed note", self.status())
            self.assertEqual((self.remote / "note").read_bytes(), b"n")
            self.scan(advance=attempt * 61)  # Keep backing off.
            self.assertEqual(len(self.calls()), attempt + 1)
        self.scan(advance=400)
        self.assertIn("uploaded note → note", self.status())
        self.assertEqual(list(self.remote.iterdir()), [self.remote / "note"])

    def test_offline_failure_does_not_block_another_file(self):
        self.scan()
        (self.drop / "first").write_text("one")
        self.scan()
        with patch.dict(os.environ, TEST_MODE="offline"):
            self.scan()
        self.assertFalse(self.remote.exists())
        (self.drop / "next").write_text("two")
        self.scan()
        self.scan()
        self.assertEqual(list(self.remote.iterdir()), [self.remote / "next"])
        self.scan(advance=61)
        self.assertEqual((self.remote / "first").read_text(), "one")
        self.assertEqual(len(self.calls()), 3)

    def test_file_replaced_after_scan_is_rechecked_before_gateway(self):
        self.scan()
        original = self.drop / "plan"
        original.write_text("before")
        self.scan()
        replacement = self.home / "replacement"
        replacement.write_text("revised")
        transfer = uploads._transfer

        def replace_then_transfer(*args, **kwargs):
            replacement.replace(original)
            return transfer(*args, **kwargs)

        with patch.object(uploads, "_transfer", replace_then_transfer):
            self.scan()
        self.scan()
        self.assertEqual(self.calls(), [])
        self.scan()
        self.assertEqual((self.remote / "plan").read_text(), "revised")

    def test_only_visible_regular_files_in_drop_folder(self):
        self.scan()
        files = self.drop.parent
        source = files / "local"
        source.write_text("private")
        (files / "attachments").mkdir()
        (files / "attachments/edited").write_text("private")
        (self.drop / "nested").mkdir()
        (self.drop / "nested/private").touch()
        (self.drop / "symlink").symlink_to(source)
        os.link(source, self.drop / "hardlink")
        os.mkfifo(self.drop / "pipe")
        for name in (
            ".DS_Store",
            "a.tmp",
            "a.PART",
            "a.partial",
            "backup~",
            "a.crdownload",
            "back\\slash",
            "control\nname",
            "a" * 241,
        ):
            (self.drop / name).touch()
        self.scan()
        self.scan()
        self.assertIn("skipped symlink", self.status())
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.remote.exists())

    def test_old_artifact_copies_stay_local_until_edited(self):
        self.drop.mkdir(parents=True)
        (self.mirror / "work/.state").mkdir()
        old = self.drop / "local.txt"
        old.write_text("local edits to a published file")
        self.scan()
        self.scan()
        self.state.clear()
        self.scan()
        self.scan()
        self.assertIn("kept local local.txt", self.status())
        self.assertEqual(self.calls(), [])
        self.assertEqual(old.read_text(), "local edits to a published file")
        old.write_text("new version")
        self.scan()
        self.scan()
        self.assertEqual((self.remote / "local.txt").read_text(), "new version")

    def test_other_preexisting_files_also_stay_local(self):
        self.drop.mkdir(parents=True)
        (self.drop / "private.txt").touch()
        self.scan()
        self.scan()
        self.assertIn("kept local private.txt", self.status())
        self.assertEqual(self.calls(), [])

    def test_worker_scope_and_shutdown(self):
        with patch.object(uploads.threading, "Thread") as thread:
            for contexts in (None, [], "work", ["work", "../other"], ["work", None]):
                with uploads.background_uploads(HOST, contexts, transport=self.socket):
                    pass
            thread.assert_not_called()
        self.assertFalse(self.mirror.exists())
        other = self.mirror / "other/files/uploads"
        other.mkdir(parents=True)
        (other / "private").write_text("private")
        (self.mirror / "blocked").symlink_to(self.mirror / "other")
        self.scan()
        with patch.object(uploads, "INTERVAL", 0.02):
            with uploads.background_uploads(
                HOST, ["blocked", "work"], transport=self.socket
            ):
                (self.drop / "plan.txt").write_text("session")
                self.wait((self.remote / "plan.txt").exists)
            (self.drop / "after").touch()
            time.sleep(0.12)
        self.assertEqual(len(self.calls()), 1)
        self.assertFalse((self.server / "blocked/files").exists())
        self.assertFalse((self.server / "other/files").exists())
        self.assertFalse((self.mirror / "other/.upload-receipts").exists())

    def test_stop_interrupts_stalled_gateway(self):
        self.scan()
        with (
            patch.object(uploads, "INTERVAL", 0.02),
            patch.dict(os.environ, TEST_MODE="hang"),
        ):
            with uploads.background_uploads(HOST, ["work"], transport=self.socket):
                (self.drop / "job").touch()
                log = self.home / "calls"
                self.wait(lambda: log.exists() and log.stat().st_size)
        self.assertEqual(self.calls(), ["hang"])
        self.wait((self.home / "closed").is_file)
        self.assertIn("unconfirmed job", self.status())


if __name__ == "__main__":
    unittest.main()
