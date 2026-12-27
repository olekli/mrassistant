"""Synthetic, read-only session upload requests through the mailbox adapter."""

import base64
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "examples/pilot"), str(ROOT / "src")]

import attachment_text
from mailbox_source import Handler
from test_attachment_text import pdf


class SessionUploads(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "contexts/work/files/uploads"
        self.folder.mkdir(parents=True)

    def request(self, *, snapshot=False, **args):
        handler = Mock()
        handler.server.mailbox.files = self.root
        query = {"uploads": {"context": "work", "offset": 0, **args}}
        if snapshot:
            query = {"upload_snapshot": {"context": "work", **args}}
        handler.rfile = io.BytesIO(json.dumps(query).encode() + b"\n")
        handler.wfile = io.BytesIO()
        Handler.handle(handler)
        return json.loads(handler.wfile.getvalue())

    def listed(self, **args):
        return self.request(limit=30, **args)["result"]["items"]

    def test_snapshot_is_private_and_bound_to_one_revision(self):
        data = bytes(range(256)) * 200
        path = self.folder / "Grüße.xyz"
        path.write_bytes(data)
        item, = self.listed()
        token = item["upload_id"]
        req = {"snapshot": True, "upload_id": token}
        self.assertEqual(self.request(**req)["result"], {
            **item, "data": base64.b64encode(data).decode(),
            "sha256": hashlib.sha256(data).hexdigest(),
        })
        self.assertIn("error", self.request(**req, path="Grüße.xyz"))
        self.assertIn("problem", self.request(**req, context="other")["result"])
        path.write_bytes(bytes(reversed(data)))
        self.assertIn("problem", self.request(**req)["result"])
        token = self.listed()[0]["upload_id"]
        os.link(path, self.folder / "other.bin")
        self.assertIn("problem", self.request(snapshot=True, upload_id=token)["result"])
        path.unlink()
        (self.folder / "other.bin").unlink()
        with path.open("wb") as file:
            file.truncate(attachment_text.MAX_INPUT + 1)
        token = self.listed()[0]["upload_id"]
        self.assertEqual(self.request(snapshot=True, upload_id=token)["result"], {"problem": "oversized"})

    def test_scoped_metadata_and_text_pages(self):
        self.assertEqual(self.listed(context="other"), [])
        self.assertFalse((self.root / "contexts/other").exists())
        path = self.folder / "Grüße.txt"
        path.write_text("ö" * attachment_text.PAGE + "\r\nLast\x1b.")
        other = self.root / "contexts/other/files/uploads"
        other.mkdir(parents=True)
        (other / path.name).write_text("Private text")
        (item,) = self.listed()
        self.assertEqual(set(item), {"filename", "size", "upload_id"})
        self.assertEqual(item["filename"], path.name)
        self.assertEqual(item["size"], path.stat().st_size)
        token = item["upload_id"]
        self.assertRegex(token, "^[a-f0-9]{64}$")
        self.assertIn("problem", self.request(context="other", upload_id=token)["result"])
        first = self.request(upload_id=token)["result"]
        self.assertEqual(first["text"], "ö" * attachment_text.PAGE)
        self.assertNotIn("data", first)
        last = self.request(upload_id=token, offset=first["next_offset"])["result"]
        self.assertEqual(last["text"], "\nLast.")
        self.assertIsNone(last["next_offset"])
        self.assertEqual([item], self.listed())

    def test_newest_first_and_stable_tie_breaks(self):
        for name, timestamp in (("old", 100), ("b", 200), ("a", 200)):
            path = self.folder / name
            path.touch()
            os.utime(path, (timestamp, timestamp))
        page = self.request(limit=2)["result"]
        self.assertEqual([row["filename"] for row in page["items"]], ["a", "b"])
        last = self.request(limit=2, offset=page["next_offset"])["result"]
        self.assertEqual([row["filename"] for row in last["items"]], ["old"])
        self.assertIsNone(last["next_offset"])

    def test_ignore_unpublished_and_special_files(self):
        private = self.folder.parent / "secret"
        private.write_text("Never disclose this")
        (self.folder / "link").symlink_to(private)
        os.link(private, self.folder / "hardlink")
        os.mkfifo(self.folder / "pipe")
        (self.folder / "nested").mkdir()
        (self.folder / "nested/file").touch()
        for name in (".partial", "unsafe\nname", "a\\b"):
            (self.folder / name).touch()
        self.assertEqual(self.listed(), [])
        self.folder.rename(self.folder.parent / "moved")
        self.folder.symlink_to(self.folder.parent)
        self.assertEqual(self.request(limit=1), {"error": "Source unavailable"})

    def test_file_replaced_or_changed_during_extraction(self):
        path = self.folder / "notes"
        path.write_text("abc")
        token = self.listed()[0]["upload_id"]
        new = self.folder / "new"
        new.write_text("xyz")
        os.utime(new, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns))
        new.replace(path)
        self.assertIn("problem", self.request(upload_id=token)["result"])

        def mutate(data, mime, offset):
            path.write_text("changed")
            return {"text": "Discard me"}

        with patch.object(attachment_text, "extract", side_effect=mutate):
            token = self.listed()[0]["upload_id"]
            result = self.request(upload_id=token)["result"]
            self.assertEqual(set(result), {"problem"})

    def test_size_binary_and_invalid_queries(self):
        path = self.folder / "file.bin"
        path.write_bytes(b"abc\0\xff")
        token = self.listed()[0]["upload_id"]
        self.assertIn("problem", self.request(upload_id=token)["result"])
        with patch.object(attachment_text, "MAX_INPUT", 2):
            result = self.request(upload_id=self.listed()[0]["upload_id"])["result"]
            self.assertIn("limit", result["problem"])
        for args in (
            {"context": "../work", "limit": 1},
            {"limit": 31},
            {"limit": 1, "offset": -1},
            {"upload_id": "../file"},
            {"upload_id": token, "path": "file.bin"},
            {"upload_id": token, "limit": 1},
            {"upload_id": token, "offset": True},
        ):
            with self.subTest(args=args):
                self.assertEqual(self.request(**args), {"error": "Source unavailable"})

    def test_exact_bytes_bypass_pdf_and_text_parsing_and_preserve_every_byte(self):
        data = b"%PDF-\r\n" + bytes(range(256)) * 17
        (self.folder / "binary.pdf").write_bytes(data)
        (item,) = self.listed()
        token = item["upload_id"]
        with patch.object(attachment_text, "extract", side_effect=AssertionError):
            page = self.request(upload_id=token, byte_count=4096)["result"]
            self.assertEqual(
                page, dict(item, offset=0, hex=data[:4096].hex(), next_offset=4096)
            )
            tail = self.request(
                upload_id=token, byte_count=4096, offset=page["next_offset"]
            )["result"]
            self.assertEqual(
                tail, dict(item, offset=4096, hex=data[4096:].hex(), next_offset=None)
            )
            self.assertEqual(bytes.fromhex(page["hex"] + tail["hex"]), data)
            eof = self.request(upload_id=token, byte_count=1, offset=len(data))["result"]
            self.assertEqual(eof, dict(item, offset=len(data), hex="", next_offset=None))
            for offset in (len(data) + 1, 2**53 - 1):
                result = self.request(upload_id=token, byte_count=1, offset=offset)["result"]
                self.assertEqual(set(result), {"problem"})
        (self.folder / "empty").touch()
        empty = next(row for row in self.listed() if row["size"] == 0)
        result = self.request(upload_id=empty["upload_id"], byte_count=1)["result"]
        self.assertEqual(result, dict(empty, offset=0, hex="", next_offset=None))

    def test_raw_range_reads_only_requested_bytes_beyond_text_limit(self):
        offset = attachment_text.MAX_INPUT + 15
        with (self.folder / "sparse").open("wb") as file:
            file.seek(offset)
            file.write(b"\xff\x00\x02")
        (item,) = self.listed()
        token = item["upload_id"]
        self.assertIn("limit", self.request(upload_id=token)["result"]["problem"])
        with patch.object(os, "pread", wraps=os.pread) as pread:
            page = self.request(upload_id=token, offset=offset, byte_count=2)["result"]
            self.assertEqual(page, dict(item, offset=offset, hex="ff00", next_offset=offset + 2))
            self.assertEqual(pread.call_count, 1)
            self.assertEqual(pread.call_args.args[1:], (2, offset))

    def test_raw_range_redacts_stale_ids_and_changed_files(self):
        path = self.folder / "binary"
        path.write_bytes(b"abc")
        token = self.listed()[0]["upload_id"]
        other = self.root / "contexts/other/files/uploads"
        other.mkdir(parents=True)
        (other / path.name).write_bytes(b"xyz")
        args = dict(upload_id=token, byte_count=3)
        self.assertEqual(set(self.request(context="other", **args)["result"]), {"problem"})
        with patch.object(os, "pread", return_value=b"a"):
            self.assertEqual(set(self.request(**args)["result"]), {"problem"})

        pread = os.pread

        def mutate(*params):
            data = pread(*params)
            path.write_bytes(b"changed")
            return data

        with patch.object(os, "pread", side_effect=mutate):
            self.assertEqual(set(self.request(**args)["result"]), {"problem"})
        self.assertEqual(set(self.request(**args)["result"]), {"problem"})
        args["upload_id"] = self.listed()[0]["upload_id"]
        path.unlink()
        path.symlink_to(other / path.name)
        self.assertEqual(set(self.request(**args)["result"]), {"problem"})

    def test_reject_invalid_ranges_unknown_codecs_and_mixed_modes(self):
        (self.folder / "binary").write_bytes(b"abc")
        token = self.listed()[0]["upload_id"]
        invalid = [
            {"byte_count": 1, "encoding": "utf-8"},
            {"byte_count": 1, "path": "../bad"},
            {"byte_count": 1, "limit": 1},
            {"byte_count": 1, "offset": 2**53},
            {"byte_count": 1, "offset": True},
            {"byte_count": 1, "offset": -1},
            {"encoding": "windows-1252", "offset": attachment_text.MAX_OUTPUT},
        ]
        invalid.extend({"byte_count": n} for n in (False, None, "8", 1.5, 0, -1, 4097))
        invalid.extend({"encoding": enc} for enc in ("", "rot13", "hex", "utf-7", None, 1, []))
        for args in invalid:
            with self.subTest(args=args):
                result = self.request(upload_id=token, **args)
                self.assertEqual(result, {"error": "Source unavailable"})

    def test_unicode_marks_and_explicit_encodings(self):
        path = self.folder / "data"
        for encoding in ("utf-16le", "utf-16be", "utf-32le", "utf-32be", "utf-8"):
            for mark in ("", "\ufeff"):
                with self.subTest(encoding=encoding, marked=bool(mark)):
                    path.write_bytes((mark + "Ä\r\n😀\t\x1b.").encode(encoding))
                    token = self.listed()[0]["upload_id"]
                    result = self.request(upload_id=token, encoding=encoding)["result"]
                    self.assertEqual(result["text"], "Ä\n😀\t.")
                    self.assertNotIn("hex", result)
                    if mark:
                        self.assertEqual(self.request(upload_id=token)["result"], result)
        path.write_bytes(b"\xff\xfeA")
        token = self.listed()[0]["upload_id"]
        self.assertIn("problem", self.request(upload_id=token)["result"])

    def test_non_unicode_text_and_character_offsets(self):
        path = self.folder / "data"
        for encoding, sample in (
            ("windows-1252", "€ “Müller”"),
            ("windows-1250", "Łódź"),
            ("iso-8859-1", "À bientôt"),
            ("iso-8859-15", "15 €"),
            ("mac-roman", "für Grüße"),
            ("cp437", "╔═══╗"),
            ("cp850", "Straße"),
            ("shift-jis", "東京"),
            ("gb18030", "北京"),
            ("big5", "國語"),
        ):
            with self.subTest(encoding=encoding):
                path.write_bytes(sample.encode(encoding))
                token = self.listed()[0]["upload_id"]
                result = self.request(upload_id=token, encoding=encoding)["result"]
                self.assertEqual(result["text"], sample)
                self.assertFalse(result["truncated"])

        # Split a multibyte character at both the page and decoder chunk boundaries.
        original = "a" + "東" * (attachment_text.PAGE + 2)
        path.write_bytes(original.encode("shift-jis"))
        args = dict(upload_id=self.listed()[0]["upload_id"], encoding="shift-jis")
        first = self.request(**args)["result"]
        self.assertEqual(first["next_offset"], attachment_text.PAGE)
        tail = self.request(**args, offset=first["next_offset"])["result"]
        self.assertEqual(first["text"] + tail["text"], original)
        self.assertIsNone(tail["next_offset"])
        with patch.object(attachment_text, "MAX_OUTPUT", 6):
            bounded = self.request(**args)["result"]
            self.assertTrue(bounded["truncated"])
            self.assertEqual(bounded["text"], "a東")

    @unittest.skipUnless(
        all(Path("/usr/bin", p).exists() for p in ("prlimit", "pdftotext")),
        "requires the Linux mailbox worker utilities",
    )
    def test_pdf(self):
        (self.folder / "Exam.PDF").write_bytes(pdf())
        token = self.listed()[0]["upload_id"]
        result = self.request(upload_id=token)["result"]
        self.assertEqual(result["text"].strip(), "Room 21")
        self.assertNotIn("data", result)


if __name__ == "__main__":
    unittest.main()
