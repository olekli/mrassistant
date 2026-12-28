"""Use real Maildir reads and synthetic, read-only IMAP and Slack projections."""

import hashlib
import sys
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "examples/pilot"), str(ROOT / "src")]

from mailbox_source import Mailbox
from reading import reading
from task_sources import LIMIT, messages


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
