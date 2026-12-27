#!/usr/bin/env python3
"""Rehearse the starter catalog and both ledgers using synthetic mail only."""

import argparse
import datetime as dt
import tempfile
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from prototype_live import (
    NOW,
    ROOT,
    Adapter,
    Analysis,
    Mailbox,
    Server,
    database,
    deploy,
    ensure_source,
    read,
    run,
    serve,
    sql,
)


INVOICE = {
    "kind": "invoice",
    "issuer": "Desk Shop",
    "number": "INV-77",
    "date": "2026-03-08",
    "total": "25 EUR",
    "payment": "due",
    "pay_by": "2026-03-19",
    "references": ["DE-451"],
}
RECEIPT = {
    "kind": "receipt",
    "issuer": "Cloud Desk",
    "number": "RC-20",
    "date": "2026-03-07",
    "total": "25 EUR",
    "payment": "paid",
    "pay_by": None,
    "references": [],
}
PAIR = [
    dict(RECEIPT, number="INV-88", kind="invoice"),
    dict(RECEIPT, number="RC-88"),
]


def model(prompt, batch, schema):
    props = schema["properties"]
    assert "documents" in props
    if "contexts" in props:
        assert set(batch["contexts"]) == {"orders", "invoices"}
        assert "misc" not in props["contexts"]["items"]["enum"]
    else:
        assert "contexts" not in batch
    results = []
    for row in batch["records"]:
        subject = row["subject"]
        if subject.startswith("Invoice #INV-77"):
            contexts, docs = ["orders"], [INVOICE]
        elif subject == "Receipt #RC-20":
            contexts, docs = [], [RECEIPT]
        elif subject == "Here is your proof":
            contexts, docs = [], [dict(RECEIPT, number="RC-93")]
        elif subject == "Subscription documents":
            contexts, docs = ["invoices"], PAIR
        elif subject == "Invoice settings changed":
            # A context suggestion alone is not document evidence.
            contexts, docs = ["invoices"], []
        else:
            assert subject == "Review your purchase"
            contexts, docs = [], []
        result = dict(index=row["index"], summary=subject, documents=docs)
        if "contexts" in props:
            result["contexts"] = contexts
        if "facts" in props:
            assert "orders" in contexts
            # The later order pass can be less specific than classification.
            result["documents"] = []
            result["facts"] = dict(
                merchant="Desk Shop",
                items=[dict(name="Lamp", amount="25 EUR")],
                delivery="ordered",
                payment="due",
                total="25 EUR",
                invoice=True,
                references=["DE-451"],
                instructions="",
                attention="",
            )
        results.append(result)
    return results[::-1]


model.gdpr_strict = True


def rehearse(root, binary, base):
    home, adapter, mailroot = root / "home", root / "adapter", root / "source"
    adapter.mkdir(mode=0o700)
    cli = [binary, "prototype", "--dir", home]
    run(cli, "init-config")
    policy = home / "context-policy.toml"
    assert (
        policy.read_bytes()
        == (ROOT / "examples/pilot/default-contexts.toml").read_bytes()
    )
    run(cli, "init-config", ok=False)
    options = ["--live-policy", policy, "--adapter-dir", adapter]
    call = Adapter(adapter)
    for subdir in ("cur", "new", "tmp"):
        (mailroot / "maildir/INBOX" / subdir).mkdir(parents=True)
    (mailroot / "maildir/INBOX/.uidvalidity").write_text("91\n1000\n")
    (mailroot / "mail-sync.lock").touch()
    cutoff = NOW.date() - dt.timedelta(days=30)
    (mailroot / "classify-from").write_text(cutoff.isoformat())
    mailbox = Mailbox(mailroot, adapter)

    def message(mid):
        return next(m for m in read(cli, "list")["messages"] if m["id"] == mid)

    def documents():
        return read(cli, "list")["ledger"].get("documents", [])

    def document(number):
        (entry,) = [d for d in documents() if d["number"] == number]
        return entry

    with (
        database(root, disposable=True) as (db, container),
        Server(adapter, mailbox) as source,
    ):
        db = deploy(cli, db, container, base)
        source.start()
        with serve(cli, db, *options):
            catalog = call("config")
            assert [p["name"] for p in catalog] == ["misc", "invoices", "orders"]
            assert all("Session" not in p["views"] for p in catalog)
            assert [p["default_view"] for p in catalog] == [
                "Triage",
                "Ledger",
                "Ledger",
            ]
            settings = call("source_settings")
            descriptions = {
                name: data["description"] for name, data in settings["contexts"].items()
            }
            assert set(descriptions) == {"misc", "invoices", "orders"}
            assert all(descriptions.values())
            (fallback,) = [p["name"] for p in catalog if p["fallback"]]
            assert fallback == "misc"
            analysis = Analysis(
                mailbox,
                call,
                descriptions,
                model,
                fallback=fallback,
                ledgers={p["ledger"]: p["name"] for p in catalog if p.get("ledger")},
            )

            # Backfill read mail locally and skip requests for documents.
            ensure_source(
                mailroot,
                1,
                "archive@demo.test",
                "Invoice #HIST-71",
                "Old bill",
                old=True,
                seen=True,
            )
            ensure_source(
                mailroot,
                2,
                "query@demo.test",
                "Invoice request?",
                "Please send it.",
                old=True,
                seen=True,
            )
            with patch.object(mailbox, "matches", return_value=[]):
                assert mailbox.scan(call, catalog) == 2
            assert analysis.step() is None
            assert message("archive@demo.test")["contexts"] == ["invoices"]
            assert document("HIST-71")["messages"] == ["archive@demo.test"]
            assert message("query@demo.test")["contexts"] == ["misc"]

            ensure_source(
                mailroot,
                3,
                "other@demo.test",
                "Review your purchase",
                "Please rate us.",
            )
            ensure_source(
                mailroot,
                4,
                "receipt@demo.test",
                "Receipt #RC-20",
                "Cloud Desk subscription paid 25 EUR on 2026-03-07.",
            )
            for uid in (5, 6):
                ensure_source(
                    mailroot,
                    uid,
                    f"invoice-{uid}@demo.test",
                    "Invoice #INV-77 for order DE-451",
                    "Desk Shop lamp. Issued 2026-03-08, due 2026-03-19. Total 25 EUR.",
                )
            ensure_source(
                mailroot,
                7,
                "negative@demo.test",
                "Invoice settings changed",
                "We updated the billing contact on your account.",
            )
            ensure_source(
                mailroot,
                8,
                "pair@demo.test",
                "Subscription documents",
                "Cloud Desk invoice INV-88. Receipt RC-88. Paid 25 EUR on 2026-03-07.",
            )
            assert mailbox.scan(call, catalog) == 6
            pending = call("next_mail", strict_allowed=["mail_classify"])
            assert len(pending) == 6 and all(r["gdpr-strict"] for r in pending)
            # A malformed proposal cannot partially commit a new assignment.
            (receipt,) = [r for r in pending if r["id"] == "receipt@demo.test"]
            invalid = dict(
                id=receipt["id"],
                revision=receipt["revision"],
                summary="Invalid",
                contexts=["invoices"],
                documents=[dict(RECEIPT, payment="nonsense")],
            )
            try:
                call("analysis", rows=[invalid])
            except ValueError:
                pass
            else:
                raise AssertionError("Invalid payment accepted")
            assert call("next_mail", strict_allowed=["mail_classify"]) == pending
            assert analysis.step() == "mail"  # classify
            assert analysis.step() == "mail"  # extract order facts
            assert analysis.step() is None

            misc = message("other@demo.test")
            assert misc["contexts"] == misc["triage_contexts"] == ["misc"]
            assert message("negative@demo.test")["contexts"] == ["misc"]
            assert message("pair@demo.test")["contexts"] == ["invoices"]
            for expected in PAIR:
                item = document(expected["number"])
                assert item["kind"] == expected["kind"]
                assert item["messages"] == ["pair@demo.test"] and not item["orders"]
            row = message("receipt@demo.test")
            assert row["contexts"] == ["invoices"] and not row["triage_contexts"]
            standalone = document("RC-20")
            assert standalone["kind"] == "receipt" and standalone["payment"] == "paid"
            assert standalone["messages"] == [row["id"]] and not standalone["orders"]
            invoice = document("INV-77")
            assert invoice["issuer"] == "Desk Shop" and invoice["total"] == "25 EUR"
            assert invoice["date"] == "2026-03-08" and invoice["pay_by"] == "2026-03-19"
            assert invoice["orders"] == ["DE-451"]
            originals = {"invoice-5@demo.test", "invoice-6@demo.test"}
            assert set(invoice["messages"]) == originals
            for mid in originals:
                current = message(mid)
                assert current["contexts"] == ["orders"]
                assert not current["triage_contexts"]
                assert "Desk Shop lamp" in read(cli, "list", "--read", mid)["body"]
            state = read(cli, "list")
            (order,) = state["ledger"]["orders"]
            assert order["key"] == "DE-451" and set(order["messages"]) == originals
            assert not state["ledger"]["unresolved"]
            assert len(documents()) == 5, documents()
            assert not state["todos"] and not call("flags")
            # The parent is unassigned. A later receipt must replace the
            # inherited fallback on that message only.
            ensure_source(
                mailroot,
                9,
                "proof@demo.test",
                "Here is your proof",
                "Cloud Desk receipt RC-93 paid 25 EUR on 2026-03-07.",
                parent="other@demo.test",
            )
            assert mailbox.scan(call, catalog) == 1
            assert analysis.step() == "mail"
            assert message("proof@demo.test")["contexts"] == ["invoices"]
            assert message("other@demo.test")["contexts"] == ["misc"]
            assert document("RC-93")["messages"] == ["proof@demo.test"]
            print(
                "Passed fallback, standalone receipt, order invoice, duplicate delivery and source reading"
            )

            args = [
                "review",
                row["id"],
                "--context",
                "invoices",
                "--request-id",
                str(uuid4()),
                "--revision",
                str(row["revision"]),
                "wrong-context misc",
            ]
            assert read(cli, *args) == read(cli, *args)
            assert message(row["id"])["contexts"] == ["misc"]
            assert all(d["number"] != "RC-20" for d in documents())

        # Simulate previously classified mail before the first ledger import.
        # Neither an old fallback nor multiple old memberships may be rewritten.
        sql(
            container,
            "UPDATE pilot.messages SET contexts=ARRAY['misc'],finance_documents=NULL "
            "WHERE id='archive@demo.test'; "
            "UPDATE pilot.messages SET contexts=ARRAY['orders','invoices'] "
            "WHERE id='invoice-5@demo.test'",
        )
        with serve(cli, db, *options):
            assert document("INV-77") == invoice
            assert message("invoice-5@demo.test")["contexts"] == ["orders", "invoices"]
            assert message("invoice-6@demo.test")["contexts"] == ["orders"]
            assert document("HIST-71")["messages"] == ["archive@demo.test"]
            assert message("archive@demo.test")["contexts"] == ["misc"]
            page = read(cli, "archive", "--context", "invoices")
            assert "archive@demo.test" not in page["page"]["ids"]
            assert "invoice-6@demo.test" not in page["page"]["ids"]
            assert page["ledger"]["documents"] == documents()
            assert message("negative@demo.test")["contexts"] == ["misc"]
            assert sorted(d["number"] for d in documents()) == [
                "HIST-71",
                "INV-77",
                "INV-88",
                "RC-88",
                "RC-93",
            ]
            assert message("receipt@demo.test")["contexts"] == ["misc"]
            assert (
                "Cloud Desk" in read(cli, "list", "--read", "receipt@demo.test")["body"]
            )
            assert analysis.step() is None
            print("Passed historical invoice recovery and persistent user correction")
        source.shutdown()


def upgrade(root, binary, base):
    """Load a persisted installation with bestellungen, then enable invoices."""
    from prototype_drafts import request
    from prototype_live import POLICIES
    from prototype_similarity import mid, source

    home, adapter = root / "home", root / "adapter"
    adapter.mkdir(mode=0o700)
    cli = [binary, "prototype", "--dir", home]
    call = Adapter(adapter)
    policy = root / "policy.toml"
    # Keep one strict context in both catalogs, outside the ordinary ledger.
    full = POLICIES.read_text().replace("[sports]", "[sports]\ngdpr-strict = true")
    legacy, section, _ = full.partition("\n[invoices]")
    assert section and "[bestellungen]" in legacy
    policy.write_text(legacy)
    options = ["--live-policy", policy, "--adapter-dir", adapter]

    def settings():
        return request(home, {"op": "get_settings"}, version=7)["result"]

    def save(text):
        response = request(
            home,
            {"op": "save_settings", "revision": settings()["revision"], "config": text},
            version=7,
        )
        assert "result" in response, response

    def archived(uid, context, subject):
        row = source(uid, context=context, seen=True, old=True)
        row["mail"]["subject"] = subject
        return row

    with database(root, disposable=True) as (db, container):
        db = deploy(cli, db, container, base)
        with serve(cli, db, *options):
            names = [p["name"] for p in call("config")]
            assert "invoices" not in names
            call("seed_settings", descriptions={n: "Imported " + n for n in names})
            save(
                settings()["config"].replace(
                    "Imported bestellungen", "My custom order rules"
                )
                + """
[contexts.workshop]
description = "Workshop bookings"
calendars = ["room"]

[calendar.room]
username = "reader"
collection_url = "https://calendar.example.test/room/"
credential_ref = "fixture"
"""
            )
            previous = call("source_settings")
            assert previous["order"] == [*names, "workshop"]
            revision = settings()["revision"]
            call("inventory", max_uid=4, validity=500, classify_from="2020-01-01")
            rows = [
                archived(1, "prints", "Receipt #RC-21"),
                archived(2, "bestellungen", "Invoice #INV-89 for order DE-451"),
                source(3, context="prints"),
                archived(4, "sports", "Receipt #STRICT-22"),
            ]
            assert call("capture", rows=rows)["captured"] == 4
            call("imported")
            call(
                "register",
                rows=[
                    dict(
                        kind="order",
                        key="store:DE-451:a",
                        number="DE-451",
                        data=dict(source=mid(2), item="Desk lamp", status="ordered"),
                    ),
                    dict(
                        kind="document",
                        key="store:DE-451/invoice",
                        number="DE-451",
                        data=dict(
                            source=mid(2),
                            document_type="invoice",
                            attachment="proof.pdf",
                        ),
                    ),
                ],
            )
            task_mail = next(
                m for m in read(cli, "list")["messages"] if m["id"] == mid(3)
            )
            read(
                cli,
                "review",
                mid(3),
                "--context",
                "prints",
                "--request-id",
                str(uuid4()),
                "--revision",
                str(task_mail["revision"]),
                "needs-action Inspect the lamp",
            )
            before = read(cli, "list")
            assert len(before["todos"]) == 1
            assert not before["ledger"].get("documents")
            assert [o["key"] for o in before["ledger"]["orders"]] == ["DE-451"]

        policy.write_text(full)
        with serve(cli, db, *options):
            current = call("source_settings")
            assert current["order"] == [*previous["order"], "invoices"]
            assert current["calendar"] == previous["calendar"]
            for name, old in previous["contexts"].items():
                assert current["contexts"][name] == old
            assert (
                current["contexts"]["bestellungen"]["description"]
                == "My custom order rules"
            )
            updated = settings()
            assert updated["revision"] == revision + 1
            assert updated["config"].count("[contexts.invoices]") == 1
            state = read(cli, "list")
            assert state["todos"] == before["todos"]
            assert state["ledger"]["orders"] == before["ledger"]["orders"]
            docs = state["ledger"]["documents"]
            assert sorted(d["number"] for d in docs) == ["INV-89", "RC-21"]
            (invoice,) = [d for d in docs if d["kind"] == "invoice"]
            (receipt,) = [d for d in docs if d["kind"] == "receipt"]
            assert invoice["messages"] == [mid(2)] and invoice["orders"] == ["DE-451"]
            assert receipt["messages"] == [mid(1)] and not receipt["orders"]
            messages = {m["id"]: m for m in state["messages"]}
            assert messages[mid(1)]["contexts"] == ["prints"]
            assert messages[mid(2)]["contexts"] == ["bestellungen"]
            assert messages[mid(4)]["contexts"] == ["sports"]
            assert (
                sql(
                    container,
                    "SELECT c.gdpr_strict AND m.finance_documents IS NULL "
                    "FROM pilot.messages m JOIN pilot.contexts c ON c.name=ANY(m.contexts) "
                    f"WHERE m.id='{mid(4)}'",
                )
                == "t"
            )
            description = current["contexts"]["invoices"]["description"]
            assert description
            save(updated["config"].replace(description, "Saved invoice preferences"))
            edited = settings()

        with serve(cli, db, *options):
            assert settings() == edited
            actual = call("source_settings")
            assert actual["order"] == current["order"]
            assert (
                actual["contexts"]["invoices"]["description"]
                == "Saved invoice preferences"
            )
            assert read(cli, "list")["ledger"]["documents"] == docs
            # Recheck the privacy boundary even for already-indexed documents.
            sql(
                container,
                "UPDATE pilot.contexts SET gdpr_strict=true WHERE name='prints'",
            )
            assert read(cli, "list")["ledger"]["documents"] == [invoice]
            sql(
                container,
                "UPDATE pilot.messages SET excluded_contexts=ARRAY['invoices'] "
                f"WHERE id='{mid(2)}'",
            )
            assert not read(cli, "list")["ledger"].get("documents")
            print(
                "Passed existing settings, tasks, order links, receipt backfill and strict isolation"
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("binary", type=Path)
    parser.add_argument("--deployment-base", type=Path)
    parser.add_argument("--upgrade-only", action="store_true")
    args = parser.parse_args()
    if not args.upgrade_only:
        with tempfile.TemporaryDirectory() as tmp:
            rehearse(Path(tmp), args.binary.resolve(), args.deployment_base)
    with tempfile.TemporaryDirectory() as tmp:
        upgrade(Path(tmp), args.binary.resolve(), args.deployment_base)
