"""Offline checks for reply style evidence, using only invented correspondence."""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "examples/pilot"), str(ROOT / "src")]

from correspondence import correspondence
from mailbox_source import Handler, Mailbox

CONTACT = "Lisa Müller <Lisa+test@Example.TEST>"
ACCOUNT = "Dr. Alex Meyer <alex@example.test>"
HISTORY = """Lieber Alex,

könntest du den privaten Anhang prüfen?

Liebe Grüße
Lisa

Am 12. Dezember 2026 schrieb Alex Meyer:
> Liebe Lisa,
>
> keine weiteren Details zum privaten Projekt.
>
> Viele Grüße
> Alex
"""


class IndexIdentityTests(unittest.TestCase):
    def test_primary_identity_omits_secrets_and_rejects_key_file_injection(self):
        account = dict(address="owner@example.test", aliases=[], login="unused-login")
        with tempfile.TemporaryDirectory() as root:
            path = Mailbox(root, root, account=account).config
            clean = path.read_text()
            self.assertIn(
                "[user]\nprimary_email=owner@example.test\nother_email=\n", clean
            )
            self.assertNotIn(account["login"], clean)
            for bad in ["x@a.test;", "x@a.test\n[database]", "x@a.test\\n", None]:
                with self.subTest(value=bad), self.assertRaises(ValueError):
                    Mailbox(root, root, account=dict(account, aliases=[bad]))
                self.assertEqual(path.read_text(), clean)
            self.assertNotIn("[user]", Mailbox(root, root).config.read_text())

    @unittest.skipUnless(shutil.which("notmuch"), "Requires the mail indexer")
    def test_primary_identity_read_back_by_notmuch(self):
        primary = "owner@example.test"
        aliases = ["lab+one@example.test", "lab.two@example.test"]
        account = dict(address=primary, aliases=[primary, *aliases])
        with tempfile.TemporaryDirectory() as root:
            box = Mailbox(root, root, account=account)
            for folder in ("new", "cur", "tmp"):
                (box.inbox / folder).mkdir(parents=True)
            (box.root / "index").mkdir()
            env = dict(
                PATH=os.environ["PATH"], HOME=root, NOTMUCH_CONFIG=str(box.config)
            )

            def index(*args):
                return subprocess.check_output(
                    ["notmuch", *args], env=env, timeout=15, text=True
                ).splitlines()

            index("new", "--no-hooks", "--quiet")
            self.assertEqual(index("config", "get", "user.primary_email"), [primary])
            self.assertEqual(index("config", "get", "user.other_email"), aliases)
            self.assertEqual(
                index("config", "get", "maildir.synchronize_flags"), ["false"]
            )


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.mailbox = Mailbox(tmp.name, tmp.name)
        for folder in ("new", "cur"):
            (self.mailbox.inbox / folder).mkdir(parents=True)
        self.request = {
            "sender": "alex@example.test",
            "recipient": "Lisa+test@example.test",
            "source": self.add("New request"),
            "incoming": [],
            "sent": [],
        }

    def add(self, text, *, author=CONTACT, to=ACCOUNT, subject="Re: Plan", cc=None):
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = author, to, subject
        if cc:
            msg["Cc"] = cc
        msg.set_content(text)
        key = str(len(self.mailbox.paths))
        (self.mailbox.inbox / "cur" / key).write_bytes(msg.as_bytes())
        return [key, self.mailbox.read(key)[1]]

    def evidence(self, *sources, **options):
        request = dict(self.request, incoming=list(sources), **options)
        return correspondence(self.mailbox, request)

    def test_scoped_adapter_projection_and_quoted_style(self):
        self.request["incoming"].append(self.add(HISTORY))
        stream = io.BytesIO(json.dumps({"correspondence": self.request}).encode())
        handler = object.__new__(Handler)
        handler.connection = Mock()
        handler.server = Mock(mailbox=self.mailbox)
        handler.rfile, handler.wfile = stream, io.BytesIO()
        handler.handle()
        data = json.loads(handler.wfile.getvalue())["result"]
        self.assertEqual(
            data["suggestion"],
            {
                "salutation": "Liebe Lisa,",
                "formality": "du",
                "closing": "Viele Grüße",
                "signature": "Alex",
            },
        )
        self.assertEqual(
            [x["source"] for x in data["examples"]], ["quoted", "received"]
        )
        self.assertEqual(data["examples"][1]["salutation"], "Lieber Alex,")
        self.assertNotIn("privaten", str(data))
        self.assertNotIn("@", str(data))

    def test_received_greeting_is_never_an_outbound_template(self):
        data = self.evidence(self.add("Lieber Alex,\nDanke dir!\nViele Grüße\nLisa"))
        self.assertEqual(data["suggestion"]["formality"], "du")
        for field in ("salutation", "signature", "closing"):
            self.assertEqual(data["suggestion"][field], "")

    def test_alias_needs_full_name_and_quoted_signature(self):
        data = self.evidence(
            self.add(HISTORY, to="Alex Meyer <alias@example.test>"),
            self.add(HISTORY, to="Alex Meyers <alias@example.test>"),
            self.add(
                HISTORY.replace("> Alex", "> Erik"),
                to="Alex Meyer <alias@example.test>",
            ),
        )
        self.assertEqual(
            [(x["source"], x["index"]) for x in data["examples"]], [("quoted", 0)]
        )

    def test_unnamed_alias_and_directory_name(self):
        body = HISTORY.replace("> Viele Grüße\n", "")
        data = self.evidence(
            self.add(body, to="alias@example.test"),
            self.add(body.replace("Alex Meyer", "Alex"), to="alias@example.test"),
            source=self.add("New", to='"Meyer, Dr. Alex" <alex@example.test>'),
        )
        self.assertEqual([x["index"] for x in data["examples"]], [0])
        self.assertEqual(data["suggestion"]["salutation"], "Liebe Lisa,")
        self.assertEqual(data["suggestion"]["signature"], "Alex")
        self.assertEqual(data["suggestion"]["formality"], "")

    def test_english_address_and_title(self):
        mail = """Hello Alex,
Thanks for your message.
On Wed, Mar 11, 2026 at 9:40 AM Alex Meyer <alex@Example.test> wrote:
> Dear Ms. Müller,
>
> Best regards,
> Alex Meyer
"""
        data = self.evidence(self.add(mail))
        self.assertEqual(data["suggestion"]["salutation"], "Dear Ms. Müller,")
        self.assertEqual(data["suggestion"]["signature"], "Alex Meyer")
        self.assertEqual(data["suggestion"]["formality"], "")

    def test_forwarded_or_misattributed_quotes_are_not_user_evidence(self):
        quote = HISTORY.split("Am ", 1)[1]
        cases = [
            "Von: Dritte\nAm " + quote,
            "---- Originalnachricht ----\nAm " + quote,
            "Am " + quote.replace("Alex Meyer", "Alex M."),
            "Am " + quote.replace("Alex Meyer", "Alex Meyer <wrong@example.test>"),
            "Am " + quote.replace("Lisa,", "Karla,"),
            "Am " + quote.replace(">", ">>"),
            "Am " + quote.replace("> ", ""),
            "Am 1.1. schrieb Dr. Andere:\n> Am " + quote,
        ]
        for body in cases:
            with self.subTest(body=body):
                self.assertEqual(self.evidence(self.add(body))["examples"], [])

    def test_exact_address_and_no_group_or_changed_sources(self):
        bad = self.add(HISTORY)
        bad[1] = "0" * 64
        data = self.evidence(
            bad,
            self.add(HISTORY, author="Lisa Müller <lisa+test@example.test>"),
            self.add(HISTORY, author="Lisa Müller <Lisa@example.test>"),
            self.add(HISTORY, author="Anders Keller <Lisa+test@example.test>"),
            self.add(HISTORY, to=f"{ACCOUNT}, other@example.test"),
            self.add(HISTORY, cc="other@example.test"),
            self.add(HISTORY, subject="Fwd: Anhang"),
        )
        self.assertEqual(data["examples"], [])
        self.assertFalse(any(data["suggestion"].values()))
        with self.assertRaises(ValueError):
            self.evidence(source=bad)
        with self.assertRaises(ValueError):
            self.evidence(recipient="wrong@example.test")

    def test_no_draft_or_sender_can_seed_evidence(self):
        draft = "Liebe Lisa,\nkannst du ...\nBeste Grüße\nAlex"
        data = self.evidence(
            self.add(HISTORY), source=None, sender=None, draft=draft, sent=[draft]
        )
        self.assertEqual(data["examples"], [])
        self.assertEqual(data["suggestion"]["signature"], "Alex")
        self.assertEqual(data["suggestion"]["salutation"], "Liebe Lisa,")
        self.assertFalse(any(self.evidence()["suggestion"].values()))

    def test_conflicts_not_silently_overridden_by_draft(self):
        old = "Sehr geehrte Frau Müller,\nKönnten Sie ...\nMit freundlichen Grüßen\nAlex Meyer"
        data = self.evidence(self.add(HISTORY), sent=[old], draft=old)
        self.assertEqual(len(data["conflicts"]), 4)
        self.assertFalse(any(data["suggestion"].values()))
        self.assertEqual(data["examples"][0]["source"], "sent")

    def test_maximum_examples_and_no_neighbouring_text(self):
        refs = [self.add(HISTORY)] * 16
        data = self.evidence(*refs)
        self.assertEqual(len(data["examples"]), 5)
        with self.assertRaises(ValueError):
            self.evidence(*refs, refs[0])
        with self.assertRaises(ValueError):
            self.evidence(sent=["hello"] * 4)
        hostile = "Hallo Lisa, please call back\nprivate issue\nViele Grüße\nhttps://unsafe.example"
        data = self.evidence(sent=[hostile])
        self.assertNotIn("private", str(data))
        self.assertNotIn("unsafe", str(data))
        self.assertEqual(data["suggestion"]["salutation"], "")
        self.assertEqual(data["suggestion"]["signature"], "")


if __name__ == "__main__":
    unittest.main()
