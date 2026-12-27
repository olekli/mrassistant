"""Offline trial embedding checks with a temporary Maildir and a fake HTTP peer."""

import contextlib
import io
import json
import sys
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import Mock, call, patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "examples/pilot"), str(ROOT / "src")]

import similarity
from mailbox_source import Mailbox
from worker import arguments

ADDRESS = ("127.0.0.1", 8080)
VECTOR = [1.0] + [0.0] * 1023
VALID = {"model": "mistral-embed", "total_tokens": 12, "embeddings": [VECTOR]}


class PreparationTests(unittest.TestCase):
    def test_select_text_and_bound_bytes(self):
        message = EmailMessage()
        message["From"] = "Example <source@example.test>"
        message["To"] = "user@example.test"
        message["Subject"] = "Angebote für diese Woche"
        message.set_content(
            "Neuigkeiten:   Bücher https://example.test/secret?token=private\n"
            "> Alte Mail\nPreis 5 €\n-- \nSignature"
        )
        message.add_alternative("<p>Redundant</p>", subtype="html")
        message.add_attachment("Private file", filename="other.txt")
        self.assertEqual(
            similarity.prepare(message.as_bytes()),
            "Angebote für diese Woche\nNeuigkeiten: Bücher Preis 5 €",
        )
        body = EmailMessage()
        body.set_content("€" * 8000)
        text = similarity.prepare(body.as_bytes())
        self.assertEqual(text, "€" * (similarity.MAX_TEXT // 3))

    def test_html_placeholder_quotes_and_footer(self):
        message = EmailMessage()
        message.set_content("Eine Anzeige dieser E-Mail ist nur als HTML möglich.")
        message.add_alternative(
            "<head><title>Noise</title></head><body>"
            "<p>Ein <a href='https://example.test/private'>Buch</a></p>"
            "<script>tracking</script><blockquote>Another message</blockquote>"
            "<div class='gmail_quote'><div>quote</div>old text</div>"
            "<p>5&nbsp;€</p><footer>Company</footer></body>",
            subtype="html",
        )
        self.assertEqual(similarity.prepare(message.as_bytes()), "Ein Buch 5 €")
        for marker in (
            "Unsubscribe now",
            "On Monday, A wrote:",
            "Newsletter abbestellen",
        ):
            raw = f"Subject: Offer\n\nItem\n{marker}\nold".encode()
            self.assertEqual(similarity.prepare(raw), "Offer\nItem")

    def test_opt_in_and_fixed_destinations(self):
        args = ["--root", ".", "--adapter", "."]
        self.assertIsNone(arguments(args).embeddings_url)
        for url, expected in (
            ("http://127.0.0.1:8080", ADDRESS),
            (f"http://{similarity.SERVICE}:8080", (similarity.SERVICE, 8080)),
        ):
            parsed = arguments(args + ["--embeddings-url", url])
            self.assertEqual(parsed.embeddings_url, expected)
        for url in (
            "http://example.test",
            "http://127.0.0.1:0",
            "http://127.0.0.1:8080/embed",
            "http://127.0.0.1:8080@other.test",
        ):
            with (
                contextlib.redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                arguments(args + ["--embeddings-url", url])


class WorkerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.mailbox = Mailbox(tmp.name, tmp.name)
        for folder in ("new", "cur"):
            (self.mailbox.inbox / folder).mkdir(parents=True)
        self.path = self.mailbox.inbox / "new" / "message"
        self.path.write_bytes(
            b"From: person@example.test\nSubject: Deals\n\nLatest offer\n"
        )
        self.job = {
            "id": str(uuid4()),
            "key": self.path.name,
            "fingerprint": self.mailbox.read(self.path.name)[1],
        }
        self.call = Mock(
            side_effect=lambda op, **args: self.job if op == "similarity_next" else True
        )
        self.http = self.enter_patch("similarity.http.client.HTTPConnection")
        self.conn = self.http.return_value
        self.response = self.conn.getresponse.return_value
        self.response.status = 200
        self.response.length = 0
        self.response.read.return_value = json.dumps(VALID).encode()

    def enter_patch(self, name):
        p = patch(name)
        self.addCleanup(p.stop)
        return p.start()

    def result(self):
        similarity.step(self.call, self.mailbox, ADDRESS)
        reply = self.call.call_args
        self.assertEqual(reply.args, ("similarity_finish",))
        self.assertEqual(reply.kwargs["id"], self.job["id"])
        self.assertEqual(set(reply.kwargs), {"id", "problem", "vector", "total_tokens"})
        return reply.kwargs

    def test_pause_or_no_lease_never_opens_mail(self):
        mailbox = Mock()
        self.assertFalse(similarity.step(self.call, mailbox, ADDRESS, self.path))
        self.call.assert_not_called()
        self.job = None
        self.assertFalse(similarity.step(self.call, mailbox, ADDRESS))
        self.call.assert_called_once_with(
            "similarity_next", model="mistral-embed", preparation="mail-v1"
        )
        mailbox.read.assert_not_called()
        self.http.assert_not_called()

    def test_single_text_and_idempotent_receipt(self):
        self.call.side_effect = [self.job, OSError(), True]
        with patch("usage_meter.time.sleep"):
            reply = self.result()
        self.assertEqual(reply["vector"], VECTOR)
        self.assertEqual(reply["total_tokens"], 12)
        self.assertIsNone(reply["problem"])
        self.assertEqual(
            self.call.call_args_list[1:], [call("similarity_finish", **reply)] * 2
        )
        self.http.assert_called_once_with(*ADDRESS, timeout=5)
        self.conn.request.assert_called_once()
        method, path, body, headers = self.conn.request.call_args.args
        self.assertEqual((method, path), ("POST", "/embed"))
        self.assertEqual(headers, {"Content-Type": "application/json"})
        self.assertEqual(
            json.loads(body),
            {
                "model": "mistral-embed",
                "input_type": "document",
                "texts": ["Deals\nLatest offer"],
            },
        )
        self.conn.close.assert_called_once()

    def test_missing_changed_and_empty_mail(self):
        self.path.write_bytes(b"\n> Quoted only")
        self.assertEqual(self.result()["problem"], "source")
        self.job["fingerprint"] = self.mailbox.read(self.path.name)[1]
        self.assertEqual(self.result()["problem"], "empty")
        self.job["fingerprint"] = None
        self.assertEqual(self.result()["problem"], "source")
        self.http.assert_not_called()

    def test_invalid_malformed_or_oversized_vectors(self):
        for vectors in (
            [VECTOR, VECTOR],
            [VECTOR[:-1]],
            [[0] * 1024],
            [[True] + VECTOR[1:]],
            [[float("nan")] + VECTOR[1:]],
            [[float("inf")] + VECTOR[1:]],
        ):
            self.response.read.return_value = json.dumps(
                dict(VALID, embeddings=vectors)
            ).encode()
            reply = self.result()
            self.assertEqual(reply["problem"], "invalid")
            self.assertEqual(reply["total_tokens"], 12)
            self.assertIsNone(reply["vector"])
        for data in (
            dict(VALID, total_tokens=True),
            dict(VALID, model="other"),
            dict(VALID, total_tokens=-1),
            dict(VALID, unused="x" * similarity.MAX_REPLY),
        ):
            self.response.read.return_value = json.dumps(data).encode()
            reply = self.result()
            self.assertEqual(reply["problem"], "invalid")
            self.assertIsNone(reply["total_tokens"])
            self.assertIsNone(reply["vector"])

    def test_no_redirects_no_error_body_no_transport_retries(self):
        for status, problem in (
            (302, "provider"),
            (429, "throttled"),
            (503, "provider"),
        ):
            self.response.status = status
            self.assertEqual(self.result()["problem"], problem)
        self.conn.getresponse.side_effect = TimeoutError("private diagnostic")
        self.assertEqual(self.result()["problem"], "provider")
        self.assertEqual(self.conn.request.call_count, 4)
        self.response.read.assert_not_called()


if __name__ == "__main__":
    unittest.main()
