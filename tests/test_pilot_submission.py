"""Use a fake transport only. No account, external SMTP or real mail."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from email.parser import BytesParser
from email.policy import SMTP
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples/pilot"))
from submission import Sender, accounts, serialize


def fake_msmtp(root, senders=("me@signup.test", "team@signup.test")):
    config = root / "msmtprc"
    config.write_text(
        "defaults\nauth on\ntls on\ntls_certcheck off\nlogfile /tmp/ignored\n"
        + "".join(
            f"account profile-{n}\nhost smtp.invalid\nfrom {sender}\n"
            "user example\npassword synthetic-only\n"
            for n, sender in enumerate(senders)
        )
    )
    config.chmod(0o600)
    stub = root / "msmtp"
    stub.write_text(
        f"#!{sys.executable}\n"
        """import json, sys
from pathlib import Path
root = Path(__file__).parent
with (root / "submitted.jsonl").open("a") as log:
    print(json.dumps(sys.argv[1:]), file=log)
(root / "submitted.eml").write_bytes(sys.stdin.buffer.read())
if (root / "fail").exists():
    sys.exit(75)
"""
    )
    stub.chmod(0o700)
    return config


class SubmissionTests(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.root = Path(private.name)
        # Restrict the search path so a missing stub cannot run a real msmtp.
        path = patch.dict(os.environ, PATH=str(self.root))
        path.start()
        self.addCleanup(path.stop)
        self.config = fake_msmtp(self.root)
        self.sender = Sender(self.root, self.config)
        self.row = {
            "id": str(uuid4()),
            "revision": 7,
            "from": "team@signup.test",
            "to": "Alice+reply@receiver.test",
            "subject": "Re: Rückfrage zur Lieferung",
            "body": "Guten Tag,\n\n.\n\nbitte am Freitag.\nGrüße\n\tTest ",
            "parent": "origin@orders.test",
            "references": ["first@orders.test", "origin@orders.test"],
        }

    def test_exact_submission(self):
        self.sender.call = Mock(side_effect=[self.row, True, None])
        self.assertTrue(self.sender.step())
        self.assertFalse(self.sender.step())
        self.assertEqual(self.sender.senders, ["me@signup.test", "team@signup.test"])
        self.assertEqual(
            self.sender.call.call_args_list[0].kwargs, {"senders": self.sender.senders}
        )
        self.sender.call.assert_any_call(
            "submission_result", id=self.row["id"], revision=7, outcome="sent"
        )
        args = json.loads((self.root / "submitted.jsonl").read_text())
        self.assertEqual(args[:2], ["-C", str(self.config)])
        self.assertEqual(args[-2:], ["--", self.row["to"]])
        self.assertNotIn("--read-recipients", args)
        for flag in (
            "--account=profile-1",
            "--from=team@signup.test",
            "--tls=on",
            "--tls-certcheck=on",
            "--tls-trust-file=system",
            "--logfile=",
            "--syslog=off",
            "--aliases=",
        ):
            self.assertIn(flag, args)
        raw = (self.root / "submitted.eml").read_bytes()
        mail = BytesParser(policy=SMTP).parsebytes(raw)
        self.assertEqual(mail["To"], self.row["to"])
        self.assertEqual(mail["From"], self.row["from"])
        self.assertEqual(mail["Subject"], self.row["subject"])
        self.assertEqual(mail.get_content_type(), "text/plain")
        self.assertEqual(mail.get_content().replace("\r\n", "\n"), self.row["body"])
        self.assertIsNone(mail["Cc"])
        self.assertIsNone(mail["Bcc"])
        self.assertIsNotNone(mail["Date"].datetime)
        self.assertEqual(mail["Message-ID"], f"<reply.{self.row['id']}@signup.test>")
        self.assertEqual(mail["In-Reply-To"], "<origin@orders.test>")
        self.assertEqual(mail["References"], "<first@orders.test> <origin@orders.test>")

    def test_thread_headers(self):
        msg = serialize(dict(self.row, parent=None, references=[]))
        self.assertNotIn(b"In-Reply-To:", msg)
        self.assertNotIn(b"References:", msg)
        parent = "a" * 180 + "@orders.test"
        msg = serialize(dict(self.row, parent=parent, references=[parent]))
        for header in ("In-Reply-To", "References"):
            self.assertIn(f"{header}: <{parent}>\r\n".encode(), msg)

    def test_cc_header_and_envelope_match_the_reviewed_addresses(self):
        long_domain = ".".join(["x" * 60] * 3 + ["test"])
        cc = ["Team+news@receiver.test", "qa@example.test"] + [
            f"{i:02}{'a' * 62}@{long_domain}" for i in range(18)
        ]
        self.assertEqual(self.sender.submit(dict(self.row, cc=cc)), "sent")
        args = json.loads((self.root / "submitted.jsonl").read_text())
        self.assertEqual(args[args.index("--") + 1 :], [self.row["to"], *cc])
        self.assertNotIn("--read-recipients", args)
        raw = (self.root / "submitted.eml").read_bytes()
        self.assertLessEqual(max(map(len, raw.split(b"\r\n"))), 998)
        mail = BytesParser(policy=SMTP).parsebytes(raw)
        self.assertEqual(mail["To"], self.row["to"])
        self.assertEqual(len(mail.get_all("Cc")), 1)
        self.assertFalse(mail["Cc"].defects)
        self.assertEqual([item.addr_spec for item in mail["Cc"].addresses], cc)
        self.assertIsNone(mail["Bcc"])
        self.assertEqual(mail["In-Reply-To"], "<origin@orders.test>")

    def test_empty_cc_omitted_from_new_mail(self):
        row = dict(self.row, cc=[], bcc=None, parent=None, references=[])
        self.assertEqual(self.sender.submit(row), "sent")
        args = json.loads((self.root / "submitted.jsonl").read_text())
        self.assertEqual(args[args.index("--") + 1 :], [row["to"]])
        raw = (self.root / "submitted.eml").read_bytes()
        mail = BytesParser(policy=SMTP).parsebytes(raw)
        self.assertIsNone(mail["Cc"])
        self.assertIsNone(mail["Bcc"])

    def test_blind_copy_only_in_envelope(self):
        cc = "Copy@receiver.test"
        bcc = "archive+private@signup.test"
        row = dict(self.row, cc=[cc], bcc=bcc)
        self.assertEqual(self.sender.submit(row), "sent")
        args = json.loads((self.root / "submitted.jsonl").read_text())
        self.assertEqual(args[args.index("--") + 1 :], [row["to"], cc, bcc])
        self.assertNotIn("--read-recipients", args)
        raw = (self.root / "submitted.eml").read_bytes()
        self.assertNotIn(bcc.encode(), raw)
        mail = BytesParser(policy=SMTP).parsebytes(raw)
        self.assertEqual(mail["To"], row["to"])
        self.assertEqual(mail["Cc"], cc)
        self.assertIsNone(mail["Bcc"])
        self.assertEqual(mail.get_content().replace("\r\n", "\n"), row["body"])

    def test_reject_duplicate_blind_copy(self):
        cc = "Copy@receiver.test"
        for bcc in (self.row["to"], self.row["to"].lower(), cc, cc.lower()):
            with self.subTest(bcc=bcc):
                row = dict(self.row, cc=[cc], bcc=bcc)
                self.assertEqual(self.sender.submit(row), "unsent")
        self.assertFalse((self.root / "submitted.jsonl").exists())

    def test_invalid_claims_rejected_before_starting_msmtp(self):
        for key, value in [
            ("id", "invalid"),
            ("revision", 0),
            ("cc", "unreviewed@signup.test"),
            ("cc", None),
            ("cc", [None]),
            ("cc", [""]),
            ("cc", [self.row["to"].lower()]),
            ("cc", ["Copy@example.test", "copy@example.test"]),
            ("cc", ["bad@EXAMPLE.TEST"]),
            ("cc", ["One Person <one@signup.test>"]),
            ("cc", ["one@signup.test, two@signup.test"]),
            ("cc", ["one@signup.test\r\nBcc: extra@example.test"]),
            ("cc", ["-t@example.test"]),
            ("cc", [f"extra{i}@example.test" for i in range(21)]),
            ("bcc", ["unreviewed@signup.test"]),
            ("bcc", False),
            ("bcc", ""),
            ("bcc", "archive@SIGNUP.TEST"),
            ("bcc", "Archive <archive@signup.test>"),
            ("bcc", "one@signup.test,two@signup.test"),
            ("bcc", "archive@signup.test\r\nCc: extra@example.test"),
            ("bcc", "-t@example.test"),
            ("unexpected", "extra@signup.test"),
            ("from", "not-configured@signup.test"),
            ("to", "x@example.test, y@example.test"),
            ("to", "--read-recipients"),
            ("to", "One Person <one@signup.test>"),
            ("subject", "Hi\nBcc: extra@example.test"),
            ("subject", "=?UTF-8?B?SGk=?="),
            ("body", " \n"),
            ("body", "ü" * 16385),
            ("body", "hello\rthere"),
            ("body", "important\u202edetails"),
            ("references", ["bad>\n", self.row["parent"]]),
            ("parent", "mismatch@example.test"),
        ]:
            with self.subTest(key=key):
                row = dict(self.row, **{key: value})
                self.sender.call = Mock(side_effect=[row, True])
                self.assertTrue(self.sender.step())
                self.sender.call.assert_called_with(
                    "submission_result",
                    id=row["id"],
                    revision=row["revision"],
                    outcome="unsent",
                )
        self.assertFalse((self.root / "submitted.jsonl").exists())

    def test_sender_configuration(self):
        for raw in [
            "",
            "account other\n",
            "account team\nfrom *@signup.test",
            "account team\nfrom %F@signup.test",
            "account team\nfrom a@signup.test\nfrom b@signup.test",
            "account team\nfrom a@signup.test\naccount backup\nfrom a@signup.test",
            "account team\nfrom a@signup.test\naccount team\nfrom b@signup.test",
        ]:
            self.config.write_text(raw)
            with self.assertRaises(ValueError):
                accounts(self.config)
        fake_msmtp(self.root, ["team@signup.test"])
        self.assertEqual(self.sender.submit(self.row), "unsent")
        self.assertFalse((self.root / "submitted.jsonl").exists())

    def test_uncertain_status_does_not_retry(self):
        (self.root / "fail").touch()
        self.row["cc"] = ["team@example.test"]
        self.sender.call = Mock(side_effect=[self.row, OSError(), None])
        with self.assertRaises(OSError):
            self.sender.step()
        self.sender.call.assert_called_with(
            "submission_result", id=self.row["id"], revision=7, outcome="unknown"
        )
        self.assertFalse(self.sender.step())
        self.assertEqual(
            len((self.root / "submitted.jsonl").read_text().splitlines()), 1
        )
        with patch(
            "submission.subprocess.run",
            side_effect=subprocess.TimeoutExpired("msmtp", 60),
        ) as invoke:
            self.assertEqual(self.sender.submit(self.row), "unknown")
            invoke.assert_called_once()


if __name__ == "__main__":
    unittest.main()
