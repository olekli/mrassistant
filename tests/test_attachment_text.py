"""Synthetic, offline attachment inspection checks."""

import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples/pilot"))

import attachment_text as reader


def pdf(text=b"Room 21"):
    """Make a single-page PDF with an optional text object and a valid xref."""
    content = b"BT /F1 14 Tf 50 700 Td (" + text + b") Tj ET" if text else b""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content),
    ]
    data = b"%PDF-1.4\n"
    xref = b"xref\n0 6\n0000000000 65535 f \n"
    for i, body in enumerate(objects, 1):
        xref += b"%010d 00000 n \n" % len(data)
        data += b"%d 0 obj\n%s\nendobj\n" % (i, body)
    trailer = (
        b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % len(data)
    )
    return data + xref + trailer


class AttachmentTextTests(unittest.TestCase):
    def test_offsets_are_in_sanitized_characters(self):
        value = "ü" * reader.PAGE + "\r\nα\x1b\u202eβ\tγ"
        data = value.encode("utf-8-sig")
        first = reader.extract(data, "text/markdown", 0)
        self.assertEqual(first["text"], "ü" * reader.PAGE)
        self.assertEqual(first["next_offset"], reader.PAGE)
        self.assertFalse(first["truncated"])
        last = reader.extract(data, "text/markdown", first["next_offset"])
        self.assertEqual(last["text"], "\nαβ\tγ")
        self.assertIsNone(last["next_offset"])

    def test_charsets_and_size_limits(self):
        result = reader.extract(b"Gr\xfc\xdfe", 'text/csv; charset="ISO-8859-1"', 0)
        self.assertEqual(result["text"], "Grüße")
        with patch.object(reader, "MAX_OUTPUT", 5):
            page = reader.extract("abc€".encode(), "text/plain", 0)
            self.assertEqual(
                page, {"text": "abc", "truncated": True, "next_offset": None}
            )
            exact = reader.extract(b"12345", "application/json", 0)
            self.assertFalse(exact["truncated"])
        with patch.object(reader, "MAX_INPUT", 3):
            self.assertIn("problem", reader.extract(b"1234", "text/plain", 0))

    def test_unsupported_content_and_invalid_offsets_never_launch_a_converter(self):
        with patch.object(subprocess, "run") as run:
            for data, mime, offset in (
                (b"<script>0</script>", "text/html", 0),
                (b"x", "application/octet-stream", 0),
                (b"x", "text/plain; charset=unicode_escape", 0),
                (b"x\x00y", "text/plain", 0),
                (b"\xed\xa0\x80", "text/plain", 0),
                (b"x", "text/calendar", 1),
                (b"x", "application/pdf", 0),
                (pdf(), "application/pdf", -1),
                (pdf(), "application/pdf", True),
            ):
                with self.subTest(mime=mime, offset=offset):
                    result = reader.extract(data, mime, offset)
                    self.assertEqual(set(result), {"problem"})
            run.assert_not_called()

    def test_pdf_conversion_errors_are_private(self):
        for error in (OSError("private"), subprocess.TimeoutExpired("private", 5)):
            with patch.object(subprocess, "run", side_effect=error):
                result = reader.extract(pdf(), "application/pdf", 0)
            self.assertEqual(set(result), {"problem"})
            self.assertNotIn("private", result["problem"])

    @unittest.skipUnless(
        all(Path("/usr/bin", p).exists() for p in ("prlimit", "pdftotext")),
        "requires the Linux mailbox worker utilities",
    )
    def test_real_pdf_converter_and_output_limit(self):
        result = reader.extract(pdf(), "application/pdf", 0)
        self.assertEqual(result["text"].strip(), "Room 21")
        self.assertFalse(result["truncated"])
        blank = reader.extract(pdf(b""), "application/pdf", 0)
        self.assertIn("OCR", blank["problem"])
        invalid = reader.extract(b"%PDF-1.7\ninvalid", "application/pdf", 0)
        self.assertIn("problem", invalid)
        with patch.object(reader, "MAX_OUTPUT", 4):
            result = reader.extract(pdf(), "application/pdf", 0)
            self.assertEqual(
                result, {"text": "Room", "truncated": True, "next_offset": None}
            )


if __name__ == "__main__":
    unittest.main()
