#!/usr/bin/env python3
"""Real Rust broker, worker and state with synthetic mail and disposable PostgreSQL."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from prototype_drafts import request
from prototype_live import (
    POLICIES,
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
    wait_for,
)

BROKER_ROOT = Path(os.environ.get("INFERENCE_BROKER_ROOT", ROOT / "inference-broker"))
sys.path.insert(0, str(BROKER_ROOT / "tests"))
from broker import ACTIVITIES, Broker
from loopback import Lab, completion

PRIOR = "467b79c9-98d6-4f2d-9904-017930a96038"


def install_old(home, container, base):
    home.mkdir(mode=0o700)
    identity = str(uuid4())
    (home / ".prototype").write_text(identity + "\n")
    migrations = "".join(
        (ROOT / "src/prototype" / f"{i:03}.sql").read_text() for i in range(1, 12)
    )
    fingerprint = hashlib.sha256(migrations.encode()).hexdigest()
    owner = "SET ROLE pilot_owner;" if base else ""
    sql(
        container,
        f"""{owner}
        CREATE SCHEMA IF NOT EXISTS pilot;
        CREATE TABLE pilot.installation (version integer PRIMARY KEY, checksum text NOT NULL, home uuid NOT NULL UNIQUE);
        {migrations}
        INSERT INTO pilot.installation VALUES(11,'{fingerprint}','{identity}');
        INSERT INTO pilot.model_calls(id,activity,items,started_at,finished_at,model,ok,input_tokens,
            cached_input_tokens,cache_write_input_tokens,output_tokens,reasoning_output_tokens,total_tokens)
        VALUES('{PRIOR}','mail_summary',2,now()-interval '2 hours',now()-interval '119 minutes',
            'historic',true,123,7,0,15,3,138);""",
    )
    return sql(container, "SELECT to_jsonb(c) FROM pilot.model_calls c")


def check_thread_backlog(container, call, analysis, broker, status):
    """Holding a full page of recent conversations must leave older ones runnable."""
    assert not call("next_threads")
    sql(
        container,
        """
        WITH copies AS (
            INSERT INTO pilot.threads(id,contexts)
            SELECT gen_random_uuid(), ARRAY['prints'] FROM generate_series(1,65)
            RETURNING id
        ), messages AS (
            INSERT INTO pilot.messages(id,fingerprint,thread_id,route,headers,sent_at,contexts)
            SELECT 'backlog-'||t.id||'-'||i, m.fingerprint, t.id, 'thread', m.headers,
                   row_number() OVER (ORDER BY t.id,i), ARRAY['prints']
            FROM copies t CROSS JOIN generate_series(1,2) i CROSS JOIN pilot.messages m
            WHERE m.id='test1@demo.test'
            RETURNING id,fingerprint,headers
        )
        INSERT INTO pilot.sources(local_key,message_id,fingerprint,parents,historical,
                                  archive_only,headers,routed,summarized)
        SELECT id,id,fingerprint,'{}',false,false,headers,true,true FROM messages;
        """,
    )
    held = set()
    while len(held) < 64:
        rows = call("next_threads")
        assert rows, len(held)
        for row in rows[: 64 - len(held)]:
            assert row["thread"] not in held
            held.add(row["thread"])
            call(
                "delay",
                kind="thread",
                identity=row["thread"] + "/" + row["context"],
                digest=row["digest"],
                reason="too_large",
            )
    remaining = call("next_threads")
    assert len(remaining) == 1 and remaining[0]["thread"] not in held, remaining
    assert status()["inference"]["held_work"] == 64
    broker.refresh()
    assert analysis.step(threads_first=True) == "thread"
    assert not call("next_threads")
    # New evidence changes the digest, so a held conversation is eligible again.
    changed = min(held)
    sql(
        container,
        f"""UPDATE pilot.messages SET headers=headers||jsonb_build_object('summary','New facts')
            WHERE thread_id='{changed}'""",
    )
    assert [row["thread"] for row in call("next_threads")] == [changed]
    assert analysis.step(threads_first=True) == "thread"
    assert not call("next_threads")
    assert status()["inference"]["held_work"] == 63
    print("Passed older eligible conversations behind 64 holds and changed evidence")


def fake(body):
    data = json.loads(body["messages"][1]["content"])
    rows = data["records"]
    props = body["response_format"]["json_schema"]["schema"]["properties"]["results"][
        "items"
    ]["properties"]
    results = []
    for row in rows:
        result = {"index": row["index"], "summary": "Freitag passt."}
        if "facts" in props:
            result["facts"] = {
                "references": ["DE-451"],
                "merchant": "Example",
                "items": [{"name": "Book", "amount": "EUR 5"}],
                "total": "EUR 5",
                "delivery": "shipped",
                "expected": None,
                "received": None,
                "payment": "paid",
                "pay_by": None,
                "returns": "",
                "return_by": None,
                "period": None,
                "instructions": "",
                "refund": "",
                "refund_by": None,
                "invoice": False,
                "attention": "",
            }
        elif "contexts" in props:
            result["contexts"] = {
                "Mixed": ["spare-bin", "prints", "sports"],
                "Ordinary": ["spare-bin"],
            }.get(
                row["subject"],
                ["bestellungen" if "Order" in row["subject"] else "prints"],
            )
        elif "body" in props:
            result = {"index": 0, "body": "Guten Tag,\n\nFreitag passt."}
        elif "priority" in props:
            result.update(
                project="Heating" if row["choices"] else None,
                scheduled=None,
                priority=None,
                deadline=None,
            )
            result["summary"] = (
                "Confirm Friday" if row["notes"] or row["task_note"] else None
            )
            if "subtasks" in props:
                result["subtasks"] = ["Arrange access"]
            if "checklist" in props:
                result["checklist"] = ["Collect keys", "Check heating"]
        elif "project" in props:
            assert set(row) == {"index", "title", "summary", "choices", "messages"}
            result = {"index": 0, "project": "Heating"}
        if "documents" in props:
            result["documents"] = []
        results.append(result)
    return 200, completion(body, {"results": results[::-1]})


def rehearse(root, binary, base, lab, *, strict_trial=False):
    home, adapter, mailroot = root / "home", root / "adapter", root / "source"
    cli = [binary, "prototype", "--dir", home]
    options = ["--live-policy", POLICIES, "--adapter-dir", adapter]
    for folder in ("cur", "new", "tmp"):
        (mailroot / "maildir/INBOX" / folder).mkdir(parents=True)
    (mailroot / "maildir/INBOX/.uidvalidity").write_text("91\n1000\n")
    (mailroot / "mail-sync.lock").touch()
    (mailroot / "classify-from").write_text("2000-01-01")
    for folder in [adapter, mailroot / "index"]:
        folder.mkdir(mode=0o700)
    mailbox = Mailbox(mailroot, adapter)
    call = Adapter(adapter)
    config = {"prints": "Personal", "bestellungen": "Orders"}
    if strict_trial:
        config.update({"sports": "Sports", "spare-bin": "Other"})
    lab.answer = fake
    pause = lab.root / "pause"
    broker = Broker(call, lab.url, lab.key, lab.ca, pause=pause)
    analysis = Analysis(mailbox, call, config, broker=broker)
    source = Server(adapter, mailbox)
    source.start()

    def status():
        return read(cli, "status")["live"]

    def add(uid, subject="Heating", parent=None):
        mid = f"test{uid}@demo.test"
        ensure_source(
            mailroot,
            uid,
            mid,
            subject,
            "PRIVATE_CANARY Freitag? DE-451\n> HIDDEN_QUOTE\nhttps://example.test/?key=sentinel",
            parent=parent,
        )
        return mid

    def scan():
        run(
            ["notmuch"],
            "new",
            "--no-hooks",
            env=dict(os.environ, NOTMUCH_CONFIG=str(mailbox.config)),
        )
        return mailbox.scan(call, call("config"))

    def get(mid):
        return next(m for m in read(cli, "list")["messages"] if m["id"] == mid)

    def draft(mid):
        return next(
            m
            for m in read(cli, "list")["messages"]
            if m.get("reply", {}).get("source") == mid
        )

    def review(mid, line="needs-reply Bitte Freitag bestätigen", context="prints"):
        return read(
            cli,
            "review",
            mid,
            "--context",
            context,
            "--revision",
            str(get(mid)["revision"]),
            "--request-id",
            str(uuid4()),
            line,
        )

    def route():
        r = broker.routes["reply_draft"]
        return {
            k: r[k] for k in ("provider", "model", "region", "effort", "gdpr-strict")
        } | {"policy_revision": broker.policy}

    with database(root, disposable=True) as (db, container):
        old = []
        db = deploy(
            cli,
            db,
            container,
            base,
            before_migrate=lambda: old.append(
                json.loads(install_old(home, container, base))
            ),
        )
        now = json.loads(sql(container, "SELECT to_jsonb(c) FROM pilot.model_calls c"))
        assert all(now[k] == v for k, v in old[0].items())
        latest = max(
            int(p.stem) for p in (ROOT / "src/prototype").glob("[0-9][0-9][0-9].sql")
        )
        assert sql(container, "SELECT version FROM pilot.installation") == str(latest)
        assert sql(container, "SELECT count(*) FROM pilot.contact_preferences") == "0"
        print("Passed 011 upgrade preserving all historical fields")
        if strict_trial:
            # Start with a mixed historical assignment and an ordinary review.
            def legacy_membership(mid):
                assert get(mid)["contexts"] == ["prints"]
                sql(
                    container,
                    f"""WITH shared AS (
                        UPDATE pilot.messages SET contexts=ARRAY['spare-bin','prints','sports']
                        WHERE id='{mid}' RETURNING thread_id,contexts
                    ) UPDATE pilot.threads t SET contexts=s.contexts
                      FROM shared s WHERE t.id=s.thread_id""",
                )

            with serve(cli, db, *options):
                broker.refresh()
                old_mail = add(1, "Mixed")
                assert scan() == 1
                assert not call("next_mail")
                assert analysis.step() == "mail"
                legacy_membership(old_mail)
                review(old_mail, "acknowledge", "spare-bin")
                assert get(old_mail)["reviewed_contexts"] == ["spare-bin"]
                linked = add(6, "Mixed")
                assert scan() == 1 and analysis.step() == "mail"
                legacy_membership(linked)
                old_task = review(linked, context="spare-bin")["issue"]
                assert get(linked)["issue"] == old_task
            path = root / "strict.toml"
            policy = POLICIES.read_text()
            for name in ("prints", "sports", "bestellungen"):
                policy = policy.replace(f"[{name}]", f"[{name}]\ngdpr-strict = true")
            path.write_text(policy)
            options[1] = path
            with (
                serve(cli, db, *options),
                patch("analysis.codex", side_effect=AssertionError("unexpected Codex")),
            ):
                assert read(cli, "capabilities")["requires"] == "gdpr-strict"
                assert status()["contexts"]["prints"]["gdpr-strict"]
                assert not get(old_mail)["reviewed_contexts"]
                assert get(old_mail)["excluded_contexts"] == ["spare-bin"]
                assert get(linked)["contexts"] == ["prints", "sports"]
                assert not get(linked).get("issue")
                assert not call("next_draft", strict_allowed=["reply_draft"])
                assert not call("flags")
                assert (
                    sql(
                        container,
                        "SELECT count(*) FROM pilot.instructions WHERE issue_id IS NOT NULL AND consumed_at IS NULL",
                    )
                    == "0"
                )
                first = add(2, "Mixed")
                other = add(3, "Ordinary")
                assert scan() == 2
                before = len(lab.calls)
                lab.start(
                    "\n".join(
                        line
                        for line in lab.policy.splitlines()
                        if not line.startswith("gdpr_strict =")
                    )
                )
                broker.refresh()
                assert not analysis.step() and len(lab.calls) == before
                assert status()["unrouted"] == 2 and not call("next_mail")
                lab.start()
                broker.refresh()
                assert analysis.step() == "mail"
                for mid, expected in (
                    (first, ["prints"]),
                    (old_mail, ["prints", "sports"]),
                ):
                    assert get(mid)["contexts"] == expected
                    assert get(mid)["excluded_contexts"] == ["spare-bin"]
                    assert get(mid)["triage_contexts"] == expected
                assert get(other)["contexts"] == ["spare-bin"]
                child = add(4, "Reply", first)
                assert scan() == 1
                assert get(child)["contexts"] == get(first)["contexts"]
                assert get(child)["excluded_contexts"] == ["spare-bin"]
                assert not call("next_mail")
                (job,) = call("next_mail", strict_allowed=["mail_summary"])
                assert job["gdpr-strict"] and job["id"] == child
                # Forged context, omitted flag or ineligible route never permits a start.
                for fields in (
                    {},
                    {"route": route()},
                    {"gdpr-strict": True},
                    {"route": route() | {"gdpr-strict": False}, "gdpr-strict": True},
                ):
                    try:
                        call(
                            "usage_start",
                            id=str(uuid4()),
                            activity="mail_summary",
                            context="spare-bin",
                            items=1,
                            **fields,
                            targets=[{"identity": child, "revision": job["revision"]}],
                        )
                    except ValueError:
                        continue
                    raise AssertionError("strict target accepted on an ordinary route")
                assert analysis.step() == "mail"
                assert not call("next_threads")
                assert analysis.step() == "thread"
                review(first)
                assert not call("next_draft")
                assert analysis.draft() and draft(first)["reply"]["state"] == "ready"
                assert not call("next_tasks", original_sources=True)
                assert analysis.step(tasks_only=True) == "task"
                read(cli, "session-project", "--context", "prints", "Heating")
                assert not call("next_tasks") and analysis.step() == "task"
                review(other, "add-context prints", "spare-bin")
                assert get(other)["contexts"] == ["prints"]
                flags = call("flags")
                assert any(f["id"] == other and not f["seen"] for f in flags)
                review(other, "add-context spare-bin")
                assert get(other)["excluded_contexts"] == ["spare-bin"]
                assert call("flags") == flags
                review(other, "add-context sports")
                assert get(other)["contexts"] == ["prints", "sports"]
                add(5, "Order DE-451")
                assert scan() == 1 and analysis.step() == "mail"
                assert not call("next_mail") and analysis.step() == "mail"
                routes = [
                    r
                    for r in read(cli, "usage")["routes"]
                    if r["provider"] == "mistral"
                ]
                assert all(
                    r["gdpr-strict"] and r["outcome"] == "completed" for r in routes
                ), routes
                assert {r["activity"] for r in routes} == set(ACTIVITIES)
                print(
                    "Passed strict preassignment, policy reload, exclusions, thread inheritance, manual changes, forged starts and seven strict activities"
                )
            # Run the actual state service across restarts. Only this test
            # installation gets a simulated missing receipt.
            attempts = len(lab.calls)
            count = int(
                sql(
                    container,
                    "SELECT count(*) FROM pilot.model_calls WHERE provider='mistral'",
                )
            )
            total = int(
                sql(
                    container,
                    "SELECT sum(estimated_cost_nanos) FROM pilot.model_calls WHERE provider='mistral'",
                )
            )
            assert count > 0 and total > 0
            call_id = sql(
                container,
                "SELECT id FROM pilot.model_calls WHERE provider='mistral' ORDER BY started_at LIMIT 1",
            )

            def allowance(
                expected,
                *,
                calls=count + 1,
                daily=total + 1,
                reserve=1,
                ack=(),
                disabled=False,
            ):
                route = dict(
                    calls=calls,
                    daily_nanos=daily,
                    reserve_nanos=reserve,
                    revision=broker.policy,
                    acknowledged=ack,
                )
                gates = {} if disabled else {"broker": route}
                with (
                    patch.dict(
                        os.environ,
                        MRASSISTANT_CHECK_DISPATCH="1",
                        MRASSISTANT_DISPATCH_LIMITS=json.dumps(gates),
                    ),
                    serve(cli, db, *options),
                ):
                    assert call("inference_allowance") == expected
                    broker.refresh()
                    assert bool(broker.allowed()) == (expected is None)
                    if expected:
                        assert set(broker.blocked.values()) == {expected}, (
                            broker.blocked
                        )

            allowance(None)
            allowance("budget", calls=count)
            allowance("budget", daily=total)
            allowance("paused", disabled=True)
            sql(
                container,
                f"UPDATE pilot.model_calls SET price_revision=NULL,estimated_cost_nanos=NULL WHERE id='{call_id}'",
            )
            allowance("receipt_pending")
            allowance("receipt_pending", ack=[str(uuid4())])
            allowance(None, ack=[call_id])
            allowance("budget", calls=count, ack=[call_id])
            assert len(lab.calls) == attempts
            assert (
                sql(
                    container,
                    f"SELECT price_revision IS NULL FROM pilot.model_calls WHERE id='{call_id}'",
                )
                == "t"
            )
            print(
                "Passed persisted call and cost gates, pause and explicit per-receipt reconciliation"
            )
            source.shutdown()
            source.server_close()
            return
        with (
            serve(cli, db, *options),
            patch(
                "analysis.codex", side_effect=AssertionError("unexpected Codex")
            ) as codex,
        ):
            root_id = add(1)
            add(2, "Order DE-451")
            assert scan() == 2
            broker.refresh()
            assert set(broker.allowed()) == set(ACTIVITIES)
            assert analysis.step() == "mail"
            assert (
                len(lab.calls) == 1
                and len(json.loads(lab.calls[0]["messages"][1]["content"])["records"])
                == 2
            )
            assert not read(cli, "list")["todos"]
            assert analysis.step() == "mail" and status()["order_analyses"] == 1
            key = review(root_id)["issue"]
            assert analysis.draft() and draft(root_id)["reply"]["state"] == "ready"
            assert "me@signup.test" not in str(lab.calls[-1])
            assert not status()["sender_online"]
            assert analysis.step(tasks_only=True) == "task"
            note_call = lab.calls[-1]
            (submitted,) = json.loads(note_call["messages"][1]["content"])["records"]
            assert "summary" not in submitted and "Freitag passt." not in str(submitted)
            assert "PRIVATE_CANARY Freitag?" in submitted["messages"][0]["body"]
            assert submitted["messages"][0]["notes"] == [0]
            assert submitted["notes"] == [{"note": "Bitte Freitag bestätigen"}]
            assert not analysis.step(tasks_only=True)
            child = add(3, "Re: Heating", root_id)
            assert scan() == 1 and get(child)["issue"] == key
            assert not get(child)["triage_contexts"]
            assert analysis.step() == "mail" and analysis.step() == "thread"
            assert get(child)["thread_summaries"]
            read(cli, "session-project", "--context", "prints", "Heating")
            assert analysis.step() == "task"
            read(cli, "update", "--context", "prints")
            assert not analysis.step()
            assert read(cli, "list")["todos"][0]["summary"] == "Confirm Friday"
            usage = read(cli, "usage")
            assert {
                g["activity"] for g in usage["groups"] if g["provider"] == "mistral"
            } == set(ACTIVITIES), usage
            assert usage["totals"]["total_tokens"] == 138 + 129 * 7
            assert usage["totals"]["priced"] == 7
            assert all(
                r["gdpr-strict"] == (r["activity"] == "mail_classify")
                for r in usage["routes"]
                if r["provider"] == "mistral"
            )
            assert (
                usage["totals"]["estimated_cost_nanos"]
                == 7 * (56 * 700 + 64 * 70 + 9 * 2100) * 11 // 10
            )
            assert status()["inference"]["last_success"]
            assert (
                sql(
                    container,
                    "SELECT count(*) FROM pilot.model_calls WHERE provider='mistral' AND region='eu'",
                )
                == "7"
            )
            assert all("HIDDEN_QUOTE" not in str(c) for c in lab.calls if c is not note_call)
            for value in (
                "sentinel",
                root_id,
                key,
                "fingerprint",
                "digest",
                "test3@demo.test",
            ):
                assert value not in str(lab.calls), value
            print("Passed all seven activities, usage and isolated envelope")
            assert len(lab.calls) == 7
            pause.touch()
            broker.refresh()
            other = add(4)
            assert scan() == 1 and not analysis.step()
            pause.unlink()
            lab.start(
                lab.policy.replace(
                    "[applications.mrassistant.activities.mail_classify]",
                    "[applications.mrassistant.activities.mail_classify]\ndisabled=true",
                )
            )
            broker.refresh()
            assert status()["inference"]["blocked"] == {"mail_classify": "denied"}
            assert not analysis.step() and status()["pending_analysis"] == 1
            add(5, "Re: Heating", root_id)
            assert scan() == 1 and analysis.step() == "mail"
            assert status()["pending_analysis"] == 1
            lab.stop()
            broker.refresh()
            assert not analysis.step() and not broker.allowed()
            assert "PRIVATE_CANARY" in read(cli, "list", "--read", child)["body"]
            lab.start()
            broker.refresh()
            assert analysis.step() == "mail" and status()["pending_analysis"] == 0
            assert analysis.step() == "thread"
            print("Passed pause, single-route denial, offline reader and recovery")
            before = len(lab.calls)
            lost = {"usage_start": 0, "usage_finish": 0}

            def lose_ack(op, **args):
                value = call(op, **args)
                if op in lost and not lost[op]:
                    lost[op] += 1
                    raise OSError("after commit")
                return value

            broker.call = lose_ack
            add(6)
            assert scan() == 1 and analysis.step() == "mail"
            assert len(lab.calls) == before + 1 and all(lost.values())
            assert read(cli, "usage")["totals"]["incomplete"] == 0
            broker.call = call
            print("Passed lost start and finish acknowledgements with one dispatch")

            review(other)
            lab.answer = lambda _: (429, "provider secret")
            assert analysis.draft() and draft(other)["reply"]["state"] == "pending"
            assert not call("next_draft")
            assert (
                int(
                    sql(
                        container,
                        "SELECT extract(epoch from retry_at-now())::int FROM pilot.drafts WHERE state='pending'",
                    )
                )
                >= 40
            )
            lab.answer = fake
            broker = Broker(call, lab.url, lab.key, lab.ca)
            broker.refresh()
            analysis.broker = broker
            sql(container, "UPDATE pilot.drafts SET retry_at=now()")
            arrived, release = threading.Event(), threading.Event()

            def hang(body):
                arrived.set()
                release.wait(5)
                return fake(body)

            lab.answer = hang
            with ThreadPoolExecutor(1) as pool:
                future = pool.submit(analysis.draft)
                assert arrived.wait(3)
                lab.stop(interrupt=True)
                release.set()
                assert future.result()
            assert draft(other)["reply"]["state"] == "failed"
            assert read(cli, "usage")["totals"]["unknown"] == 1
            lab.start()
            lab.answer = fake
            broker.refresh()
            assert not analysis.draft()
            row = draft(other)
            assert "result" in request(
                home,
                {
                    "op": "draft",
                    "request_id": str(uuid4()),
                    "id": row["reply"]["id"],
                    "revision": row["revision"],
                    "action": "retry",
                    "body": None,
                },
            )
            assert analysis.draft() and draft(other)["reply"]["state"] == "ready"
            print("Passed bounded throttle, interrupted HTTPS and explicit draft retry")

            # A change made after provider dispatch wins. No stale summary
            # or note consumption can slip through, even for valid JSON.
            while analysis.step():
                pass
            review(other, "message-note Confirm Sunday")
            arrived.clear()
            release.clear()
            lab.answer = hang
            with ThreadPoolExecutor(1) as pool:
                future = pool.submit(analysis.step)
                assert arrived.wait(3)
                task = call("next_tasks", original_sources=True)
                assert not task or task[0]["key"] != get(other)["issue"]
                review(other, "message-note Confirm Saturday")
                release.set()
                assert future.result() == "task"
            lab.answer = fake
            assert get(other)["note"] == "Confirm Saturday"
            assert (
                sql(
                    container,
                    f"SELECT count(*) FROM pilot.instructions WHERE message_id='{other}' AND consumed_at IS NULL",
                )
                == "1"
            )
            print("Passed edit during generation with unconsumed instructions")

            review(other, "message-note Create subtasks and a checklist")
            assert analysis.step(tasks_only=True) == "task"
            task = next(t for t in read(cli, "list")["todos"] if t["key"] == get(other)["issue"])
            assert [v["text"] for v in task["checklist"]] == ["Collect keys", "Check heating"]
            children = [t for t in read(cli, "list")["todos"] if t["parent"] == task["key"]]
            assert [t["title"] for t in children] == ["Arrange access"]
            assert children[0]["project"] == task["project"] == "Heating"
            assert not analysis.step(tasks_only=True)
            print("Passed immediate original-source broker update and explicit append-only steps")

            # Simulate the worker exiting between dispatch and receipt. After
            # lease expiry no process can re-lease this draft by accident.
            third = "test6@demo.test"
            review(third)
            lease = call("next_draft")
            attempt = str(uuid4())
            start = {
                "id": attempt,
                "items": 1,
                "context": "prints",
                "activity": "reply_draft",
                "route": route(),
                "targets": [{"identity": lease["id"], "revision": lease["revision"]}],
            }
            assert call("usage_start", **start)
            for op, fields in [
                ("usage_start", dict(start, id=str(uuid4()))),
                ("usage_start", dict(start, route=dict(route(), region="us"))),
                (
                    "usage_finish",
                    {
                        "id": attempt,
                        "ok": True,
                        "model": "wrong",
                        "usage": None,
                        "route": route(),
                        "outcome": "completed",
                    },
                ),
                (
                    "usage_finish",
                    {"id": attempt, "ok": True, "model": "historic", "usage": None},
                ),
            ]:
                try:
                    call(op, **fields)
                    raise AssertionError("altered receipt accepted")
                except ValueError:
                    pass
            sql(
                container,
                "UPDATE pilot.drafts SET lease_until=now()-interval '1 second' WHERE generation_attempt IS NOT NULL",
            )
            assert not call("next_draft")
            assert not call(
                "draft_result", id=lease["id"], revision=lease["revision"], result=None
            )
            codex.assert_not_called()
        with serve(cli, db, *options):
            assert draft(third)["reply"]["state"] == "failed" and not call("next_draft")
            assert read(cli, "usage")["totals"]["incomplete"] == 1
            assert (
                sql(
                    container,
                    "SELECT count(*) FROM pilot.drafts WHERE state IN ('sending','queued','sent')",
                )
                == "0"
            )
            print("Passed restart with expired metered lease and no submission")
            while analysis.step():
                pass

            # A malformed batch is billable. Its good neighbour can
            # recover independently and the recurring failure is bounded.
            add(7)
            add(8)
            assert scan() == 2

            def invalid(body):
                return 200, completion(body, {"results": []})

            lab.answer = invalid
            before = len(lab.calls)
            assert analysis.step() == "delayed"
            assert not call("next_mail", strict_allowed=list(ACTIVITIES))
            assert read(cli, "usage")["totals"]["invalid_output"] == 1
            reschedule = "UPDATE pilot.sources SET retry_at=now() WHERE failure='invalid_output' AND retry_at<'infinity'"
            sql(container, reschedule)
            assert len(call("next_mail", strict_allowed=list(ACTIVITIES))) == 1
            lab.answer = fake
            assert analysis.step() == "mail"
            lab.answer = invalid
            for _ in range(2):
                assert analysis.step() == "delayed"
                sql(container, reschedule)
            assert not call("next_mail", strict_allowed=list(ACTIVITIES))
            assert len(lab.calls) == before + 4
            assert status()["inference"]["held_mail"] == 1
            assert status()["pending_analysis"] == 1
            lab.answer = fake
            print(
                "Passed per-record isolation and bounded regeneration after a malformed batch"
            )

            # A provider limit below the advertised service byte limit
            # must not put every record in a batch on permanent hold.
            add(9)
            add(10)
            assert scan() == 2
            before = len(lab.calls)
            rejected = read(cli, "usage")["totals"]["rejected"]
            lab.answer = lambda _: (413, "provider secret")
            assert analysis.step() == "delayed"
            assert (
                sql(
                    container,
                    "SELECT count(*) FROM pilot.sources WHERE failure='split' AND attempts=0",
                )
                == "2"
            )
            sql(
                container,
                "UPDATE pilot.sources SET retry_at=now() WHERE failure='split'",
            )
            assert len(call("next_mail", strict_allowed=list(ACTIVITIES))) == 1
            assert analysis.step() == "delayed"
            assert len(call("next_mail", strict_allowed=list(ACTIVITIES))) == 1
            lab.answer = fake
            assert analysis.step() == "mail" and not call(
                "next_mail", strict_allowed=list(ACTIVITIES)
            )
            assert [
                len(json.loads(b["messages"][1]["content"])["records"])
                for b in lab.calls[before:]
            ] == [2, 1, 1]
            assert status()["inference"]["held_mail"] == 2
            assert read(cli, "usage")["totals"]["rejected"] == rejected + 2
            print("Passed per-item recovery and usage after upstream size rejection")

            call("check", component="model", ok=False)
            call("check", component="task", ok=False)
            call("check", component="inference", ok=False)
            call("inference_status", mode="off", blocked={})
            assert status()["inference"]["mode"] == "off" and not status()["problems"]
            broker.refresh()
            sql(
                container,
                "UPDATE pilot.live SET inference_checked=now()-interval '2 minutes'",
            )
            assert status()["inference"]["stale"]
            broker.refresh()
            assert not status()["inference"]["stale"]
            print("Passed off-mode status and overdue capability checks")

            # Run the actual daemon with no Codex home. Its only executable
            # named codex is a test sentinel and must never be reached.
            add(11)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            for item in call("config"):
                directory = mailroot / "contexts" / item["name"]
                directory.mkdir(exist_ok=True, parents=True)
                (directory / "description").write_text("Synthetic example")
            sentinel = fake_bin / "unexpected-codex"
            (fake_bin / "codex").write_text(
                '#!/bin/sh\ntouch "' + str(sentinel) + '"\nexit 1\n'
            )
            (fake_bin / "codex").chmod(0o700)
            source.shutdown()
            source.server_close()
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-IBu",
                    ROOT / "examples/pilot/worker.py",
                    "--root",
                    mailroot,
                    "--adapter",
                    adapter,
                    "--inference",
                    "broker",
                    "--broker-url",
                    lab.url,
                    "--broker-token",
                    lab.key,
                    "--broker-ca",
                    lab.ca,
                    "--model-interval",
                    "1",
                ],
                env={
                    "PATH": str(fake_bin) + os.pathsep + os.environ["PATH"],
                    "HOME": str(fake_bin),
                    "LANG": "C.UTF-8",
                },
            )
            try:
                wait_for(
                    lambda: json.dumps(read(cli, "list")["messages"]),
                    "test11@demo.test",
                )
                assert (
                    not sentinel.exists() and status()["inference"]["mode"] == "broker"
                )
                assert not status()["problems"]
            finally:
                proc.terminate()
                proc.wait(timeout=10)
            assert proc.returncode == 0
            print("Passed daemon execution without Codex")
            before = len(lab.calls)
            check_thread_backlog(container, call, analysis, broker, status)
            assert len(lab.calls) == before + 2


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("binary", type=Path)
    parser.add_argument("--broker", type=Path, required=True)
    parser.add_argument("--deployment-base", type=Path)
    args = parser.parse_args()
    with (
        tempfile.TemporaryDirectory() as tmp,
        tempfile.TemporaryDirectory() as tls,
        Lab(Path(tls), args.broker) as lab,
    ):
        rehearse(Path(tmp), args.binary.resolve(), args.deployment_base, lab)
        with tempfile.TemporaryDirectory() as strict_root:
            rehearse(
                Path(strict_root),
                args.binary.resolve(),
                args.deployment_base,
                lab,
                strict_trial=True,
            )
