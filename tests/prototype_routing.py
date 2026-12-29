#!/usr/bin/env python3
"""Rehearse task matching with synthetic mail, local PostgreSQL and a fake model."""

import argparse
import hashlib
import tempfile
from email.message import EmailMessage
from pathlib import Path
from uuid import uuid4

from prototype_drafts import request
from prototype_live import (
    Adapter,
    Analysis,
    Mailbox,
    Server,
    database,
    deploy,
    serve,
    vim_reader,
)

# prototype_live puts the local worker modules on sys.path.
# isort: split
from mailbox_source import fields
from test_attachment_text import pdf


def rehearse(root, binary, base):
    adapter, home = root / "adapter", root / "home"
    adapter.mkdir(mode=0o700)
    cli = [binary, "prototype", "--dir", home]
    policy = root / "policy.toml"
    policy.write_text("[home]\nfallback=true\n[work]\n")
    options = ["--live-policy", policy, "--adapter-dir", adapter]
    call = Adapter(adapter)
    mailbox = Mailbox(root / "source", adapter)
    for folder in ("cur", "new"):
        (mailbox.inbox / folder).mkdir(parents=True)

    def deliver(uid, subject, *, parent=None, invoice=False):
        mid, key = f"item{uid}@workshop.test", f"fixture-{uid}"
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["Message-ID"] = f"<{mid}>"
        msg["From"] = "Workshop <billing@workshop.test>"
        msg["To"] = "alex@example.test"
        msg["Date"] = "Mon, 14 Dec 2026 10:00:00 +0100"
        if parent:
            msg["In-Reply-To"] = f"<{parent}>"
        msg.set_content("See attached invoice.pdf." if invoice else subject)
        if invoice:
            msg.add_attachment(
                pdf(b"Case Q-502. Heat load calculation. EUR 270."),
                maintype="application",
                subtype="pdf",
                filename="invoice.pdf",
            )
        data = msg.as_bytes()
        (mailbox.inbox / "cur" / key).write_bytes(data)
        mail, parents = fields(data, 0)
        mail.update(fingerprint=hashlib.sha256(data).hexdigest(), seen=False)
        row = {"key": key, "uid": uid, "mail": mail, "parents": parents, "contexts": ["home"]}
        assert call("capture", rows=[row])["routed"] == 1
        return mid

    def client(op, *, reject=False, **args):
        packet = dict(op=op, **args)
        result = request(home, packet, 7)
        if reject:
            assert "error" in result, result
            return
        assert "result" in result, result
        if "request_id" in packet:
            assert result == request(home, packet, 7)
        return result["result"]

    def todos():
        return {t["key"]: t for t in client("list")["todos"]}

    def message(mid):
        return next(m for m in client("list")["messages"] if m["id"] == mid)

    def edit(key, line, *, reject=False):
        revision = 0 if line.startswith("new-task ") else todos()[key]["revision"]
        result = client(
            "edit",
            key=key,
            line=line,
            revision=revision,
            request_id=str(uuid4()),
            reject=reject,
        )
        if not reject:
            return result["issue"]

    def review(mid, line):
        return client(
            "review",
            context="home",
            message_id=mid,
            revision=message(mid)["revision"],
            request_id=str(uuid4()),
            line=line,
        )["issue"]

    def jobs():
        return call("next_tasks", allowed=["task_update"], original_sources=True)

    def apply(job, relation, *, target=None, reason=None, combined=None, **edits):
        return call(
            "task",
            result={
                "key": job["key"],
                "digest": job["digest"],
                "summary": "Check the workshop's message.",
                "relation": relation,
                "target": target,
                "clarification": reason,
                "combined_summary": combined,
                **edits,
            },
        )

    with database(root, disposable=True) as (db, container):
        db = deploy(cli, db, container, base)
        with serve(cli, db, *options):
            call("inventory", max_uid=100, validity=500, classify_from="2020-01-01")
            original = deliver(1, "Discuss the heat pump quotation Q-502")
            call("imported")
            target = edit("home", "new-task Discuss the heat pump quotation Q-502")
            review(original, f"assign-task {target}")
            edit(target, "deadline 2027-01-07")
            closed = edit("home", "new-task Previous quote")
            edit(closed, "done")
            private = edit("work", "new-task Private project elsewhere")

            # A different thread about exactly the same work. Only the open
            # task in this context is eligible, and never the provisional task.
            second = deliver(2, "Corrected quotation Q-502")
            note = "Discuss the corrected figures."
            provisional = review(second, "needs-action " + note)
            (job,) = jobs()
            assert job["key"] == provisional
            assert [c["key"] for c in job["candidates"]] == [target]
            assert job["messages"][0]["inspect_attachments"]
            combined = "Discuss heat pump quotation Q-502 with the corrected figures."
            before = todos()
            for bad, reason in (
                (private, None),
                (closed, None),
                (provisional, None),
                ("PILOT-999999", None),
                (target, "Conflicting reference numbers."),
            ):
                try:
                    accepted = apply(job, "same", target=bad, reason=reason, combined=combined)
                except ValueError:
                    continue
                assert not accepted, bad
            assert before == todos() and message(second)["issue"] == provisional

            # The candidate is edited while the model is working.
            edit(target, "priority P1")
            assert not apply(job, "same", target=target, combined=combined)
            (fresh,) = jobs()
            assert fresh["digest"] != job["digest"]
            assert apply(fresh, "same", target=target, combined=combined)
            assert not apply(fresh, "same", target=target, combined=combined)
            assert not jobs()

            tasks = todos()
            assert {k for k, t in tasks.items() if not t["completed"]} == {target, private}
            assert tasks[target]["summary"] == combined
            assert tasks[target]["priority"] == 1 and tasks[target]["deadline"] == "2027-01-07"
            assert message(second)["note"] == note and message(second)["seen"]
            follow = deliver(3, "Re: corrected quotation", parent=second)
            for mid in (original, second, follow):
                assert message(mid)["issue"] == target
                assert not message(mid)["triage_contexts"]

            # The invoice contradicts an assumption in the note. Run the
            # actual worker, including PDF text extraction, with a stub model.
            invoice = deliver(4, "Invoice Q-502", invoice=True)
            instruction = "Check who pays this invoice for the bathroom repairs."
            child = review(invoice, "needs-action " + instruction)
            reason = "The invoice lists heat load calculations, not bathroom repairs."

            def model(prompt, batch, schema):
                (record,) = batch["records"]
                (source,) = record["messages"]
                assert "Heat load calculation" in source["attachments"][0]["text"]
                assert record["notes"] == [{"note": instruction}]
                assert [c["key"] for c in record["candidates"]] == [target]
                assert "Private project elsewhere" not in str(batch)
                assert "fingerprint" not in str(batch) and "fixture-4" not in str(batch)
                return [
                    {
                        "index": 0,
                        "project": None,
                        "scheduled": None,
                        "deadline": None,
                        "priority": None,
                        "summary": "Check who pays for the heat load calculation.",
                        "relation": "subtask",
                        "target": target,
                        "clarification": reason,
                        "combined_summary": None,
                    }
                ]

            worker = Analysis(mailbox, call, {}, model)
            assert worker.step(tasks_only=True) == "task"
            assert not worker.step(tasks_only=True)
            flagged = todos()[child]
            assert not flagged["parent"] and not flagged["notes"]
            assert flagged["clarification"]["reason"] == reason
            assert flagged["clarification"]["target"] == target
            assert flagged["clarification"]["action"] == "subtask"
            assert message(invoice)["issue"] == child and message(invoice)["note"] == instruction
            assert todos()[target] == tasks[target]

        # A suggestion remains pending across service restarts. Accepting a
        # child relationship keeps its own invoice, deadline and task number.
        with serve(cli, db, *options):
            assert todos()[child] == flagged
            with Server(adapter, mailbox) as source:
                source.start()
                try:
                    with vim_reader(root, cli) as (keys, expect):
                        expect("1 to clarify")
                        keys("/clarification", "Enter")
                        assert "Subtask of" in expect(reason)
                        keys(":accept-suggestion", "Enter")
                        expect(f"Make {child} a subtask of {target}")
                        assert not todos()[child]["parent"]
                        keys("Escape")
                        expect(reason)
                        keys(":accept-suggestion", "Enter")
                        expect(f"Make {child} a subtask of {target}")
                        keys("Enter")
                        expect(f"Suggestion applied · {child}")
                finally:
                    source.shutdown()
            accepted = todos()[child]
            assert accepted["parent"] == target and not accepted.get("clarification")
            assert accepted["deadline"] == flagged["deadline"]
            assert message(invoice)["issue"] == child
            edit(child, "accept-suggestion", reject=True)

            # An ambiguous match is never applied silently, including when
            # there are no operator notes. A stale suggestion cannot be used.
            query = deliver(5, "Unclear quotation")
            separate = review(query, "needs-action")
            (job,) = jobs()
            assert job["key"] == separate and not job["notes"]
            assert apply(job, "ambiguous", target=target, reason="Which quotation?")
            assert todos()[separate]["clarification"]["action"] == "link"
            edit(target, "priority P2")
            edit(separate, "accept-suggestion", reject=True)
            assert message(query)["issue"] == separate
            assert edit(separate, "dismiss") == separate
            assert not todos()[separate].get("clarification")
            assert message(query)["issue"] == separate

            # No clear target, then a confirmed link. No new child tasks or
            # automatic decisions on subsequent ordinary message notes.
            check = deliver(6, "Check delivery address")
            review_only = review(check, "needs-action Confirm the delivery address.")
            (job,) = jobs()
            assert apply(job, "ambiguous", reason="Two different addresses are listed.")
            assert todos()[review_only]["clarification"]["action"] == "review"
            edit(review_only, "accept-suggestion", reject=True)
            edit(review_only, "dismiss")
            related = deliver(7, "Second copy of the delivery address")
            possible = review(related, "needs-action Check the address.")
            (job,) = jobs()
            assert apply(job, "ambiguous", target=review_only, reason="Same delivery?")
            assert message(related)["issue"] == possible
            assert edit(possible, "accept-suggestion") == review_only
            assert message(related)["issue"] == review_only
            other = deliver(8, "Organize transport")
            independent = review(other, "needs-action")
            (job,) = jobs()
            assert apply(job, "independent")
            assert not todos()[independent].get("clarification")
            review(other, "message-note Confirm arrival.")
            (later,) = jobs()
            assert "candidates" not in later and later["key"] == independent
            assert not any(m.get("inspect_attachments") for m in later["messages"])
            assert call(
                "task",
                result={
                    "key": independent,
                    "digest": later["digest"],
                    "summary": "Confirm arrival.",
                },
            )
            assert not jobs()

            # A user correction during processing takes precedence. Even
            # moving the message back must not restore an old suggestion.
            moved = deliver(9, "Clarify the reference")
            first = review(moved, "needs-action")
            (outstanding,) = jobs()
            review(moved, f"reassign-task {target}")
            assert not apply(outstanding, "subtask", target=target, reason="Possibly related.")
            review(moved, f"reassign-task {first}")
            assert not jobs()
            assert not todos()[first].get("clarification")

            # A request without an operator note cannot copy a default date
            # or set priority on an existing task. A later explicit date
            # survives even if the model overlooks that part of the note.
            slot = edit("home", "new-task Confirm visit")
            visit = deliver(10, "Change visit time")
            provisional = review(visit, "needs-action")
            (job,) = jobs()
            for bad in ({"priority": 1}, {"deadline": job["deadline"]}):
                try:
                    accepted = apply(job, "same", target=slot, combined="Confirm visit.", **bad)
                except ValueError:
                    continue
                assert not accepted
            assert message(visit)["issue"] == provisional
            assert apply(job, "same", target=slot, combined="Confirm visit.")
            assert todos()[slot]["deadline"] is None
            reminder = deliver(11, "Set visit deadline")
            review(reminder, "needs-action Confirm visit by 2027-01-03")
            (job,) = jobs()
            assert apply(job, "same", target=slot, combined="Confirm visit.")
            assert todos()[slot]["deadline"] == "2027-01-03"

            # Adding a child doesn't increment its parent's revision. The
            # matching service must still avoid hiding that work.
            followup = deliver(12, "Visit details")
            kept = review(followup, "needs-action")
            (job,) = jobs()
            child = edit(kept, "subtask Verify delivery hours")
            # The newly visible child also changes the candidate set.
            assert not apply(job, "same", target=slot, combined="Stale response.")
            (job,) = jobs()
            assert apply(job, "same", target=slot, combined="Confirm visit and check times.")
            assert todos()[child]["parent"] == kept
            assert todos()[kept]["clarification"]["action"] == "review"
            assert message(followup)["issue"] == kept
            edit(kept, "accept-suggestion", reject=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--deployment-base", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="mra-routing-") as tmp:
        rehearse(Path(tmp), args.binary.resolve(), args.deployment_base)
    print("Passed task matching, invoice evidence, clarification review and stale updates")
