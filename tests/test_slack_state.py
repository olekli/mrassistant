#!/usr/bin/env python3
"""Exercise the real live state socket with synthetic Slack and an empty mail source."""

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

from prototype_drafts import request
from prototype_live import POLICIES, Adapter, Analysis, Server, database, run, serve, sql


def post(n, text, own=False):
    return {
        "ts": f"1733834900.{n:06}",
        "text": text,
        "own": own,
        "user_id": "U1" if own else "U2",
        "author": "Alex" if own else "Sam",
    }


def rehearsal(root, binary):
    home = root / "home"
    adapter = root / "worker"
    adapter.mkdir(mode=0o700)
    cli = [binary, "prototype", "--dir", home]
    feed = Adapter(adapter)
    team, channel = "T123", "C456"
    common = {"workspace_id": team, "workspace": "Office"}
    parent = post(1, "Have you booked the room?")
    root_ts = parent["ts"]
    mid = f"slack:{team}:{channel}:{root_ts}"

    def client(op, *, version=7, reject=False, **kwargs):
        response = request(home, dict(op=op, **kwargs), version=version)
        if reject:
            assert "error" in response, response
            return
        assert "result" in response, response
        return response["result"]

    def deliver(*posts, ts=root_ts, cid=channel):
        return feed(
            "slack_thread",
            **common,
            channel_id=cid,
            conversation="#workshop",
            thread_ts=ts,
            posts=posts,
        )

    def message():
        return next(m for m in client("list")["messages"] if m["id"] == mid)

    def review(line, *, reject=False, version=7):
        command = {
            "request_id": str(uuid4()),
            "message_id": mid,
            "context": "prints",
            "revision": message()["revision"],
            "line": line,
        }
        result = client("review", reject=reject, version=version, **command)
        if not reject:
            assert result == client("review", **command)
        return result

    def subscriptions(*names):
        settings = client("get_settings")
        config = settings["config"].splitlines()
        for i, line in enumerate(config):
            if line.startswith("[contexts."):
                context = line[10:-1]
            if line.startswith("slack ="):
                config[i] = f'slack = ["{channel}"]' if context in names else "slack = []"
        client("save_settings", revision=settings["revision"], config="\n".join(config))

    mailbox = Mock()
    mailbox.matches.return_value = []
    with database(root, disposable=True) as (db, container), Server(adapter, mailbox) as server:
        server.start()
        run(cli, "migrate", env={**os.environ, **db})
        with serve(cli, db, "--live-policy", POLICIES, "--adapter-dir", adapter):
            feed("seed_settings", descriptions={})
            feed("slack_catalog", **common, conversations=[{"id": channel, "label": "#workshop"}])
            assert not deliver(parent)
            subscriptions("prints")
            assert not deliver(parent, cid="C789")
            assert deliver(parent)
            before = client("changes")
            assert not deliver(parent) and client("changes") == before
            assert message()["triage_contexts"] == ["prints"]
            assert message()["slack"]["posts"][0]["text"] == parent["text"]
            own = post(2, "I did", True)
            assert deliver(own, ts=own["ts"])
            mine = next(m for m in client("list")["messages"] if m["id"] != mid)
            assert mine["seen"] and not mine["triage_contexts"]
            for version in (5, 6):
                assert not client("list", version=version)["messages"]
                review("acknowledge", reject=True, version=version)
            for action in ("ignore-sender", "ignore-similar", "wrong-context bestellungen"):
                review(action, reject=True)
            assert deliver(parent, own)
            assert message()["triage_contexts"] == ["prints"]
            assert client("archive", offset=0, query="booked")["page"]["ids"] == [mid]
            assert client("archive", offset=0, query="#workshop")["page"]["total"] == 2

            subscriptions()
            assert not message()["triage_contexts"]
            subscriptions("prints", "sports")
            assert set(message()["triage_contexts"]) == {"prints", "sports"}
            review("acknowledge")
            assert message()["triage_contexts"] == ["sports"]
            subscriptions("prints")
            assert not message()["triage_contexts"]
            previous = message()["revision"]
            assert deliver(post(1, "Edited root"), own)
            assert not message()["triage_contexts"] and message()["revision"] > previous
            client("slack_posts", id=mid, revision=previous, reject=True)
            inquiry = post(3, "More details " + "x" * 6000)
            assert deliver(parent, own, inquiry)
            assert message()["triage_contexts"] == ["prints"]
            assert message()["slack"]["posts"] == []
            assert (
                client("slack_posts", id=mid, revision=message()["revision"])[2]["text"]
                == inquiry["text"]
            )

            result = review("needs-reply Please confirm")
            assert result["created"] and "draft" not in result and result["note_pending"]
            assert client("list")["todos"][0]["notes"] == ["Please confirm"]
            assert not feed("next_tasks")  # Older workers cannot resolve original sources.
            (job,) = feed("next_tasks", original_sources=True)
            assert job["notes"][0]["note"] == "Please confirm"
            assert job["messages"][0]["posts"][1]["own"]
            original_task = client("list")["todos"]
            for kind in ("subtasks", "checklist"):
                forged = dict(key=job["key"], digest=job["digest"], summary="Forged")
                forged[kind] = ["Unrequested step"]
                try:
                    feed("task", result=forged)
                except ValueError:
                    pass
                else:
                    raise AssertionError(f"Accepted unsolicited {kind}")
                assert client("list")["todos"] == original_task
            assert deliver(parent, own, inquiry, post(4, "New reply"))
            linked = message()
            assert linked["issue"] == result["issue"] and not linked["triage_contexts"]
            assert not feed("task", result=dict(key=job["key"], digest=job["digest"], summary="Stale"))
            review("message-note Create subtasks and a checklist")

            def model(prompt, batch, schema):
                (record,) = batch["records"]
                (source,) = record["messages"]
                assert source["source"] == "slack" and source["notes"] == [0]
                assert "Have you booked" in source["body"] and "New reply" in source["body"]
                assert "Please confirm" not in str(batch) and team not in str(batch)
                assert {"checklist", "subtasks"} <= schema["properties"].keys()
                return [dict(index=0, summary="Arrange meeting", priority=None,
                             scheduled=None, deadline=None, project=None,
                             subtasks=["Reserve room", "Reserve room"],
                             checklist=["Verify dates", "Call Sam"])]

            analysis = Analysis(mailbox, feed, {}, model)
            assert analysis.step(tasks_only=True) == "task"
            assert not analysis.step(tasks_only=True)
            task, child = client("list")["todos"]
            assert not task["notes"] and task["summary"] == "Arrange meeting"
            assert [item["text"] for item in task["checklist"]] == ["Verify dates", "Call Sam"]
            assert child["parent"] == task["key"] and child["title"] == "Reserve room"
            assert sql(container, "SELECT bool_and(external_origin) FROM pilot.issues") == "t"
            assert message()["note"] == "Create subtasks and a checklist"

            def edit(line):
                client("edit", key=task["key"], request_id=str(uuid4()), line=line,
                       revision=client("list")["todos"][0]["revision"])

            edit("check 1")
            edit("note Checklist: verify dates, print tickets")
            (job,) = feed("next_tasks", allowed=["task_update"], original_sources=True)
            assert job["allow_checklist"] and not job["allow_subtasks"]
            assert job["existing_checklist"] == ["Verify dates", "Call Sam"]
            update = dict(key=task["key"], digest=job["digest"], summary="Arrange meeting",
                          checklist=["verify  DATES", "Print tickets"])
            assert feed("task", result=update)
            assert not feed("task", result=update)
            assert client("list")["todos"][0]["checklist"] == [
                {"text": "Verify dates", "done": True},
                {"text": "Call Sam", "done": False},
                {"text": "Print tickets", "done": False},
            ]
            client("update", context="prints")
            assert not feed("next_threads") and not feed("next_tasks", original_sources=True)
            assert not feed("flags")
            for table in ("sources", "drafts", "flag_queue", "outbox", "model_calls"):
                assert sql(container, f"SELECT count(*) FROM pilot.{table}") == "0"

            revision = message()["revision"]
            review("message-note Do not create a checklist")
            (job,) = feed("next_tasks", original_sources=True)
            assert not job["allow_checklist"] and not job["allow_subtasks"]
            assert deliver()
            assert not feed("next_tasks", original_sources=True)
            assert not feed("task", result=dict(key=job["key"], digest=job["digest"], summary="Deleted"))
            client("slack_posts", id=mid, revision=revision, reject=True)
            assert mid not in client("list")["page"]["ids"]
            assert not client("archive", offset=0, query="New reply")["page"]["ids"]
            assert client("list")["todos"][0]["key"] == result["issue"]
            mailbox.read.assert_not_called()
        server.shutdown()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="mra-slack-", dir="/tmp") as name:
        rehearsal(Path(name), Path(sys.argv[1]).resolve())
    print("Passed live Slack ingestion, projection, review, task links, search and isolation")
