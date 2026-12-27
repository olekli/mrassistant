"""MIME projection through the read-only mailbox adapter on synthetic mail."""

import base64
import hashlib
import io
import json
import sys
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "examples/pilot"), str(ROOT / "src")]

import mail_attachments
from mailbox_source import Handler, Mailbox


class AttachmentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.mailbox = Mailbox(root, root)
        for folder in ("cur", "new"):
            (self.mailbox.inbox / folder).mkdir(parents=True)
        self.path = self.mailbox.inbox / "cur" / "example:2,"
        self.message = EmailMessage()
        self.message.set_content("Ordinary text")
        self.message.add_alternative("<b>Ordinary HTML</b>", subtype="html")

    def store(self, raw=None):
        raw = self.message.as_bytes() if raw is None else raw
        self.path.write_bytes(raw)
        self.source = ["example", hashlib.sha256(raw).hexdigest()]

    def request(self, **args):
        handler = Mock()
        handler.server.mailbox = self.mailbox
        query = {"attachments": {"source": self.source, **args}}
        handler.rfile = io.BytesIO(json.dumps(query).encode() + b"\n")
        handler.wfile = io.BytesIO()
        Handler.handle(handler)
        return json.loads(handler.wfile.getvalue())

    def test_only_attachments_and_stable_duplicate_names(self):
        self.store()
        self.assertEqual(self.request(), {"result": {"items": []}})
        data = b"\xff\x00\x80\n"
        self.message.get_payload(1).add_related(
            data, maintype="image", subtype="png", filename="../Büro.png", disposition="inline"
        )
        self.message.add_attachment(
            data, maintype="image", subtype="png", filename="Büro.png"
        )
        self.message.add_attachment(data, maintype="application", subtype="pdf")
        self.store()
        listed = self.request()["result"]["items"]
        first, second, third = listed
        self.assertEqual(listed, self.request()["result"]["items"])
        self.assertEqual(first["filename"], "Büro.png")
        self.assertEqual(first["content_type"], "image/png")
        self.assertEqual(second["filename"], first["filename"])
        self.assertTrue(third["filename"].endswith(".pdf"))
        self.assertEqual(len({item["attachment_id"] for item in listed}), 3)
        for item in listed:
            self.assertNotIn("data", item)
            self.assertNotIn(self.source[1], str(item))
            self.assertEqual(item["sha256"], hashlib.sha256(data).hexdigest())
            self.assertEqual(item["size"], len(data))
            self.assertTrue(item["downloadable"])
            reply = self.request(attachment_id=item["attachment_id"])["result"]
            self.assertEqual(base64.b64decode(reply.pop("data"), validate=True), data)
            self.assertEqual(reply, item)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertEqual(self.path.read_bytes(), self.message.as_bytes())

    def test_mime_name_without_disposition_and_unsafe_filename(self):
        self.store(
            b"Content-Type: application/octet-stream; name*=utf-8''C%3A%5Cdir%5C-a%00b.txt\r\n"
            b"Content-Transfer-Encoding: quoted-printable\r\n\r\n=FF=00"
        )
        (item,) = self.request()["result"]["items"]
        self.assertEqual(item["filename"], "a_b.txt")
        reply = self.request(attachment_id=item["attachment_id"])["result"]
        self.assertEqual(base64.b64decode(reply["data"]), b"\xff\x00")

    def test_changed_source_and_unbound_requests(self):
        self.message.add_attachment("Private data", filename="example.txt")
        self.store()
        (item,) = self.request()["result"]["items"]
        token = item["attachment_id"]
        self.path.write_bytes(b"Changed")
        self.assertIn("problem", self.request(attachment_id=token)["result"])
        self.message["Subject"] = "Another message with the same attachment"
        self.store()
        for invalid in (token, "../file", 1, None):
            self.assertIn("problem", self.request(attachment_id=invalid)["result"])
        self.assertIn("error", self.request(source=["example", ""]))
        self.assertIn("error", self.request(path="../unexpected"))

    def test_boundaries_and_bad_encoding(self):
        self.message.add_attachment(b"123", maintype="application", subtype="pdf")
        self.store()
        with patch.object(mail_attachments, "MAX_ATTACHMENT", 2):
            (item,) = self.request()["result"]["items"]
            self.assertFalse(item["downloadable"])
            denied = self.request(attachment_id=item["attachment_id"])["result"]
            self.assertIn("problem", denied)
            self.assertNotIn("data", denied)
        for limit in ("MAX_ITEMS", "MAX_PARTS", "MAX_MESSAGE"):
            with self.subTest(limit=limit), patch.object(mail_attachments, limit, 0):
                self.assertIn("problem", self.request()["result"])
        self.store(
            b"Content-Disposition: attachment\r\n"
            b"Content-Transfer-Encoding: base64\r\n\r\nbG9zdA==!!!"
        )
        self.assertIn("problem", self.request()["result"])


if __name__ == "__main__":
    unittest.main()
