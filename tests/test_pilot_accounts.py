"""Private temporary credentials and synthetic provider replies only."""

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "examples/pilot"), str(ROOT / "src")]

import accounts

MAIL = {"credential_ref": "work", "address": "alex@example.test", "imap_host": "imap.example.test"}
CAL = {
    "credential_ref": "planning",
    "username": "alex",
    "collection_url": "https://dav.example.test/team/",
}
RAW = b"""From: Pat <pat@example.test>
Subject: Test message
Message-ID: <hello@example.test>
References: <prior@example.test>
Content-Type: text/html; charset=utf-8

<p>Meet in room 202.</p><script>hidden</script>"""
ICAL = """BEGIN:VCALENDAR
BEGIN:VEVENT
DTSTART:zzzT140000Z
DTEND:zzzT143000Z
SUMMARY:Lunch
END:VEVENT
END:VCALENDAR""".replace("zzz", dt.date.today().strftime("%Y%m%d"))
DAV = f"""<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
<d:response><d:href>/team/lunch.ics</d:href><d:propstat>
<d:prop><c:calendar-data>{ICAL}</c:calendar-data></d:prop>
<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>""".encode()


class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / "accounts"
        self.directory.mkdir()
        mount = self.directory / "..generation"
        mount.mkdir()
        for settings in (MAIL, CAL):
            name = settings["credential_ref"]
            (mount / name).write_text(json.dumps({**settings, "password": "private-example"}))
            (self.directory / name).symlink_to(mount / name)
        self.call = Mock()
        self.sync = accounts.Accounts(self.directory, self.call, "UTC")
        self.config = {
            "contexts": {
                "first": {"mail": ["work"], "calendars": ["planning"]},
                "shared": {"calendars": ["planning"]},
            },
            "mail": {"work": dict(MAIL)},
            "calendar": {"planning": dict(CAL)},
        }
        imap = patch.object(accounts.imaplib, "IMAP4_SSL")
        https = patch.object(accounts.http.client, "HTTPSConnection")
        self.imap, self.https = imap.start(), https.start()
        self.addCleanup(imap.stop)
        self.addCleanup(https.stop)
        self.client = self.imap.return_value.__enter__.return_value
        self.client.select.return_value = ("OK", [b"1"])
        self.client.response.side_effect = [(None, [b"12"]), (None, [b"102"])]
        self.client.uid.side_effect = [
            ("OK", [b"101"]),
            (
                "OK",
                [
                    (f"3 (UID 101 RFC822.SIZE {len(RAW)} BODY[]<0> {{{len(RAW)}}}".encode(), RAW),
                    b" FLAGS (\\Seen))",
                ],
            ),
        ]
        self.response = self.https.return_value.getresponse.return_value
        self.response.status = 207
        self.response.read.return_value = DAV

    def test_selected_accounts_only_and_no_secret_in_payload(self):
        self.sync.poll({**self.config, "contexts": {}})
        self.imap.assert_not_called()
        self.https.assert_not_called()
        self.call.side_effect = [51, 101, 1]
        self.sync.poll(self.config)
        self.client.select.assert_called_once_with("INBOX", readonly=True)
        self.client.uid.assert_any_call("SEARCH", None, "UID", "52:101", "UNDELETED")
        self.assertIn("BODY.PEEK[]", self.client.uid.call_args.args[-1])
        self.assertEqual(self.client.uid.call_count, 2)
        cursor, mail, calendar = self.call.call_args_list
        self.assertEqual(cursor.kwargs["initial"], 51)
        self.assertEqual(cursor.kwargs["validity"], 12)
        delivery = mail.kwargs["delivery"]
        self.assertEqual(delivery["uid"], 101)
        self.assertTrue(delivery["mail"]["seen"])
        self.assertEqual(delivery["parents"], ["prior@example.test"])
        self.assertEqual(delivery["body"], "Meet in room 202.")
        self.assertNotIn("hidden", str(delivery["details"]))
        self.assertNotIn("private-example", str(self.call.call_args_list))
        self.https.assert_called_once()
        self.assertEqual(self.https.return_value.request.call_args.args[:2], ("REPORT", "/team/"))
        self.assertEqual(calendar.kwargs["account"], "planning")
        self.assertEqual(calendar.kwargs["events"][0]["title"], "Lunch")
        self.assertTrue(calendar.kwargs["events"][0]["start"].endswith("T14:00"))
        self.sync.poll({**self.config, "contexts": {"single": {"calendars": ["planning"]}}})
        self.https.assert_called_once()

    def test_no_retargeting_or_credential_traversal(self):
        for kind, name, key, value in (
            ("mail", "work", "address", "someone@example.test"),
            ("mail", "work", "imap_host", "other.example.test"),
            ("mail", "work", "imap_port", 65535),
            ("calendar", "planning", "username", "other"),
            ("calendar", "planning", "collection_url", "https://dav.example.test/change/"),
            ("calendar", "planning", "credential_ref", "../../planning"),
        ):
            with self.subTest(field=key), self.assertRaises(ValueError):
                accounts.secret(self.directory, {**self.config[kind][name], key: value}, kind)
        (self.directory / "outside").symlink_to(self.directory.parent)
        with self.assertRaises(ValueError):
            accounts.secret(self.directory, {**MAIL, "credential_ref": "outside"}, "mail")
        self.config["mail"]["work"]["imap_host"] = "elsewhere.example.test"
        self.config["calendar"]["planning"]["collection_url"] = "https://another.example.test/read/"
        with self.assertRaises(ValueError):
            self.sync.poll(self.config)
        self.imap.assert_not_called()
        self.https.assert_not_called()
        self.assertIsNone(self.call.call_args.kwargs["events"])

    def test_protect_last_snapshot_from_provider_failures(self):
        for status, data in [
            (302, DAV),
            (200, DAV),
            (207, b"<invalid/>"),
            (207, DAV.replace(b"200 OK", b"404 Not Found")),
            (207, b"<!DOCTYPE test>" + DAV),
        ]:
            self.response.status = status
            self.response.read.return_value = data
            with self.subTest(status=status), self.assertRaises(ValueError):
                self.sync.poll({**self.config, "contexts": {"one": {"calendars": ["planning"]}}})
            self.assertIsNone(self.call.call_args.kwargs["events"])
        self.assertEqual(self.https.call_count, 5)

    def test_uid_mismatch_does_not_advance_cursor_or_block_calendar(self):
        self.client.uid.side_effect = [
            ("OK", [b"101"]),
            ("OK", [(b"1 (UID 102 FLAGS () RFC822.SIZE 1", b"x")]),
        ]
        self.call.side_effect = [100, 1]
        with self.assertRaises(ValueError):
            self.sync.poll(self.config)
        self.assertEqual(
            [x.args[0] for x in self.call.call_args_list], ["account_mail", "account_calendar"]
        )
        self.assertTrue(self.call.call_args.kwargs["events"])


if __name__ == "__main__":
    unittest.main()
