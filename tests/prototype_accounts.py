"""Rehearse live additional account sync against disposable PostgreSQL and stub providers."""

import argparse
import json
import socket
import tempfile
from datetime import date
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

from prototype_live import POLICIES, Adapter, Analysis, Server, database, deploy, serve, sql
from test_pilot_accounts import CAL, MAIL

EXTRA = """
[contexts.events]
description = "Lectures"
mail = ["work"]
calendars = ["planning"]

[mail.work]
address = "alex@example.test"
imap_host = "imap.example.test"
credential_ref = "work"

[calendar.planning]
username = "alex"
collection_url = "https://dav.example.test/team/"
credential_ref = "planning"
"""


def rehearse(root, binary, base):
    home = root / "home"
    directory = root / "adapter"
    directory.mkdir(mode=0o700)
    cli = [binary, "prototype", "--dir", home]
    call = Adapter(directory)

    def reader(op, version=7, *, expect_error=None, **data):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(10)
            # The gateway suite substitutes the reader directory on the CLI.
            # Preserve the explicit legacy compatibility check on its socket.
            sock.connect(str((cli[-1] if version == 7 else home) / "state.sock"))
            sock.sendall(
                json.dumps({"version": version, "request": {"op": op, **data}}).encode() + b"\n"
            )
            with sock.makefile("rb") as stream:
                answer = json.loads(stream.readline())
        if expect_error:
            assert expect_error in answer.get("error", ""), answer
            return
        assert "error" not in answer, answer.get("error")
        return answer["result"]

    def save(text, **kwargs):
        reader("save_settings", config=text, revision=reader("get_settings")["revision"], **kwargs)

    def mail(**args):
        return call("account_mail", account="work", settings=MAIL, validity=12, **args)

    def delivery(uid):
        return {
            "uid": uid,
            "parents": [] if uid != 2 else ["1@example.test"],
            "mail": {
                "id": f"{uid}@example.test",
                "fingerprint": f"{uid:064x}",
                "from": "Pat <pat@example.test>",
                "to": "alex@example.test",
                "cc": "",
                "date": "2026-12-10",
                "subject": "Lectures",
                "timestamp": 1797000000 + uid,
                "summary": "",
                "seen": False,
            },
            "body": "Unique extra text",
            "details": {"plain": "Text"},
        }

    with database(root, disposable=True) as (db, container):
        db = deploy(cli, db, container, base)
        with serve(cli, db, "--live-policy", POLICIES, "--adapter-dir", directory):
            call("seed_settings", descriptions={p["name"]: "Test" for p in call("config")})
            initial = reader("get_settings")["config"]
            save(initial + EXTRA)

            # IMAP subscriptions are independent of provisioned sending identities.
            def with_sender(value):
                return initial + EXTRA.replace(
                    'description = "Lectures"', f'description = "Lectures"\ndefault_sender = {value}'
                )

            query = "SELECT context_settings #>> '{contexts,events,default_sender}' FROM pilot.live"
            assert not sql(container, query)
            sql(container, "UPDATE pilot.live SET reply_senders=ARRAY['Alex@example.test']")
            before = reader("get_settings")
            for value in (
                '"alex@example.test"',
                '"other@example.test"',
                '"Alex <Alex@example.test>"',
                '["Alex@example.test"]',
            ):
                save(with_sender(value), expect_error="default_sender")
            assert reader("get_settings") == before
            configured = with_sender('"Alex@EXAMPLE.test"')
            save(configured)
            assert sql(container, query) == "Alex@example.test"
            assert reader("get_settings")["config"] == configured
            sql(container, "UPDATE pilot.live SET reply_senders='{}'")
            save(configured.replace("Lectures", "Talks"))
            assert sql(container, query) == "Alex@example.test"
            save(initial + EXTRA)
            assert not sql(container, query)
            save(configured, expect_error="default_sender")

            assert mail(initial=0) == 0
            assert mail(delivery=delivery(1)) == 1
            assert mail(delivery=delivery(1)) == 1
            assert mail(delivery=delivery(2)) == 2
            assert mail(delivery=delivery(3)) == 3
            assert mail(through=5) == 5
            assert mail(initial=1000) == 5
            try:
                call("account_mail", account="work", settings=MAIL, validity=13, initial=0)
            except ValueError:
                pass
            else:
                raise AssertionError("UIDVALIDITY changed without an error")

            ids = [f"imap:work:12:{i}" for i in range(1, 4)]
            state = reader("list")
            rows = {m["id"]: m for m in state["messages"]}
            assert set(rows) == set(ids)
            assert not reader("list", version=6)["messages"]
            assert rows[ids[0]]["thread"] == rows[ids[1]]["thread"]
            assert rows[ids[0]]["triage_contexts"] == ["events"]
            assert reader("bodies", ids=ids) == ["Unique extra text"] * 3
            assert reader("bodies", ids=ids[:1], details=True) == [{"plain": "Text"}]
            mock = Mock()
            mock.matches.return_value = []
            with Server(directory, mock) as server:
                server.start()
                try:
                    page = reader("archive", offset=0, query="Unique extra text")
                    assert set(page["page"]["ids"]) == set(ids)
                finally:
                    server.shutdown()
            reader(
                "review",
                request_id=str(uuid4()),
                context="events",
                line="needs-reply Sample",
                message_id=ids[0],
                revision=rows[ids[0]]["revision"],
            )
            assert call("flags") == [] and call("next_mail") == [] and call("next_threads") == []
            assert call("next_draft") is None
            (job,) = call("next_tasks", original_sources=True)
            assert job["notes"][0]["note"] == "Sample"
            assert job["messages"][0]["body"] == "Unique extra text"
            # Another linked message cannot stand in for the annotated one.
            sql(container, "UPDATE pilot.sources SET suppressed=true WHERE message_id='imap:work:12:1'")
            assert not call("next_tasks", original_sources=True)
            sql(container, "UPDATE pilot.sources SET suppressed=false WHERE message_id='imap:work:12:1'")
            assert call("next_tasks", original_sources=True)[0]["notes"] == job["notes"]
            # Simulate the pending local-only instruction on a pre-upgrade task.
            sql(container, "UPDATE pilot.instructions SET immediate=false")
            reader("update", context="events")
            assert not call("next_tasks", original_sources=True)
            assert sql(container, "SELECT count(*) FROM pilot.drafts") == "0"
            assert sql(container, "SELECT count(*) FROM pilot.flag_queue") == "0"
            assert sql(container, "SELECT count(*) FROM pilot.issues WHERE external_origin") == "1"

            def calendar(events):
                return call("account_calendar", account="planning", settings=CAL, events=events)

            event = {
                "id": "Lunch",
                "title": "Lunch",
                "start": "2026-12-20T12:00",
                "end": "2026-12-20T13:00",
                "all_day": False,
                "free": False,
                "location": "Lounge",
            }
            assert calendar([event]) == 1
            assert calendar(None) is False
            plan = reader("list")["planning"]
            assert plan["calendars"][0]["stale"]
            assert plan["events"][0]["title"] == "Lunch"
            assert calendar([event]) == 1
            save(initial + EXTRA.replace('["work"]', "[]").replace('["planning"]', "[]"))
            assert not reader("list")["planning"]["events"]
            assert all(not m["triage_contexts"] for m in reader("list")["messages"])
            save(initial + EXTRA)
            rows = {m["id"]: m for m in reader("list")["messages"]}
            assert rows[ids[2]]["triage_contexts"] == ["events"]
            assert rows[ids[0]]["issue"] == rows[ids[1]]["issue"] == "PILOT-1"

            # A read-only subscription keeps its own routing as well as a
            # locally recognized receipt, including after a settings refresh.
            receipt = delivery(6)
            receipt["mail"]["subject"] = "Your receipt #SUB-483"
            assert mail(delivery=receipt) == 6
            save(initial + EXTRA.replace("Lectures", "Talks"))
            state = reader("list")
            document, = state["ledger"]["documents"]
            assert document["kind"] == "receipt" and document["number"] == "SUB-483"
            assert document["messages"] == ["imap:work:12:6"]
            item = next(m for m in state["messages"] if m["id"] == "imap:work:12:6")
            assert item["contexts"] == ["events"]
            assert item["triage_contexts"] == ["events"]
            assert not call("next_mail") and not call("flags")
            reader(
                "review",
                request_id=str(uuid4()),
                message_id=ids[2],
                revision=rows[ids[2]]["revision"],
                context="events",
                line="add-context invoices",
            )
            manual = reader("list")
            assert len(manual["ledger"]["documents"]) == 2
            added = next(m for m in manual["messages"] if m["id"] == ids[2])
            assert added["contexts"] == ["events", "invoices"]
            assert not call("next_mail") and not call("flags")
            print("Passed local receipt filing and manual correction on a read-only account")

            # The deadline must already be correct at creation, including
            # over a year boundary and a weekend.
            today = date.fromisoformat(reader("list")["planning"]["today"])
            december = date(today.year, 12, 22)
            if december < today:
                december = december.replace(year=today.year + 1)
            cases = [
                ("needs-action", "2027-01-03"),
                ("needs-action Book room deadline 2027-01-15", "2027-01-15"),
                ("needs-action Raum bis 15.01.2027 buchen", "2027-01-15"),
                ("needs-action Book room, no deadline", None),
                ("needs-action Book room until 22nd Dec", december.isoformat()),
                ("needs-action Raum bis 22. Dez. 2027 buchen", "2027-12-22"),
                ("needs-action Book room until 31st April", "invalid"),
            ]
            for uid, (line, expected) in enumerate(cases, start=7):
                item = delivery(uid)
                item["mail"].update(date="Thu, 31 Dec 2026 14:15:00 +0100", timestamp=1798722900)
                assert mail(delivery=item) == uid
                mid = f"imap:work:12:{uid}"
                before = reader("list")
                row = next(m for m in before["messages"] if m["id"] == mid)
                receipt = reader(
                    "review",
                    expect_error="Invalid deadline" if expected == "invalid" else None,
                    request_id=str(uuid4()),
                    context="events",
                    line=line,
                    message_id=mid,
                    revision=row["revision"],
                )
                snapshot = reader("list")
                message = next(m for m in snapshot["messages"] if m["id"] == mid)
                if expected == "invalid":
                    assert message == row and snapshot["todos"] == before["todos"]
                    continue
                tasks = {t["key"]: t for t in snapshot["todos"]}
                assert tasks[receipt["issue"]]["deadline"] == expected, line
                assert message.get("note") == (line.partition(" ")[2] or None)
            seen = []

            def model(prompt, batch, schema):
                (record,) = batch["records"]
                (source,) = record["messages"]
                assert source["source"] == "mail" and source["notes"] == ([0] if record["notes"] else [])
                assert source["body"] == "Unique extra text"
                assert "imap:work:" not in str(batch)
                assert "candidates" in record
                seen.append(record["notes"][0]["note"] if record["notes"] else "")
                return [dict(index=0, summary="Book the lecture room", project=None,
                             relation="independent", target=None, clarification=None, combined_summary=None,
                             priority=None, deadline=None, scheduled=None)]

            analysis = Analysis(mock, call, {"events": "Lectures"}, model)
            for _ in cases[:-1]:
                assert analysis.step(tasks_only=True) == "task"
            assert not analysis.step(tasks_only=True)
            assert seen == [line.partition(" ")[2] for line, _ in cases[:-1]]
            assert not call("flags") and not call("next_draft")
            assert sql(container, "SELECT count(*) FROM pilot.instructions WHERE consumed_at IS NULL") == "1"
            mock.read.assert_not_called()
            print("Passed immediate additional IMAP tasks without resubmitting historical notes")
            print(
                "Passed isolated account cursor, search, reader, task, flag/draft exclusion and CalDAV replacement"
            )

            def lookup(uid):
                mid = f"imap:work:12:{uid}"
                return next(m for m in reader("list")["messages"] if m["id"] == mid)

            # The first subscriber wins even though alpha sorts before events.
            second = '\n[contexts.alpha]\ndescription = "Second"\nmail = ["work"]\n'
            shared = initial + EXTRA + second
            save(shared)
            assert mail(delivery=delivery(14)) == 14
            assert lookup(14)["contexts"] == lookup(6)["contexts"] == ["events"]

            # A settings edit must leave historical sharing and invoice labels intact.
            sql(
                container,
                """UPDATE pilot.messages SET contexts=ARRAY['events','alpha']
                   WHERE id='imap:work:12:14';
                   UPDATE pilot.messages SET contexts=ARRAY['events','invoices']
                   WHERE id='imap:work:12:6';""",
            )
            previous = [lookup(14), lookup(6)]
            save(shared.replace("Lectures", "Talks"))
            assert [lookup(14), lookup(6)] == previous
            save(initial + EXTRA.replace('["work"]', "[]") + second)
            assert lookup(14)["contexts"] == lookup(6)["contexts"] == ["alpha"]
            assert lookup(3)["contexts"] == ["events", "invoices"]
            assert lookup(1)["contexts"] == ["events"]

            # A subscribed task has precedence over account order, but strict
            # policy takes precedence over both ordering and task inheritance.
            save(initial + second + EXTRA)
            reply = delivery(15)
            reply["parents"] = ["1@example.test"]
            assert mail(delivery=reply) == 15
            attached = lookup(15)
            assert attached["contexts"] == ["events"] and attached["issue"] == "PILOT-1"
            save(shared)
            sql(container, "UPDATE pilot.contexts SET gdpr_strict=true WHERE name='alpha'")
            reply = delivery(16)
            reply["parents"] = ["1@example.test"]
            assert mail(delivery=reply) == 16
            strict = lookup(16)
            assert strict["contexts"] == ["alpha"] and not strict["issue"]
            assert strict["excluded_contexts"] == ["events"]
            print("Passed single-owner account routing, strict policy and legacy memberships")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--deployment-base", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        rehearse(Path(name), args.binary.resolve(), args.deployment_base)
