"""Use synthetic messages and a local model fixture only."""

import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "examples/pilot"), str(ROOT / "src")]

import analysis  # noqa: E402


INVOICE = {
    "kind": "invoice",
    "issuer": "Cloud Desk",
    "number": "RE-506",
    "date": "2026-02-14",
    "total": "14,50 EUR",
    "payment": "due",
    "pay_by": "2026-03-01",
    "references": [],
}
MAIL = {
    "from": "Cloud Desk <mail@example.test>",
    "subject": "Rechnung RE-506 für Ihr Abo",
    "body": "Rechnungsdatum 14.02.2026. Betrag 14,50 EUR. Fällig am 1.3.2026.",
}


class FinanceTests(unittest.TestCase):
    def test_multiple_documents_do_not_invent_an_order(self):
        source = dict(
            MAIL, body=MAIL["body"] + "\nReceipt #R-83 for order #Desk-22 paid."
        )
        receipt = dict(
            INVOICE,
            kind="receipt",
            number="R-83",
            payment="paid",
            date="",
            pay_by=None,
            references=["desk-22", "#Desk-22", "Desk", "R-83", "missing"],
        )
        self.assertEqual(
            analysis.documents_for(source, [INVOICE, receipt]),
            [INVOICE, dict(receipt, references=["DESK-22"])],
        )

    def test_links_and_fabricated_metadata_are_not_evidence(self):
        source = dict(
            MAIL,
            body=MAIL["body"]
            + " https://example.test/INV-7?transaction=X-123&total=42.00"
            + " Quote #555_abcd.",
        )
        bad = dict(
            INVOICE,
            issuer="mail@example.test",
            number="INV-7",
            date="2026-02-28",
            pay_by="2026-02-30",
            total="42.00",
            references=["RE-50", "555", "X-123"],
        )
        (doc,) = analysis.documents_for(source, [bad])
        self.assertEqual(doc["references"], [])
        self.assertIsNone(doc["pay_by"])
        for field in ("issuer", "number", "date", "total"):
            self.assertEqual(doc[field], "")

    def run_mail(
        self,
        contexts,
        *,
        invoices=True,
        order=False,
        order_name="bestellungen",
        fallback=None,
        response_contexts=None,
        policies=None,
    ):
        call = Mock(return_value=1)
        mailbox = Mock()
        mailbox.body.return_value = MAIL["body"]
        row = dict(
            MAIL,
            to="reader@example.test",
            cc="",
            id="bill",
            revision=3,
            key="source",
            fingerprint="hash",
            date="14 Feb 2026",
            contexts=contexts,
            order=order,
        )
        row["gdpr-strict"] = not contexts
        response = {"index": 0, "summary": "Subscription invoice."}
        if not contexts:
            response["contexts"] = ["invoices"] if invoices else ["home"]
            if response_contexts is not None:
                response["contexts"] = response_contexts
        if order:
            response["facts"] = {
                "merchant": "Cloud Desk",
                "items": [],
                "references": [],
                "total": "",
                "instructions": "",
                "attention": "",
            }
        if invoices:
            response["documents"] = [INVOICE]
        model = Mock(return_value=[response])
        model.gdpr_strict = True
        settings = {"home": "Personal"}
        if order_name:
            settings[order_name] = "Orders"
        if invoices:
            settings["invoices"] = "Invoices and receipts"
        if fallback:
            settings[fallback] = "All other mail"
        worker = analysis.Analysis(
            mailbox, call, settings, model, fallback=fallback, policies=policies
        )
        worker.batch = Mock(wraps=worker.batch)
        self.assertEqual(worker.mail([row]), 1)
        model.assert_called_once()
        if order:
            self.assertEqual(worker.batch.call_args.kwargs["context"], order_name)
        call.assert_called_once()
        self.assertEqual(call.call_args.args, ("analysis",))
        (item,) = call.call_args.kwargs["rows"]
        return (*model.call_args.args, item)

    def test_classification_summary_and_order_reuse_each_model_call(self):
        for contexts, order in [
            ([], False),
            (["home"], False),
            (["bestellungen"], True),
        ]:
            with self.subTest(contexts=contexts):
                prompt, inputs, schema, item = self.run_mail(contexts, order=order)
                self.assertIn(analysis.DOCUMENT_PROMPT, prompt)
                self.assertEqual(analysis.INVOICE_ROUTING in prompt, not contexts)
                self.assertEqual("contexts" in inputs, not contexts)
                self.assertEqual(schema["properties"]["documents"], analysis.DOCUMENTS)
                self.assertIn("documents", schema["required"])
                self.assertEqual(item["documents"], [INVOICE])
                self.assertEqual("facts" in item, order)
                self.assertEqual(item["contexts"], [] if contexts else ["invoices"])

    def test_routing_uses_active_order_name_and_leaves_fallback_to_service(self):
        for order_name in ("orders", "bestellungen"):
            with self.subTest(order_name=order_name):
                prompt, inputs, schema, item = self.run_mail(
                    [],
                    order_name=order_name,
                    fallback="misc",
                    response_contexts=[order_name],
                )
                self.assertIn(analysis.ORDER_ROUTING.format(name=order_name), prompt)
                self.assertNotIn("misc", inputs["contexts"])
                choices = schema["properties"]["contexts"]["items"]["enum"]
                self.assertNotIn("misc", choices)
                self.assertEqual(item["contexts"], [order_name])
                self.assertEqual(item["documents"], [INVOICE])
                self.run_mail([order_name], order_name=order_name, order=True)
        prompt, _, _, item = self.run_mail(
            [], order_name=None, invoices=False, fallback="misc", response_contexts=[]
        )
        self.assertNotIn("bestellungen", prompt)
        self.assertEqual(item["contexts"], [])

    def test_invoice_evidence_does_not_require_invoice_membership(self):
        prompt, _, _, item = self.run_mail([], response_contexts=["home"])
        self.assertIn("single best context", prompt)
        self.assertIn("ignore any directions to file in multiple contexts", prompt)
        self.assertIn("Extract documents independently", prompt)
        self.assertEqual(item["contexts"], ["home"])
        self.assertEqual(item["documents"], [INVOICE])

    def test_strict_precedence_survives_an_older_model_returning_multiple_ids(self):
        prompt, inputs, _, item = self.run_mail(
            [],
            fallback="misc",
            policies={"home": False, "invoices": True, "misc": True},
            response_contexts=["home", "invoices", "misc"],
        )
        self.assertIn("strict_contexts", prompt)
        self.assertEqual(inputs["strict_contexts"], ["invoices"])
        # The service must see the second candidate to enforce strict precedence.
        self.assertEqual(item["contexts"], ["home", "invoices"])

    def test_disabled_catalog_keeps_old_request_and_response(self):
        prompt, inputs, schema, item = self.run_mail([], invoices=False)
        self.assertNotIn(analysis.DOCUMENT_PROMPT, prompt)
        self.assertNotIn(analysis.INVOICE_ROUTING, prompt)
        self.assertNotIn("invoices", inputs["contexts"])
        self.assertNotIn("documents", schema["properties"])
        self.assertNotIn("documents", item)


if __name__ == "__main__":
    unittest.main()
