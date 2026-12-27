"""Verify Seen outcomes with synthetic Maildir identities and an IMAP double."""

import sys
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "examples/pilot"), str(ROOT / "src")]

import flags
from imap_seen import DuplicateMessageID, set_seen

ENTRY = {
    "id": "local",
    "external": "mail@demo.test",
    "unique": True,
    "uid": 91,
    "key": "source",
    "fingerprint": "a" * 64,
    "revision": 8,
    "seen": True,
}
EXACT = ("OK", [(b"1 FETCH", b"Message-ID: <mail@demo.test>\r\n\r\n")])
PENDING = {"id": "local", "revision": 8, "verified": False}


class FlagTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.client.select.return_value = ("OK", [])
        self.client.response.return_value = ("UIDVALIDITY", [b"500"])
        self.mailbox = Mock(root=ROOT, uids={91}, validity=500)
        self.flags = flags.Flags(self.mailbox, writable=True)
        self.flags.next_pull = float("inf")

    def sync(self, *entries):
        results = []

        def invoke(op, **args):
            if op == "flags":
                return entries or [ENTRY]
            self.assertEqual(op, "flag_result")
            results.append(args)

        cfg = {"host": "imap.invalid", "user": "fixture", "pass": "test-only"}
        with (
            patch.object(flags, "account", return_value=cfg),
            patch.object(flags.imaplib, "IMAP4_SSL", return_value=nullcontext(self.client)),
        ):
            self.flags.sync(invoke)
        return results

    def assert_no_store(self):
        self.assertNotIn("STORE", [c.args[0] for c in self.client.uid.call_args_list])
        self.assertFalse(self.flags.last)

    def test_missing_and_duplicate_local_ids_need_no_imap_lookup(self):
        self.assertEqual(
            self.sync(
                dict(ENTRY, external=None, unique=False),
                dict(ENTRY, id="second", unique=False, seen=False),
            ),
            [
                dict(PENDING, exception="missing"),
                dict(PENDING, id="second", exception="duplicate"),
            ],
        )
        self.mailbox.read.assert_not_called()
        self.client.uid.assert_not_called()
        self.assert_no_store()

    def test_exact_remote_duplicates_are_rejected_before_store(self):
        responses = [("OK", [b"91 92"]), EXACT, EXACT]
        self.client.uid.side_effect = responses
        self.assertEqual(self.sync(), [dict(PENDING, exception="duplicate")])
        self.mailbox.read.assert_called_once_with(ENTRY["key"], ENTRY["fingerprint"])
        self.client.uid.side_effect = responses
        with self.assertRaises(DuplicateMessageID) as raised:
            set_seen(self.client, ENTRY["external"], True)
        self.assertIsInstance(raised.exception, ValueError)
        self.assert_no_store()

    def test_only_exact_ids_count_and_other_entries_still_apply(self):
        self.client.uid.side_effect = [
            ("OK", [b"91 92"]),
            EXACT,
            ("OK", [(b"2 FETCH", b"Message-ID: <mail@demo.test> (other)\r\n\r\n")]),
            ("OK", []),
            ("OK", [rb"1 (UID 91 FLAGS (\Seen))"]),
        ]
        self.assertEqual(
            self.sync(dict(ENTRY, id="first", unique=False), ENTRY),
            [dict(PENDING, id="first", exception="duplicate"), dict(PENDING, verified=True)],
        )
        self.assertIn(
            call("STORE", b"91", "+FLAGS.SILENT", r"(\Seen)"),
            self.client.uid.call_args_list,
        )
        self.assertEqual(self.flags.last, {91: True})

    def test_transient_identity_failures_stay_pending(self):
        for responses in (
            [("OK", [b""])],
            [("OK", [b"92"]), EXACT],
            [("OK", [b"91 91"]), EXACT, EXACT],
            [("NO", [])],
            [OSError("network unavailable")],
        ):
            with self.subTest(responses=responses):
                self.client.uid.side_effect = responses
                self.assertEqual(self.sync(), [PENDING])
        self.client.response.return_value = ("UIDVALIDITY", [b"501"])
        self.assertEqual(self.sync(), [PENDING])
        self.client.response.return_value = ("UIDVALIDITY", [b"500"])
        self.mailbox.read.side_effect = ValueError("Mail fingerprint changed")
        self.assertEqual(self.sync(), [PENDING])
        self.mailbox.uids.clear()
        self.assertEqual(self.sync(), [PENDING])
        self.assert_no_store()

    def test_lost_store_receipt_stays_pending(self):
        self.client.uid.side_effect = [("OK", [b"91"]), EXACT, OSError("reply lost")]
        self.assertEqual(self.sync(), [PENDING])
        self.assertEqual(self.client.uid.call_args.args[0], "STORE")
        self.assertFalse(self.flags.last)


if __name__ == "__main__":
    unittest.main()
