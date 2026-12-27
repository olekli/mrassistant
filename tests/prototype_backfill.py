"""Rehearse bounded archive reclassification with PostgreSQL and a fake strict broker."""

import argparse
import datetime as dt
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from prototype_live import (
    Adapter, Analysis, Mailbox, Server, database, deploy, ensure_source, read, run,
    serve, sql,
)
from prototype_sessions import session, direct
from broker import Broker
from test_pilot_broker import caps, response

POLICY = """
[teaching]
description = "Exams and coursework"
[misc]
description = "Everything else"
fallback = true
[private]
description = "Confidential material"
gdpr-strict = true
"""
START = "mail_backfill"
STATUS = "mail_backfill_status"
CANCEL = "mail_backfill_cancel"


def rehearse(root, binary, base):
    home, adapter, mailroot, tools = [root / n for n in ("home", "adapter", "source", "tools")]
    for folder in (tools, adapter, mailroot / "index"):
        folder.mkdir(parents=True, mode=0o700)
    cli = [binary, "prototype", "--dir", home]
    policy = root / "policy.toml"
    policy.write_text(POLICY)
    options = ["--live-policy", policy, "--adapter-dir", adapter, "--session-tools-dir", tools]
    call = Adapter(adapter)
    for folder in ("cur", "new", "tmp"):
        (mailroot / "maildir/INBOX" / folder).mkdir(parents=True)
    (mailroot / "maildir/INBOX/.uidvalidity").write_text("91\n1000\n")
    (mailroot / "mail-sync.lock").touch()
    (mailroot / "classify-from").write_text("2026-11-01")
    mailbox = Mailbox(mailroot, adapter)
    for i, (date, topic) in enumerate((
        ("2026-07-31T23:59:59", "Earlier exam"),
        ("2026-08-01T00:00:00", "Exam"),
        ("2026-08-05T05:30:00", "Concert"),
        ("2026-08-07T08:30:00", "Confidential"),
        ("2026-08-12T09:00:00", "Ignored"),
        ("2026-09-06T23:59:59", "Coursework"),
        ("2026-09-07T00:00:00", "Existing"),
        ("2026-09-12T12:00:00", "Later"),
    ), 1):
        sent = dt.datetime.fromisoformat(date).replace(tzinfo=ZoneInfo("Europe/Berlin"))
        ensure_source(mailroot, i, f"{i}@demo.test", topic, "Original " + topic, sent=sent)
    env = dict(os.environ, NOTMUCH_CONFIG=str(mailbox.config))
    run(["notmuch"], "new", "--no-hooks", env=env)
    for tag, i in [("teaching", 7), ("private", 4)]:
        run(["notmuch"], "tag", "+ctx-" + tag, "--", f"id:{i}@demo.test", env=env)
    path = tools / "codex/teaching.sock"
    sent = []

    def fake(*args):
        data = json.loads(args[-1])
        assert data["gdpr-strict"] and data["activity"] == "mail_classify"
        batch = json.loads(data["input"])
        assert batch["description"] == "Exams and coursework"
        reply = response(args[-1])
        results = []
        for record in batch["records"]:
            sent.append(record["subject"])
            assert record["body"].strip() == "Original " + record["subject"]
            results.append({"index": record["index"], "matched": record["subject"] != "Concert"})
        reply["result"]["results"] = results
        return 200, reply

    with (database(root, disposable=True) as (db, container), Server(adapter, mailbox) as source):
        db = deploy(cli, db, container, base)
        source.start()
        with serve(cli, db, *options), session(path) as codex, session(tools / "vibe/teaching.sock") as vibe:
            assert mailbox.scan(call, call("config")) == 8
            read(cli, "review", "5@demo.test", "--revision", "1", "ignore")
            info = codex(STATUS)
            assert info["messages"] == 1 and info["oldest"] == "2026-09-07", info
            assert info["backfill"]["status"] == "idle"
            for args in ({}, {"since": "2026-09-07"}, {"since": "2026-02-29"},
                         {"since": "2026-07-01", "context": "private"}):
                assert "error" in direct(path, START, args)
            assert call("next_backfill", limit=2) is None
            initial = codex(START, since="2026-08-01")
            assert initial == vibe(START, since="2026-08-01")
            assert initial["backfill"]["before"] == "2026-09-07", initial
            vibe(START, since="2026-07-01", denied=True)
            leased = call("next_backfill", limit=8)
            assert {r["subject"] for r in leased["rows"]} == {"Exam", "Concert", "Coursework"}, leased
            assert call("next_backfill", limit=8) is None
            assert vibe(CANCEL)["backfill"]["status"] == "cancelled"
            assert call("backfill_results", rows=[dict(id=r["id"], lease=r["lease"], matched=True)
                                                 for r in leased["rows"]]) == 0
            assert codex(STATUS)["messages"] == 1
            assert call("next_backfill", limit=8) is None
            vibe(START, since="2026-08-01")
            print("Passed context bounds, inclusive local dates, request validation, cancellation and stale results")

        with serve(cli, db, *options), session(path) as codex, session(tools / "vibe/teaching.sock") as vibe:
            assert codex(STATUS)["backfill"]["status"] == "waiting_for_classifier"
            broker = Broker(call, "https://fake", None, None, batch_size=3)
            with patch("broker.exchange", return_value=(200, caps())):
                broker.refresh()
            assert codex(STATUS)["backfill"]["status"] == "running"
            analysis = Analysis(mailbox, call, {}, broker=broker)
            with patch("broker.exchange", side_effect=fake):
                # The broker can dispatch only a prefix of leased messages.
                # The last one is still eligible without a manual retry.
                infer = broker.infer

                def shrink(*args, **kwargs):
                    with patch.object(broker, "batch_size", 2):
                        return infer(*args, **kwargs)

                with patch.object(broker, "infer", side_effect=shrink):
                    assert analysis.backfill()
                assert vibe(STATUS)["backfill"]["checked"] == 2
                assert vibe(STATUS)["backfill"]["failed"] == 0
                assert analysis.backfill()
                assert not analysis.backfill()
                assert sent == ["Coursework", "Concert", "Exam"], sent
                info = vibe(STATUS)
                assert info["messages"] == 3 and info["oldest"] == "2026-08-01", info
                job = info["backfill"]
                assert (job["checked"], job["added"], job["failed"], job["status"]) == (3, 2, 0, "completed")
                assert "Original Exam" in codex("mail_read", message_id="2@demo.test")["body"]
                for i in (1, 3, 4, 5, 8):
                    vibe("mail_read", message_id=f"{i}@demo.test", denied=True)
                assert not any(m["triage_contexts"] for m in read(cli, "list")["messages"])
                assert sql(container, "SELECT count(*) FROM pilot.flag_queue") == "0"
                assert sql(container, "SELECT count(*) FROM pilot.issues") == "0"
                assert sql(container, "SELECT count(*) FROM pilot.model_calls WHERE gdpr_strict AND ok AND context='teaching' AND activity='mail_classify'") == "2"
                assert sql(container, "SELECT contexts FROM pilot.messages WHERE id='2@demo.test'") == "{misc,teaching}"
                assert sql(container, "SELECT classify_from FROM pilot.live") == "2026-11-01"
                assert codex(START, since="2026-08-01")["backfill"] == job
                assert not analysis.backfill()
                codex(START, since="2026-07-01")
                assert analysis.backfill()
                assert sent == ["Coursework", "Concert", "Exam", "Earlier exam"]
                assert not analysis.backfill()
                assert vibe(STATUS)["messages"] == 4
                print("Passed restart, strict broker usage, scope, protected mail, negative cache and extension")

            def describe(value):
                sql(container, "UPDATE pilot.live SET context_settings=jsonb_set(context_settings,"
                    f" '{{contexts,teaching,description}}',to_jsonb('{value}'::text))")

            def decision(row, value):
                return call("backfill_results", rows=[dict(id=row["id"], lease=row["lease"], matched=value)])

            describe("Music")
            codex(START, since="2026-08-01")
            row, = call("next_backfill", limit=8)["rows"]
            assert row["subject"] == "Concert"
            describe("Arts")
            assert decision(row, True) == 0
            assert call("next_backfill", limit=8) is None
            assert vibe(STATUS)["backfill"]["status"] == "cancelled"
            vibe(START, since="2026-08-01")
            row, = call("next_backfill", limit=8)["rows"]
            assert decision(row, None) == 0
            assert call("next_backfill", limit=8) is None
            assert vibe(STATUS)["backfill"]["status"] == "completed_with_errors"
            codex(START, since="2026-08-01")
            row, = call("next_backfill", limit=8)["rows"]
            assert row["subject"] == "Concert"
            read(cli, "review", row["id"], "--revision", str(row["revision"]), "ignore")
            assert decision(row, True) == 0
            assert call("next_backfill", limit=8) is None
            assert vibe(STATUS)["messages"] == 4
            print("Passed changed descriptions, failed-item retry and suppression during classification")
        source.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--deployment-base", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="mra-archive-") as work:
        rehearse(Path(work), args.binary.resolve(), args.deployment_base)
