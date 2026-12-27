#!/usr/bin/env python3
"""Exercise the Orders pilot with disposable PostgreSQL, notmuch and terminals."""

import os
import sys
import tempfile
from email.message import EmailMessage
from pathlib import Path
from uuid import uuid4

from prototype import REPLY, ReaderPane, database, read, run, serve, stable, wait_for

ORDERS = "bestellungen"
BOOTS = "BS-2481"
UNMATCHED = "orders-unmatched@pilot.example"
SUPPORT = "orders-support@pilot.example"
PDF = "orders-receipt@pilot.example"


def message(state, mid):
    return next(m for m in state["messages"] if m["id"] == mid)


def order(state, key=BOOTS):
    return next(o for o in state["ledger"]["orders"] if o["key"] == key)


def terminal(root, cli):
    env = dict(os.environ, HOME=str(root), TERM="xterm-256color", LC_ALL="C.UTF-8")
    for key in ("TMUX", "TMUX_PANE", "XDG_CONFIG_HOME", "MRASSISTANT_PROTOTYPE_WORK_PANES"):
        env.pop(key, None)

    def tmux(*args):
        return run(["tmux", "-f", "/dev/null", "-S", root / "orders.sock"], *args, env=env)

    def screen():
        return tmux("capture-pane", "-p", "-t", "pilot")

    def keys(*args):
        tmux("send-keys", "-t", "pilot", *args)

    def expect(needle):
        return wait_for(screen, needle)

    reader = ReaderPane(root, tmux, cli)
    reader.start("--vim", width=145, height=40)
    try:
        expect("Triage  1/1")
        keys("Space", "c", "be", "Tab", "Enter")
        expect("[Task]")
        keys("Space", "m", "led", "Enter")
        view = expect("Orders  1/5")
        assert "Ledger 3" in view and "Triage" not in view, view
        assert "3 attention" in view and "1 unmatched" in view, view
        assert "Missing order reference" not in view and "Unmatched" not in view, view
        assert "Bergsport" in view and "Correspondence  5/5" in view, view
        keys("l", "gg")
        expect("We received your order for the hiking trip.")
        keys("l")
        assert "Correspondence" not in expect("j/k scroll")
        keys("h", "h", "j", "k")
        expect("Correspondence  1/5")
        keys("za")
        expect("Orders  1/7")
        keys("zc", ":invoice", "Enter")
        assert "INV-2481.pdf" in expect("Local PDF")
        keys("h", ":filter", "Enter")
        expect("returnable")
        keys("invoi", "Enter")
        expect("Orders  1/1")
        keys(":filter all", "Enter")
        expect("Orders  1/6")
        keys(":filter unmatched", "Enter", "/", "collection", "Enter")
        expect("Missing order reference")
        keys(":link-order", "Enter")
        expect("Find")
        keys("AT-507", "Enter")
        expect("Linked to order AT-507")
        assert "Collection point changed" in expect("Correspondence  2/2")
        keys("Space", "u")
        assert "Delivery today · AT-507" in expect("Refund overdue")
        keys("h", "Space", "c", "pi", "Enter")
        assert "Ledger" not in expect("Triage  1/1")
        keys(":q", "Enter")
        reader.exited()
        # Standard bindings also restore the manually attached message.
        reader.respawn()
        expect("Triage  1/1")
        keys("Space", "c", "be", "Enter")
        expect("[Task]")
        keys("Space", "m", "led", "Enter")
        expect("Orders  1/5")
        keys("/", "Atlas", "Enter")
        expect("Correspondence  2/2")
        keys("Tab", "k")
        expect("Correspondence  1/2")
        keys("Enter")
        assert "Correspondence" not in expect("Esc back")
        keys("Escape")
        expect("Correspondence  1/2")
        keys("q")
        reader.exited()
    finally:
        tmux("kill-server")


def trial(root, binary):
    home = root / "home"
    cli = [binary, "prototype", "--dir", home]

    def state():
        return read(cli, "list")

    def review(mid, line, context=ORDERS):
        current = message(state(), mid)
        req = [
            "review",
            mid,
            "--revision",
            str(current["revision"]),
            "--context",
            context,
            "--request-id",
            str(uuid4()),
            line,
        ]
        first = read(cli, *req)
        assert read(cli, *req) == first
        return first

    with database(root, disposable=True) as (db, _):

        def migrate():
            run(cli, "migrate", env={**os.environ, **db})

        migrate()
        with serve(cli, db):
            caps = read(cli, "capabilities")
            assert caps[-1]["views"] == [
                "Mail",
                "Task",
                "Ledger",
                "Briefing",
                "Calendar",
                "Session",
            ]
            assert all("Ledger" not in p["views"] for p in caps[:-1])
            read(cli, "seed")
            # Fail the first archive without losing the source or its links.
            (home / "invoices").touch()
            read(cli, "order-samples")
            pending = state()
            assert message(pending, PDF)["invoice_pending"]
            assert PDF in order(pending)["messages"]
            assert any("Invoice storage pending" in a for a in order(pending)["attention"])
            (home / "invoices").unlink()
            update = read(cli, "update", "--context", ORDERS)
            assert update["ledger"]["deliveries_today"] == ["AT-507 · Atlas Books"]
            before = state()
            assert len(before["ledger"]["orders"]) == 5 and not before["todos"]
            assert len(before["ledger"]["unresolved"]) == 1
            assert len(order(before)["messages"]) == 5
            assert len({message(before, mid)["thread"] for mid in order(before)["messages"]}) == 5
            assert {message(before, mid)["seen"] for mid in order(before)["messages"]} == {
                True,
                False,
            }
            assert all(
                not m["triage_contexts"] and not m["reviewed_contexts"]
                for m in before["messages"]
                if ORDERS in m["contexts"]
            )
            assert order(before)["instructions"].startswith("Register online")
            assert order(before)["items"][0]["estimated"]
            doc = message(before, PDF)["invoice_files"][0]
            file = home / "invoices" / (doc["id"] + ".pdf")
            assert file.read_bytes().startswith(b"%PDF-") and file.stat().st_size == doc["size"]
            read(cli, "order-samples")
            assert stable(before) == stable(state())
            terminal(root, cli)
            after = state()
            assert UNMATCHED in order(after, "AT-507")["messages"]
            assert not after["todos"] and not after["ledger"]["unresolved"]
            assert not message(after, UNMATCHED)["reviewed"]
            assert not message(after, SUPPORT)["seen"]
            review(SUPPORT, "ack-reminder " + BOOTS)
            assert order(state())["attention"] == ["Question from seller"]
            review(UNMATCHED, "reassign-order KL-909")
            review(PDF, "link-order KL-909")
            assert PDF in order(state(), "KL-909")["invoices"] and PDF in order(state())["invoices"]
            review(PDF, "unlink-order KL-909")
            assert (
                PDF not in order(state(), "KL-909")["messages"]
                and PDF in order(state())["invoices"]
            )
            review(REPLY, "add-context bestellungen", "pilot")
            shared = message(state(), REPLY)
            assert shared["triage_contexts"] == ["pilot"] and not shared["seen"]
            review(REPLY, "wrong-context personal")
            assert message(state(), REPLY)["triage_contexts"] == ["pilot", "personal"]
            assert all(REPLY not in o["messages"] for o in state()["ledger"]["orders"])
            assert not state()["todos"] and state()["status"]["pending"] == 0
            read(cli, "update", "--context", ORDERS)
            frozen = state()["ledger"]
        migrate()
        with serve(cli, db):
            read(cli, "order-samples")
            assert frozen == state()["ledger"]
            assert UNMATCHED in order(state(), "KL-909")["messages"]
            review(UNMATCHED, "unlink-order")
            assert state()["ledger"]["unresolved"][0]["message_id"] == UNMATCHED
            review(UNMATCHED, "ignore")
            assert not state()["ledger"]["unresolved"]
            assert len(list((home / "invoices").glob("*.pdf"))) == 1
            assert not state()["todos"]

            # Normal incoming mail, independent of the fixture importer. A seller
            # question inherits its order across the thread without a reference.
            def deliver(name, body, *, reply=False, documents=(), recipient=ORDERS):
                msg = EmailMessage()
                msg["From"] = "Mock Shop <orders@mockshop.example>"
                msg["To"] = f"{recipient}@example.test"
                msg["Subject"] = name
                msg["Date"] = "Mon, 14 Dec 2026 10:00:00 +0000"
                msg["Message-ID"] = f"<check-{name}@orders.example>"
                if reply:
                    msg["References"] = "<check-confirmation@orders.example>"
                    msg["In-Reply-To"] = msg["References"]
                msg.set_content(body)
                for index, data in enumerate(documents):
                    msg.add_attachment(
                        data, maintype="application", subtype="pdf", filename=f"invoice-{index}.pdf"
                    )
                (home / "worker/maildir/INBOX/new" / f"check-{name}").write_bytes(msg.as_bytes())
                return f"check-{name}@orders.example"

            baseline = len(state()["ledger"]["orders"])
            confirmation = deliver("confirmation", "Order: TEST-23\nMerchant: Mock Shop\nItem: Mug")
            shipping = deliver("dispatch", "Order: TEST-23\nDelivery: shipped")
            invoice = deliver(
                "invoice",
                "Order: TEST-23",
                documents=[file.read_bytes(), file.read_bytes() + b"% second invoice\n"],
            )
            read(cli, "ingest")
            question = deliver(
                "question", "Would you like gift wrapping?", reply=True, recipient="pilot"
            )
            read(cli, "ingest")
            imported = state()
            assert len(imported["ledger"]["orders"]) == baseline + 1
            assert set(order(imported, "TEST-23")["messages"]) == {
                confirmation,
                shipping,
                invoice,
                question,
            }
            assert len(message(imported, invoice)["invoice_files"]) == 2
            assert len(list((home / "invoices").glob("*.pdf"))) == 2
            assert message(imported, question)["contexts"] == [ORDERS]
            assert not any(
                message(imported, mid)["triage_contexts"]
                for mid in order(imported, "TEST-23")["messages"]
            )
            assert not imported["todos"]
            read(cli, "ingest")
            assert stable(state()) == stable(imported)
            ambiguous = deliver("unknown", "Merchant: Mock Shop")
            read(cli, "ingest")
            assert state()["ledger"]["unresolved"][0]["message_id"] == ambiguous
            review(ambiguous, "link-order TEST-23")
            review(ambiguous, "add-context studio")
            assert message(state(), ambiguous)["triage_contexts"] == ["studio"]
        with serve(cli, db):
            read(cli, "ingest")
            assert set(order(state(), "TEST-23")["messages"]) == {
                confirmation,
                shipping,
                invoice,
                question,
                ambiguous,
            }
            assert message(state(), ambiguous)["triage_contexts"] == ["studio"]
            assert not state()["todos"]
            # Creating work is an explicit choice independent of the ledger.
            review(question, "needs-reply Decline gift wrapping")
            assert len(state()["todos"]) == 1
            assert not order(state(), "TEST-23")["attention"]
            assert question in order(state(), "TEST-23")["messages"]
        (home / "context-policy.toml").write_text(
            "[bestellungen]\ntriage=true\nledger='orders'\nprocessor='orders'\n"
        )
        with serve(cli, db):
            assert read(cli, "capabilities")[-1]["views"] == [
                "Triage",
                "Mail",
                "Task",
                "Ledger",
                "Briefing",
                "Calendar",
                "Session",
            ]
            assert message(state(), SUPPORT)["triage_contexts"] == [ORDERS]
            assert order(state())["attention"] == ["Question from seller"]
            review(SUPPORT, "acknowledge")
            assert not order(state())["attention"]


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="mra-orders-", dir="/tmp") as name:
        trial(Path(name), Path(sys.argv[1]).resolve())
    print(
        "Passed Orders routing, ledger and reader, reminders, invoice, corrections, restart and policy override"
    )
