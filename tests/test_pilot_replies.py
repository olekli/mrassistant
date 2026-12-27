"""Synthetic, offline checks for the live reply generator."""

import sys
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "examples/pilot"), str(ROOT / "src")]

from analysis import Analysis
from draft_rules import DRAFTING
from replies import prepare, reply_envelope

JOB = {
    "gdpr-strict": False,
    "context": "private",
    "id": "6d209cb2-2c2d-4c8c-bb64-3c330345f4dc",
    "revision": 3,
    "key": "local-1",
    "fingerprint": "1" * 64,
    "note": "Bitte für Freitag bestätigen",
}


def message():
    msg = EmailMessage()
    msg["From"] = "Lisa Müller <Lisa+test@Example.TEST>"
    msg["To"] = "Alex <alex@example.test>"
    msg["Cc"] = "private@example.test"
    msg["Subject"] = "Nächste Woche"
    msg["Message-ID"] = "<request.2@Example.test>"
    msg.set_content("Eine Anzeige dieser E-Mail ist nur als HTML möglich.")
    msg.add_alternative(
        '<p>Ginge Freitag?</p><p><a href="https://test.example/?token=secret">Plan</a>'
        "</p><p>&gt; Quoted text</p>",
        subtype="html",
    )
    return msg


class DraftTests(unittest.TestCase):
    def setUp(self):
        self.mailbox = Mock()
        self.mailbox.read.return_value = (message().as_bytes(), "1" * 64, 0)
        self.adapter = Mock(side_effect=[JOB, True, None])
        self.model = Mock(return_value=[{"index": 0, "body": "Ja!\r\n\r\nViele Grüße"}])
        self.analysis = Analysis(
            self.mailbox, self.adapter, {"private": "other context"}, self.model
        )

    def result(self):
        self.assertTrue(self.analysis.draft())
        self.mailbox.read.assert_called_once_with(JOB["key"], JOB["fingerprint"])
        result = self.adapter.call_args.kwargs["result"]
        self.assertEqual(
            self.adapter.call_args_list,
            [
                call("next_draft", strict_allowed=[]),
                call("draft_result", id=JOB["id"], revision=3, result=result),
            ],
        )
        return result

    def test_isolated_model_and_fixed_envelope(self):
        msg = message()
        msg["Reply-To"] = "Büro <Office+schedule@EXAMPLE.TEST>"
        msg["References"] = "<root@example.test> <one@example.test>"
        self.mailbox.read.return_value = (msg.as_bytes(), "1" * 64, 0)
        self.assertEqual(
            self.result(),
            {
                "to": "Office+schedule@example.test",
                "identities": ["alex@example.test", "private@example.test"],
                "subject": "Re: Nächste Woche",
                "parent": "request.2@Example.test",
                "references": [
                    "root@example.test",
                    "one@example.test",
                    "request.2@Example.test",
                ],
                "body": "Ja!\n\nViele Grüße",
            },
        )
        prompt, inputs, schema = self.model.call_args.args
        self.assertIn("unsent", prompt)
        self.assertEqual(set(schema["properties"]), {"index", "body"})
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(
            inputs,
            {
                "records": [
                    {
                        "index": 0,
                        "note": JOB["note"],
                        "mail": {
                            "from": str(msg["From"]),
                            "to": str(msg["To"]),
                            "date": "",
                            "subject": "Nächste Woche",
                            "body": "Ginge Freitag?\nPlan <[link]>",
                        },
                    }
                ]
            },
        )
        self.assertFalse(self.analysis.draft())
        self.model.assert_called_once()

    def test_session_envelope_does_not_read_body_or_call_model(self):
        msg = message()
        msg["Reply-To"] = "Büro <Office+schedule@EXAMPLE.TEST>"
        msg["References"] = "<root@example.test> <one@example.test>"
        raw = msg.as_bytes()
        expected, _ = prepare(raw, JOB["note"])
        with patch("replies.reading", side_effect=AssertionError("unexpected body")):
            self.assertEqual(reply_envelope(raw), dict(expected, recipient_name="Büro"))
            msg.replace_header("Reply-To", "a@demo.test, b@demo.test")
            with self.assertRaises(ValueError):
                reply_envelope(msg.as_bytes())

    def test_worker_uses_style_for_actual_reply_recipient(self):
        msg = message()
        msg["Reply-To"] = "Sam <sam@example.test>"
        self.mailbox.read.return_value = (msg.as_bytes(), "1" * 64, 0)
        style = {
            "salutation": "Hallo Sam,",
            "formality": "du",
            "closing": "LG",
            "signature": "Alex",
        }
        context = {
            "recipient": "sam@example.test",
            "sender": "alex@example.test",
            "subject": "Re: Nächste Woche",
            "confirmed_style": dict(style, id="private"),
            "recipient_notes": "## Relationship\nLongtime colleague. Warm but brief.",
            "suggestion": dict(style, source="private"),
            "conflicts": ["closing", "private"],
            "examples": [dict(style, index=0, source="sent", body="private")],
            "metadata": "private",
        }
        self.adapter.side_effect = [dict(JOB, reply_context=context), True]
        result = self.result()
        self.assertEqual(result["to"], "sam@example.test")
        self.assertNotIn("recipient_name", result)
        prompt, inputs, _ = self.model.call_args.args
        self.assertIn(DRAFTING, prompt)
        (record,) = inputs["records"]
        self.assertEqual(record["note"], JOB["note"])
        self.assertEqual(
            record["reply_context"],
            {
                "recipient_name": "Sam",
                "recipient_notes": context["recipient_notes"],
                "confirmed_style": style,
                "suggestion": style,
                "conflicts": ["closing"],
                "examples": [dict(style, index=0, source="sent")],
            },
        )

    def test_invalid_reply_context_fails_before_model(self):
        for context in (
            None,
            {},
            {"recipient": "other@example.test", "subject": "Re: Nächste Woche"},
            {"recipient": "Lisa+test@example.test", "subject": "Re: Wrong subject"},
        ):
            with self.subTest(context=context):
                self.setUp()
                self.adapter.side_effect = [dict(JOB, reply_context=context), True]
                self.assertIsNone(self.result())
                self.model.assert_not_called()

    def test_forwarded_question_separate_from_user_note_and_direct_exchange(self):
        msg = EmailMessage()
        msg["From"] = "Sam <sam@example.test>"
        msg["Subject"] = "WG: Anfrage"
        msg.set_content(
            "Hallo Alex, kannst du helfen?\n\n-----Ursprüngliche Nachricht-----\n"
            "Von: Service <service@example.test>\n\nSehr geehrte Frau Meyer,\n"
            "Stimmt der Termin? https://example.test/?token=hidden\n" + "x" * 10000
        )
        _, record = prepare(msg.as_bytes(), "Termin bestätigt")
        self.assertEqual(record["note"], "Termin bestätigt")
        self.assertEqual(record["mail"]["body"], "Hallo Alex, kannst du helfen?")
        forwarded = record["mail"]["forwarded"]
        self.assertIn("Stimmt der Termin?", forwarded)
        self.assertNotIn("@", forwarded)
        self.assertNotIn("hidden", forwarded)
        self.assertLessEqual(len(forwarded), 4000)

        msg.replace_header("Subject", "Re: WG: Anfrage")
        msg.set_content("Danke!\n> ----- Forwarded message -----\n> Unrelated history")
        _, record = prepare(msg.as_bytes(), "Gern")
        self.assertEqual(record["mail"]["body"], "Danke!")
        self.assertNotIn("forwarded", record["mail"])

    def test_from_and_single_ancestor_fallback(self):
        msg = message()
        msg["In-Reply-To"] = "<previous@demo.test>"
        msg.replace_header("Subject", "RE: Nächste Woche")
        envelope, _ = prepare(msg.as_bytes(), JOB["note"])
        self.assertEqual(envelope["to"], "Lisa+test@example.test")
        self.assertEqual(envelope["subject"], "RE: Nächste Woche")
        self.assertEqual(
            envelope["references"], ["previous@demo.test", "request.2@Example.test"]
        )

    def test_utf8_display_names_and_bounded_text(self):
        raw = (
            "From: Dr. Müller <test@example.test>\r\n"
            "Subject: Nächste Woche um 11\u202fUhr\r\n\r\n" + "A" * 10000
        ).encode()
        envelope, record = prepare(raw, JOB["note"])
        self.assertEqual(envelope["to"], "test@example.test")
        self.assertEqual(envelope["subject"], "Re: Nächste Woche um 11 Uhr")
        self.assertIn("Müller", record["mail"]["from"])
        self.assertEqual(record["mail"]["body"], "A" * 9000)

    def test_invalid_thread_headers_never_pass_through(self):
        raw = (
            b"From: lisa@example.test\nMessage-ID: <a@example.test>\n"
            b"Message-ID: <b@example.test>\nReferences: <fake\n header@demo.test>\n"
            b"In-Reply-To: <x@test> <y@test>\n\nMessage"
        )
        envelope, _ = prepare(raw, JOB["note"])
        self.assertIsNone(envelope["parent"])
        self.assertEqual(envelope["references"], [])
        msg = message()
        msg["References"] = " ".join(f"<{i}@example.test>" for i in range(50))
        envelope, _ = prepare(msg.as_bytes(), JOB["note"])
        self.assertEqual(len(envelope["references"]), 20)
        self.assertEqual(envelope["references"][-1], envelope["parent"])

    def test_identity_hints_are_optional(self):
        for field in [
            b"",
            b"To: bad\nCc: user@test.example\n",
            b"Cc: me@demo.test\nCc: me@demo.test\n",
        ]:
            raw = b"From: Dr. Lisa <lisa@test.example>\n" + field + b"\nMail"
            envelope, _ = prepare(raw, JOB["note"])
            self.assertEqual(envelope["identities"], [])

    def test_identity_hints_require_complete_to_and_cc(self):
        def raw(to, cc):
            to, cc = ",\n ".join(to), ",\n ".join(cc)
            return f"From: lisa@test.example\nTo: {to}\nCc: {cc}\n\nMail".encode()

        addresses = ["Me@demo.test"] + [f"user{i}@demo.test" for i in range(99)]
        at_limit = raw(["Me@DEMO.TEST"], addresses)
        self.assertEqual(reply_envelope(at_limit)["identities"], addresses)

        other = ["team@demo.test"]
        for to, cc in [
            (addresses, other),
            (addresses + other, addresses[:1]),
            (addresses[:1], addresses + other),
        ]:
            with self.subTest(to=len(to), cc=len(cc)):
                source = raw(to, cc)
                generated, _ = prepare(source, JOB["note"])
                for envelope in (generated, reply_envelope(source)):
                    self.assertEqual(envelope["to"], "lisa@test.example")
                    self.assertEqual(envelope["identities"], [])

    def test_reject_ambiguous_destinations_before_model(self):
        for field in [
            b"From: duplicate@test.example",
            b"Reply-To: ",
            b"Reply-To: not-an-address",
            b"Reply-To: -flag@example.test",
            b"Reply-To: me@-invalid.example",
            b"Reply-To: Group: me@demo.test;",
            b"Reply-To: me@demo.test, other@demo.test",
            b"Reply-To: me@demo.test,",
            b"Reply-To: me@demo.test\nReply-To: other@demo.test",
            b"Reply-To: me@demo.test\n Bcc: other@demo.test",
            b"Reply-To: =?utf-8?Q?bad=0D=0A?= <me@demo.test>",
            b"Reply-To: =?utf-8?Q?bad=E2=80=AE?= <me@demo.test>",
            b"Subject: =?utf-8?Q?bad=0D=0AX-Bcc=3A?=",
        ]:
            with self.subTest(field=field):
                raw = b"From: lisa@example.test\n" + field + b"\n\nMail"
                with self.assertRaises(ValueError):
                    prepare(raw, JOB["note"])

    def test_source_error_and_model_errors_close_job(self):
        self.mailbox.read.side_effect = ValueError("Fingerprint mismatch")
        self.assertIsNone(self.result())
        self.model.assert_not_called()
        for answer in [
            RuntimeError("model failure"),
            [],
            [{"index": 1, "body": "wrong record"}],
            [{"index": 0, "body": "yes", "to": "impostor@example.test"}],
            [{"index": 0, "body": text} for text in ["ok", "duplicate"]],
            *(
                [{"index": 0, "body": text}]
                for text in [" ", None, "\x1b[2J", "abc\u202e", "é" * 16385]
            ),
        ]:
            with self.subTest(answer_type=type(answer).__name__):
                self.setUp()
                self.model.side_effect = [answer]
                self.assertIsNone(self.result())
                self.assertFalse(self.analysis.draft())
                self.model.assert_called_once()


if __name__ == "__main__":
    unittest.main()
