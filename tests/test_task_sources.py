"""Use real Maildir reads and synthetic, read-only IMAP and Slack projections."""

import hashlib
import sys
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "examples/pilot"), str(ROOT / "src"), str(ROOT / "tests")]

from mailbox_source import Mailbox
from reading import reading
from task_sources import DOCUMENT_LIMIT, LIMIT, messages
from test_attachment_text import pdf


class TaskSourceTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.mailbox = Mailbox(scratch.name, scratch.name)
        (self.mailbox.inbox / "new").mkdir(parents=True)
        (self.mailbox.inbox / "cur").mkdir()
        self.key = "1234.5678.local,U=7"
        self.file = self.mailbox.inbox / "cur" / (self.key + ":2,S")
        msg = EmailMessage()
        msg["From"] = "private@example.test"
        msg.set_content("HTML only")
        msg.add_alternative(
            "<p>Forwarded message</p><p>Please book room 12.</p><script>private script</script>",
            subtype="html",
        )
        msg.add_attachment(b"private attachment", maintype="application", subtype="pdf")
        raw = msg.as_bytes()
        self.file.write_bytes(raw)
        common = dict(
            date="2026-12-27",
            subject="Workshop https://example.test/private",
            revision=3,
            notes=[1],
            summary="private generated summary",
        )
        self.primary = dict(
            common, source="mail", key=self.key, fingerprint=hashlib.sha256(raw).hexdigest()
        )
        self.imap = dict(common, source="mail", body="Bring pens https://example.test/private")
        self.slack = dict(
            common,
            source="slack",
            notes=[0],
            posts=[
                dict(time="12:30", author="Sam", text="Room 9?", own=False),
                dict(time="12:45", author="private", text="Room 12.", own=True),
            ],
        )

    def test_only_original_text_and_note_indexes_reach_the_model(self):
        result = messages(self.mailbox, [self.primary, self.slack, self.imap])
        self.assertEqual([r["notes"] for r in result], [[1], [0], [1]])
        for r in result:
            self.assertEqual(set(r), {"source", "notes", "date", "subject", "body"})
            self.assertEqual(r["subject"], "Workshop [link]")
        self.assertNotIn("private", str(result))
        self.assertIn("Please book room 12.", result[0]["body"])
        self.assertNotIn("HTML only", result[0]["body"])
        self.assertEqual(result[1]["body"], "[12:30] Sam: Room 9?\n[12:45] You: Room 12.")
        self.assertEqual(result[2]["body"], "Bring pens [link]")

    def test_changed_or_missing_mail_never_falls_back_to_summary(self):
        self.file.write_bytes(b"Replacement")
        with self.assertRaises(ValueError):
            messages(self.mailbox, [self.primary])
        self.file.unlink()
        with self.assertRaises(KeyError):
            messages(self.mailbox, [self.primary])
        for value in (
            "old summary",
            dict(self.slack, posts=[]),
            dict(self.imap, notes=["private"]),
        ):
            with self.assertRaises(ValueError):
                messages(self.mailbox, [value])

    def store(self, msg):
        raw = msg.as_bytes()
        self.file.write_bytes(raw)
        return dict(
            self.primary,
            fingerprint=hashlib.sha256(raw).hexdigest(),
            notes=[],
            subject="Billing",
            inspect_attachments=True,
        )

    @unittest.skipUnless(
        all(Path("/usr/bin", p).exists() for p in ("prlimit", "pdftotext")),
        "requires Linux PDF utilities",
    )
    def test_only_the_requested_verified_attachment_is_inspected(self):
        msg = EmailMessage()
        msg.set_content("See attached invoice.pdf.")
        msg.add_attachment(
            pdf(b"Heat load calculation"),
            maintype="application",
            subtype="pdf",
            filename="invoice.pdf",
        )
        msg.add_attachment("Private supplement", filename="invoice-extra.txt")
        source = self.store(msg)
        with patch.object(self.mailbox, "read", wraps=self.mailbox.read) as read:
            (row,) = messages(self.mailbox, [source], routing_notes=[])
            read.assert_called_once_with(source["key"], source["fingerprint"])
        self.assertEqual(
            row["attachments"], [{"status": "available", "text": "Heat load calculation"}]
        )
        self.assertNotIn("Private supplement", str(row))
        with patch("attachment_text._pdf") as extract:
            self.assertNotIn("attachments", messages(self.mailbox, [source])[0])
            self.assertNotIn(
                "attachments",
                messages(self.mailbox, [dict(source, inspect_attachments=False)], routing_notes=[])[
                    0
                ],
            )
            self.file.write_bytes(b"Changed")
            with self.assertRaises(ValueError):
                messages(self.mailbox, [source], routing_notes=[])
            extract.assert_not_called()

    def test_attachment_evidence_is_bounded_and_skips_links_and_credentials(self):
        msg = EmailMessage()
        msg.set_content("Anbei die Rechnung 1234")
        msg.add_attachment(
            "Test https://example.test/secret\nIBAN private\nPassword: secret\n" + "word " * 1600,
            filename="Rechnung-1234.txt",
        )
        msg.add_attachment("Private supplement", filename="terms.txt")
        msg.add_attachment("Private info", filename="invoice-password-1234.txt")
        (row,) = messages(self.mailbox, [self.store(msg)], routing_notes=[])
        (doc,) = row["attachments"]
        self.assertEqual(doc["status"], "truncated")
        self.assertEqual(len(doc["text"]), DOCUMENT_LIMIT)
        self.assertTrue(doc["text"].startswith("Test [link]"))
        self.assertNotIn("private", str(row).lower())
        self.assertNotIn("secret", str(row))
        for i in range(3):
            msg.add_attachment("Another invoice", filename=f"Rechnung-{i}.txt")
        (row,) = messages(self.mailbox, [self.store(msg)], routing_notes=[])
        self.assertEqual(sum("text" in doc for doc in row["attachments"]), 2)
        self.assertEqual(row["attachments"][-1], {"status": "ambiguous"})

    def test_no_guessing_when_a_document_is_missing_ambiguous_or_unreadable(self):
        msg = EmailMessage()
        msg.set_content("See attached.")
        msg.add_attachment("Private note", filename="extra.txt")
        msg.add_attachment("Private details", filename="another.txt")
        source = self.store(msg)
        (row,) = messages(self.mailbox, [source], routing_notes=[])
        self.assertEqual(row["attachments"], [{"status": "ambiguous"}])
        (row,) = messages(
            self.mailbox, [dict(source, notes=[0])], routing_notes=[{"note": "Check invoice.pdf"}]
        )
        self.assertEqual(row["attachments"], [{"status": "missing"}])
        msg.add_attachment(
            b"Private invalid PDF", maintype="application", subtype="pdf", filename="invoice.pdf"
        )
        (row,) = messages(
            self.mailbox,
            [dict(self.store(msg), notes=[0])],
            routing_notes=[{"note": "Check invoice.pdf"}],
        )
        self.assertEqual(row["attachments"], [{"status": "unreadable"}])
        with patch("mail_attachments.parts", side_effect=ValueError("private")):
            (row,) = messages(self.mailbox, [self.store(msg)], routing_notes=[])
        self.assertEqual(row["attachments"], [{"status": "unreadable"}])
        (imap,) = messages(
            None,
            [dict(self.imap, body="See attached.", notes=[], inspect_attachments=True)],
            routing_notes=[],
        )
        self.assertEqual(imap["attachments"], [{"status": "missing"}])

    def test_imap_html_uses_visible_text_without_terminal_link_numbers(self):
        raw = b'Content-Type: text/html\n\n<p>Reserve <a href="https://example.test/private">room 7</a>.</p>'
        details = reading(raw, details=True, preview=True)
        self.assertIn("[1]", details["rendered"])
        row = dict(self.imap, body=details["rendered"], markup=details["markup"])
        (result,) = messages(None, [row])
        self.assertIn("Reserve room 7", result["body"])
        self.assertNotIn("[1]", result["body"])
        self.assertNotIn("private", str(result))

    def test_long_threads_keep_the_question_and_latest_reply(self):
        self.slack["posts"][0]["text"] += " " + "x" * (2 * LIMIT)
        self.imap["body"] = "ø" * (2 * LIMIT)
        slack, mail = messages(None, [self.slack, self.imap])
        self.assertIn("Room 9?", slack["body"])
        self.assertIn("Room 12.", slack["body"])
        for record in (slack, mail):
            self.assertLessEqual(len(record["body"]), LIMIT)
            self.assertIn("[Text truncated]", record["body"])


if __name__ == "__main__":
    unittest.main()
