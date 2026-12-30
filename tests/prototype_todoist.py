#!/usr/bin/env python3
"""Exercise the production state/adapter boundary with disposable PostgreSQL.

There is no network transport here. The fake only replaces the adapter's last
HTTP call. Operator commands and edits go through the packaged binary.
"""

import argparse
import hashlib
import json
import socketserver
import tempfile
import threading
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from pathlib import Path
from urllib.error import HTTPError

from prototype_live import database, deploy, serve

from prototype import read, run, sql

# prototype_live adds examples/pilot to the import path.
# isort: split
from todoist import Handler, Transport


class Fake:
    def __init__(self):
        self.rows = {k: {} for k in ("projects", "items", "sections")}
        self.log = []
        self.receipts = {}
        self.calls = []
        self.fail = {}
        self.drop = False
        self.limit = 0
        self.invalid = False
        self.projects = 300
        self.deadlines = True
        self.held = None
        self.errors = []
        self.partial = {}
        self.add(
            "projects", "outside", name="Foreign", workspace_id="team", role="CREATOR"
        )
        self.add("projects", "inbox", name="Inbox", inbox_project=True)
        self.add("items", "secret", content="secret title", project_id="outside")
        self.add("items", "private", content="Not a local task", project_id="inbox")

    def add(self, kind, key, **data):
        defaults = {"id": key, "is_deleted": False}
        if kind == "projects":
            defaults.update(
                creator_uid="101",
                role="CREATOR",
                public_access=False,
                is_shared=False,
                access={"visibility": "restricted"},
                parent_id=None,
                is_archived=False,
            )
        elif kind == "sections":
            defaults.update(is_archived=False)
        else:
            defaults.update(
                parent_id=None,
                section_id=None,
                description="",
                due=None,
                deadline=None,
                priority=1,
                checked=False,
            )
        self.rows[kind][key] = defaults
        self.change(kind, key, **data)
        return key

    def change(self, kind, key, **data):
        self.rows[kind][key].update(data)
        self.log.append((kind, key))

    def item(self, key):
        return self.rows["items"][key]

    def close(self, key, done=True):
        self.change("items", key, checked=done)
        if done:
            for child, row in self.rows["items"].items():
                if row["parent_id"] == key:
                    self.close(child)
        else:
            parent = self.item(key)["parent_id"]
            if parent:
                self.close(parent, False)

    def perform(self, command):
        key = command["uuid"]
        if key in self.receipts:
            old, id_ = self.receipts[key]
            assert command == old, "modified retry"
            return id_
        op = command["type"]
        kind = op.partition("_")[0] + "s"
        args = dict(command["args"])
        assert "secret" not in json.dumps(command)
        assert not {"outside", "inbox", "private"}.intersection(
            str(v) for v in args.values()
        )
        if op.endswith("_add"):
            id_ = kind + str(len(self.rows[kind]) + 1)
            assert command["temp_id"] == key
            if args.get("parent_id"):
                args["section_id"] = self.item(args["parent_id"])["section_id"]
            self.add(kind, id_, **args)
        else:
            id_ = None
            i = args.pop("id")
            if op.endswith("_update"):
                self.change(kind, i, **args)
            elif op == "item_move":
                assert len(args) == 1
                parent = args.get("parent_id")
                section = (
                    self.item(parent)["section_id"]
                    if parent
                    else args.get("section_id")
                )
                self.change(kind, i, parent_id=parent, section_id=section)
                for child, row in self.rows["items"].items():
                    if row["parent_id"] == i:
                        self.change(kind, child, section_id=section)
            else:
                assert op in ("item_complete", "item_uncomplete"), op
                self.close(i, op == "item_complete")
        self.receipts[key] = deepcopy(command), id_
        return id_

    def __call__(self, token, body):
        self.calls.append(deepcopy(body))
        if self.limit:
            delay, self.limit = self.limit, 0
            raise HTTPError(
                "https://example.test", 429, "", {"Retry-After": str(delay)}, None
            )
        if self.invalid:
            self.invalid = False
            raise HTTPError("https://example.test", 400, "", {}, None)
        try:
            assert token == "fixture"
            if "commands" in body:
                if self.held:
                    waiting, release = self.held
                    waiting.set()
                    assert release.wait(12)
                statuses, mappings = {}, {}
                assert 1 <= len(body["commands"]) <= 100
                for c in body["commands"]:
                    if failure := self.fail.get(
                        c["args"].get("id") or c["args"].get("name")
                    ):
                        statuses[c["uuid"]] = failure
                        continue
                    remote = self.perform(c)
                    if remote:
                        mappings[c["uuid"]] = remote
                    statuses[c["uuid"]] = "ok"
                if self.drop:
                    self.drop = False
                    return {}
                return {"sync_status": statuses, "temp_id_mapping": mappings}
            full = body["sync_token"] == "*"
            offset = 0 if full else int(body["sync_token"])
            result = {"full_sync": full, "sync_token": str(len(self.log))}
            if full:
                result["user"] = {"id": "101"}
                result["user_plan_limits"] = {
                    "current": {
                        "max_projects": self.projects,
                        "max_sections": 20,
                        "max_tasks": 300,
                        "deadlines": self.deadlines,
                    }
                }
            for kind, objects in self.rows.items():
                changed = {key for table, key in self.log[offset:] if table == kind}
                result[kind] = [
                    deepcopy(self.partial.get(k, row))
                    for k, row in objects.items()
                    if k in changed
                    and (not full or not (row["is_deleted"] or row.get("checked")))
                ]
            return result
        except Exception as e:
            self.errors.append(e)
            raise


@contextmanager
def installation(
    root,
    binary,
    base,
    policy="[home]\nfallback=true\n[work]\ngdpr-strict=true\n",
    background=False,
):
    home = root / "home"
    adapter = root / "adapter"
    adapter.mkdir(mode=0o700)
    pipeline = root / "mirror.sock"
    policies = root / "policy.toml"
    policies.write_text(policy)
    cli = [binary, "prototype", "--dir", home]
    with database(root, disposable=True) as (db, container):
        env = deploy(cli, db, container, base)
        options = ["--live-policy", policies, "--adapter-dir", adapter]
        if background:
            options.extend(["--todoist-socket", pipeline])
        with serve(cli, env, *options):
            yield Trial(cli, env, container, pipeline)


class Trial:
    def __init__(self, cli, env, container, pipeline):
        self.cli, self.env, self.container, self.pipeline = (
            cli,
            env,
            container,
            pipeline,
        )

    def op(self, *args, ok=True):
        return (read if ok else run)(
            self.cli,
            "todoist",
            "--socket",
            self.pipeline,
            *args,
            env=self.env,
            ok=ok,
            timeout=45,
        )

    def once(self, ok=True):
        return self.op("once", ok=ok)

    def query(self, text):
        return sql(self.container, text)

    def tasks(self):
        return {t["key"]: t for t in read(self.cli, "list")["todos"]}

    def task(self, key):
        return self.tasks()[key]

    def edit(self, key, line, ok=True):
        revision = 0 if line.startswith("new-task ") else self.task(key)["revision"]
        result = (read if ok else run)(
            self.cli, "edit", key, "--revision", str(revision), line, ok=ok
        )
        return result["issue"] if ok else result

    def project(self, name, context="home"):
        return read(self.cli, "session-project", "--context", context, name)

    def remote(self, key):
        return self.task(key)["remote_id"]

    def review(self, key, choice):
        rid = self.task(key)["sync_reviews"][0]["id"]
        self.edit(key, "resolve-sync " + rid + " " + choice)

    def skip_delay(self):
        self.query("UPDATE pilot.todoist_account SET retry_after=NULL")

    @contextmanager
    def adapter(self, provider):
        with socketserver.UnixStreamServer(str(self.pipeline), Handler) as server:
            self.socket_server = server
            server.transport = Transport("fixture", "101", provider)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield server
                assert not provider.errors, provider.errors
            finally:
                server.shutdown()
                thread.join(3)
                self.pipeline.unlink()

    def settle(self, steps=6):
        for _ in range(steps):
            status = self.once()
            if status["submitted"] == 0:
                return
        raise AssertionError(self.op("status"))


def digest(tasks, root):
    keys = {root}
    for _ in tasks:
        keys.update(k for k, t in tasks.items() if t.get("parent") in keys)
    rows = sorted((k, tasks[k]["revision"]) for k in keys)
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


def hierarchy(t):
    p = t.edit("home", "new-task Parent")
    c = t.edit(p, "subtask Child")
    g = t.edit(c, "subtask Grandchild")
    s = t.edit(p, "subtask Sibling")
    assert "3 open subtasks" in t.edit(p, "done", False)
    first = digest(t.tasks(), p)
    t.edit(g, "note Operator only")
    assert "changed" in t.edit(p, "done-tree " + first, False)
    t.edit(p, "done-tree " + digest(t.tasks(), p))
    assert all(x["completed"] for x in t.tasks().values())
    assert "Reopen" in t.edit(p, "subtask New", False)
    other = t.edit("home", "new-task Independent")
    assert "Reopen" in t.edit(other, "parent " + p, False)
    t.edit(g, "reopen")
    assert [t.task(x)["completed"] for x in (p, c, g, s)] == [False, False, False, True]
    t.edit(g, "done")
    assert not t.task(c)["completed"]
    t.edit(g, "reopen")
    t.edit(other, "done")
    print(
        "Passed three levels, stale and blocked completion, sibling and reparent guards"
    )
    return p, c, g


def workflows(t, fake):
    p, c, g = hierarchy(t)
    t.project("Home improvement")
    t.project("Home improvement", "work")
    t.edit(p, "project Home improvement")
    t.edit(p, "deadline 2027-01-15")
    t.edit(p, "item Never export this")
    other = t.edit("work", "new-task Separate task")
    fake.projects = 1
    assert not t.op("preview")["ready"]
    fake.projects = 300
    # Renew the read-only preview after a plan change.
    t.query("UPDATE pilot.todoist_account SET cursor=NULL")
    report = t.op("preview")
    assert report["ready"] and report["projects_needed"] == 2
    assert sum(c["strict"] for c in report["contexts"]) == 1
    t.edit(p, "priority 3")
    assert "changed" in t.op("enable", report["approval"], ok=False)
    report = t.op("preview")
    t.op("enable", report["approval"])
    assert not fake.receipts
    fake.drop = True
    assert t.once()["uncertain"] == 2
    assert len(fake.receipts) == 2
    t.skip_delay()
    assert t.once()["accepted"] == 2
    assert len(fake.receipts) == 2
    t.settle(8)
    status = t.op("status")
    assert status["pending"] == status["held"] == 0, status
    assert status["projects"] == status["sections"] == 2 and status["items"] == 4, (
        status
    )
    assert "Never export" not in str(fake.calls) and "Operator only" not in str(
        fake.calls
    )
    assert "secret title" not in t.query("SELECT inventory FROM pilot.todoist_account")
    root, child, grand, work = map(t.remote, (p, c, g, other))
    assert fake.item(root)["priority"] == 2 and fake.item(root)["deadline"] == {
        "date": "2027-01-15"
    }
    assert fake.item(root)["section_id"]
    assert (
        fake.item(child)["parent_id"] == root and fake.item(grand)["parent_id"] == child
    )
    assert fake.item(work)["project_id"] != fake.item(root)["project_id"]
    assert t.once()["submitted"] == 0
    print(
        "Passed account preview, private projects, strict context, lost project receipt, sections and subtasks"
    )

    # Two manual edits to the same date pause only that field.
    t.edit(p, "deadline 2027-01-20")
    fake.change("items", root, deadline={"date": "2027-01-18"}, priority=4)
    t.edit(p, "schedule 2027-01-10T09:30 Europe/Berlin")
    assert t.once()["submitted"] == 1
    task = t.task(p)
    assert task["priority"] == 1 and task["deadline"] == "2027-01-20"
    (review,) = task["sync_reviews"]
    assert [review[k] for k in ("base", "remote", "local")] == [
        "2027-01-15",
        "2027-01-18",
        "2027-01-20",
    ]
    assert fake.item(root)["due"] == {
        "date": "2027-01-10T08:30:00Z",
        "timezone": "Europe/Berlin",
    }
    assert t.once()["submitted"] == 0 and t.task(p)["sync_reviews"] == [review]
    t.review(p, "local")
    fake.change("items", root, deadline={"date": "2027-01-21"})
    assert t.once()["submitted"] == 0
    assert t.task(p)["sync_reviews"][0]["id"] != review["id"]
    assert "changed" in t.edit(p, "resolve-sync " + review["id"] + " remote", False)
    t.review(p, "local")
    assert t.once()["submitted"] == 1
    assert fake.item(root)["deadline"] == {"date": "2027-01-20"}
    assert t.once()["submitted"] == 0 and not t.task(p).get("sync_reviews")
    t.edit(p, "deadline clear")
    fake.change("items", root, deadline={"date": "2027-01-28"})
    assert t.once()["submitted"] == 0
    t.review(p, "remote")
    assert t.once()["submitted"] == 0
    assert t.task(p)["deadline"] == "2027-01-28"
    print(
        "Passed per-field agreement, time zones, stale choices and both manual resolutions"
    )

    # A model edit loses to a phone edit on the same field.
    t.query(
        "UPDATE pilot.issues SET priority=2,deadline='2027-02-01' WHERE title='Separate task'"
    )
    fake.change("items", work, priority=4, content="Phone edit")
    assert t.once()["submitted"] == 1
    assert t.task(other)["priority"] == 1 and not t.task(other).get("sync_reviews")
    assert fake.item(work)["deadline"]["date"] == "2027-02-01"
    assert t.task(other)["title"] == "Phone edit"
    assert "priority" in t.query(
        "SELECT manual_fields FROM pilot.issues WHERE title='Phone edit'"
    )
    t.once()
    # A deadline explicitly chosen in a note has the same conflict
    # protection as a direct edit. Resolving to the phone pins that field.
    t.query(
        "UPDATE pilot.issues SET deadline='2027-02-03',instruction_fields=ARRAY['deadline'] WHERE title='Phone edit'"
    )
    fake.change("items", work, deadline={"date": "2027-02-04"})
    assert t.once()["submitted"] == 0
    assert t.task(other)["sync_reviews"][0]["field"] == "deadline"
    t.review(other, "remote")
    assert t.once()["submitted"] == 0
    assert t.task(other)["deadline"] == "2027-02-04"
    assert "deadline" in t.query(
        "SELECT manual_fields FROM pilot.issues WHERE title='Phone edit'"
    )
    fake.change("items", work, deadline=None)
    fake.change("items", root, due=None)
    assert t.once()["submitted"] == 0
    assert t.task(other)["deadline"] is None and t.task(p)["scheduled"] is None
    t.edit(other, "title New title")
    t.edit(other, "priority P2")
    t.edit(other, "priority P1")
    assert t.once()["submitted"] == 1
    assert fake.item(work)["content"] == other + " · New title"
    assert set(fake.calls[-1]["commands"][0]["args"]) == {"id", "content"}
    t.once()
    fake.partial[work] = {
        "id": work,
        "project_id": fake.item(work)["project_id"],
        "priority": 1,
    }
    fake.change("items", work, priority=1)
    assert t.once()["submitted"] == 0 and t.task(other)["priority"] == 4
    assert t.task(other)["title"] == "New title"
    fake.partial.clear()
    print(
        "Passed manual protection, independent changes, partial observations and clears"
    )

    # A phone completion in a fully confirmed hierarchy is intentional.
    fake.close(root)
    assert t.once()["submitted"] == 0
    assert all(t.task(x)["completed"] for x in (p, c, g))
    fake.close(grand, False)
    assert t.once()["submitted"] == 0
    assert not any(t.task(x)["completed"] for x in (p, c, g))
    t.edit(p, "done-tree " + digest(t.tasks(), p))
    fake.drop = True
    assert t.once()["uncertain"] == 1 and fake.item(grand)["checked"]
    t.edit(g, "reopen")
    t.skip_delay()
    t.settle()
    assert not any(fake.item(x)["checked"] for x in (root, child, grand))
    assert not any(t.task(x)["completed"] for x in (p, c, g))
    print("Passed native phone completion, reopening and lost subtree receipt")

    fresh = t.edit(p, "subtask Newly added")
    fake.close(root)
    assert t.once()["submitted"] == 0
    assert not t.task(p)["completed"] and t.remote(fresh) is None
    assert t.task(p)["sync_reviews"][0]["kind"] == "unseen"
    t.edit(fresh, "priority P1")
    assert "changed" in t.edit(
        p, "resolve-sync " + t.task(p)["sync_reviews"][0]["id"] + " complete", False
    )
    t.once()
    t.review(p, "open")
    t.settle()
    assert not fake.item(root)["checked"] and t.remote(fresh)
    assert t.task(c)["completed"] and t.task(g)["completed"]
    surprise = t.edit(fresh, "subtask Another child")
    fake.close(t.remote(fresh))
    assert t.once()["submitted"] == 0
    t.review(fresh, "complete")
    t.settle()
    assert t.task(fresh)["completed"] and t.task(surprise)["completed"]
    assert not t.task(p)["completed"]
    print("Passed both unseen-work choices and a stale tree")

    for action, command in (
        ("keep", "item Another private check"),
        ("reopen", "note New work"),
    ):
        t.edit(other, command)
        fake.close(work)
        assert t.once()["submitted"] == 0
        assert t.task(other)["completed"]
        assert t.task(other)["sync_reviews"][0]["kind"] == "new_work"
        t.review(other, action)
        t.settle()
        assert t.task(other)["completed"] == (action == "keep")
        assert not t.task(other).get("sync_reviews")
        if action == "keep":
            fake.close(work, False)
            t.once()
    assert t.task(other)["checklist"] and t.task(other)["note"] == "New work"
    print(
        "Passed completed-task clarification for new instructions and checklist items"
    )

    # An unmanaged open child makes a parent cascade unsafe. Never import
    # copies even if their visible task key matches exactly.
    before = set(t.tasks())
    project = fake.item(root)["project_id"]
    fake.add(
        "items",
        "unmanaged",
        project_id=project,
        content=p + " · Parent",
        parent_id=root,
    )
    t.edit(p, "done")
    assert t.once()["submitted"] == 0
    assert not fake.item(root)["checked"] and not fake.item("unmanaged")["checked"]
    assert "blocked" in t.task(p)["sync"]
    assert set(t.tasks()) == before
    fake.change("items", "unmanaged", parent_id=None)
    t.settle()
    assert fake.item(root)["checked"] and not fake.item("unmanaged")["checked"]
    t.edit(p, "reopen")
    t.settle()
    t.edit(p, "unproject")
    t.settle()
    assert (
        fake.item(root)["section_id"] is None and fake.item(child)["parent_id"] == root
    )
    t.edit(p, "project Home improvement")
    t.settle()
    section = fake.item(root)["section_id"]
    fake.change("items", root, section_id=None)
    fake.change("sections", section, name="Renamed on phone")
    t.settle()
    assert (
        fake.item(root)["section_id"] == section
        and fake.rows["sections"][section]["name"] == "Home improvement"
    )
    t.query("UPDATE pilot.projects SET name='Renovation' WHERE context='home'")
    t.settle()
    assert fake.rows["sections"][section]["name"] == "Renovation"
    assert t.task(p)["project"] == "Renovation"
    print("Passed ownership boundary, section rename, moves and drift repair")

    # All account pauses survive subsequent operator requests.
    fake.limit = 1201
    assert "rejected" in t.once(False)
    calls = len(fake.calls)
    assert "cooldown" in t.once(False) and calls == len(fake.calls)
    assert t.op("status")["problem"] == "rate limited"
    t.skip_delay()
    t.edit(p, "priority 2")
    t.edit(other, "priority 2")
    fake.fail[work] = {"http_code": 429, "error_extra": {"retry_after": 901}}
    mixed = t.once()
    assert mixed["accepted"] == 1 and mixed["cooldown_seconds"] == 901, mixed
    retry = next(c for c in fake.calls[-1]["commands"] if c["args"]["id"] == work)
    fake.fail.clear()
    t.skip_delay()
    assert t.once()["submitted"] == 1
    assert fake.calls[-1]["commands"] == [retry]
    t.once()
    fake.invalid = True
    t.once(False)
    t.skip_delay()
    assert t.once()["baseline"]
    assert t.task(p)["completed"] is False
    print("Passed partial 429, persistent account cooldown and read-only rebaseline")


def scale(t, fake):
    from concurrent.futures import ThreadPoolExecutor

    # Provision new contexts on the already activated account.
    activate = t.op("preview")
    t.op("enable", activate["approval"])
    t.settle()
    from prototype_drafts import request
    from worker import Adapter

    home = t.cli[-1]
    Adapter(home.parent / "adapter")(
        "seed_settings", descriptions={"home": "Home", "work": "Work"}
    )
    settings = request(home, {"op": "get_settings"}, version=7)["result"]
    config = settings["config"] + "".join(
        f'\n[contexts.room-{n}]\ndescription = "Room {n}"\nmail=[]\ncalendars=[]\nslack=[]\n'
        for n in range(1, 7)
    )
    saved = request(
        home,
        {"op": "save_settings", "config": config, "revision": settings["revision"]},
        version=7,
    )
    assert "result" in saved, saved
    t.settle()
    t.query("""INSERT INTO pilot.issues(id,context,title,summary,category)
        SELECT gen_random_uuid(),name,'Request '||n||' in '||name,'Hidden detail','needs-action'
        FROM pilot.contexts CROSS JOIN generate_series(1,15) n WHERE NOT archived ORDER BY n,name""")
    t.settle()
    batches = [len(c["commands"]) for c in fake.calls if "commands" in c]
    assert max(batches) == 100 and sum(batches) == 128, batches
    data = t.tasks()
    assert len(data) == 120
    assert len({fake.item(r["remote_id"])["project_id"] for r in data.values()}) == 8
    assert "Hidden detail" not in str(fake.calls)
    n = len(fake.calls)
    for _ in range(5):
        assert t.tasks() == data
        assert t.op("status")["pending"] == 0
    assert len(fake.calls) == n
    assert t.once()["submitted"] == 0 and len(fake.calls) == n + 1
    assert fake.calls[-1]["sync_token"] != "*"
    first = sorted(data, key=lambda key: int(key.split("-")[1]))[:19]
    for key in first:
        fake.change("items", data[key]["remote_id"], priority=4)
    assert t.once()["updated"] == 19 and len(fake.calls) == n + 2
    data = t.tasks()
    assert all(data[key]["priority"] == 1 for key in first)
    t.query("UPDATE pilot.issues SET priority=3 WHERE priority=1")
    assert t.once()["submitted"] == 19 and len(fake.calls) == n + 4
    assert all(
        c["args"] == {"id": c["args"]["id"], "priority": 2}
        for c in fake.calls[-1]["commands"]
    )
    t.settle()
    assert len(fake.calls) == n + 5 and t.op("status")["items"] == 120
    print(
        "Passed 120 tasks in eight contexts, full 100-command batch, one read per 19 inbound edits and one read plus one batch for 19 outbound edits"
    )

    key = first[0]
    id_ = t.remote(key)
    t.edit(key, "priority 2")
    ready, release = threading.Event(), threading.Event()
    fake.held = (ready, release)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(t.once)
        try:
            assert ready.wait(9)
            # No transaction or task lock is held during the write.
            assert "already running" in t.once(False)
            t.edit(key, "priority 4")
            fake.change("items", id_, deadline={"date": "2027-01-21"})
        finally:
            release.set()
        assert result.result()["submitted"] == 1
    fake.held = None
    t.settle()
    assert t.task(key)["priority"] == 4 and fake.item(id_)["priority"] == 1
    assert t.task(key)["deadline"] == "2027-01-21"
    assert not t.task(key).get("sync_reviews")
    t.edit(key, "done")
    t.edit(key, "reopen")
    assert t.once()["submitted"] == 0
    print(
        "Passed overlapping polls, concurrent user edits, delayed confirmation and collapsed toggles"
    )
    # Provisional tasks must not be queued even when the dispatcher runs.
    t.query("""INSERT INTO pilot.issues(id,context,title,summary,category,clarification)
        VALUES(gen_random_uuid(),'home','Provisional','Internal','needs-action','{}')""")
    assert t.once()["submitted"] == 0
    t.query("""UPDATE pilot.issues SET completed=true,clarification=NULL,
          merged_into=(SELECT id FROM pilot.issues WHERE context='home' AND number=1) WHERE title='Provisional'""")
    assert t.once()["submitted"] == 0
    t.query("""INSERT INTO pilot.issues(id,context,title,summary,category,clarification)
        VALUES(gen_random_uuid(),'home','Independent','Internal','needs-action','{}')""")
    assert t.once()["submitted"] == 0
    t.query("UPDATE pilot.issues SET clarification=NULL WHERE title='Independent'")
    assert t.once()["submitted"] == 1
    assert t.once()["submitted"] == 0
    assert t.op("status")["items"] == 121
    print("Passed held, merged and newly independent task routing")

    # A legacy, multi-line subject must not prevent unrelated dispatches.
    t.query("""INSERT INTO pilot.issues(id,context,title,summary,category)
        VALUES(gen_random_uuid(),'home',E'Broken\nsubject','Private','needs-action')""")
    invalid = next(k for k, v in t.tasks().items() if v["title"].startswith("Broken"))
    t.edit(key, "priority 3")
    assert t.once()["submitted"] == 1
    assert "Edit the task title" in t.task(invalid)["sync"]
    t.edit(invalid, "title Repaired title")
    t.settle()
    assert fake.item(t.remote(invalid))["content"].endswith("Repaired title")
    t.edit(key, "priority 4")
    t.settle()
    print("Passed per-task isolation of an unsupported legacy title and recovery")

    t.query(
        "UPDATE pilot.todoist_account SET attempts=array_fill(now()-interval '10 seconds',ARRAY[120])"
    )
    n = len(fake.calls)
    assert "budget" in t.once(False) and len(fake.calls) == n
    assert t.op("status")["problem"] == "account budget"
    t.query(
        "UPDATE pilot.todoist_account SET attempts='{}',retry_after=NULL,baselines=array_fill(now()-interval '10 seconds',ARRAY[8])"
    )
    assert "budget" in t.op("rebaseline", ok=False) and len(fake.calls) == n
    t.query("UPDATE pilot.todoist_account SET retry_after=NULL,baselines='{}'")
    t.op("pause")
    assert "Enable" in t.once(False) and len(fake.calls) == n
    fake.change("items", id_, priority=4)
    approve = t.op("preview")
    assert approve["ready"] and approve["projects_needed"] == 0
    assert t.task(key)["priority"] == 4
    t.op("enable", approve["approval"])
    assert t.once()["submitted"] == 0 and t.task(key)["priority"] == 1
    print("Passed account budgets, disabled sync, non-mutating preview and resume")


def resilience(t, fake):
    fake.deadlines = False
    fake.add("projects", "collision", name="home")
    proposal = t.op("preview")
    assert not proposal["ready"] and any(r["same_name"] for r in proposal["contexts"])
    assert "approval" not in proposal and not fake.receipts
    fake.change("projects", "collision", name="Old unrelated")
    proposal = t.op("preview", "--descriptions")
    assert (
        proposal["ready"]
        and proposal["managed_descriptions"]
        and not proposal["deadlines"]
    )
    t.op("enable", proposal["approval"])
    t.settle()
    home = t.query(
        "SELECT remote_id FROM pilot.todoist_links WHERE kind='project' AND context='home'"
    )
    assert home and home != "collision"
    fake.add("sections", "external", name="Area 01", project_id=home)
    t.query("""INSERT INTO pilot.projects(context,name)
       SELECT 'home','Area '||lpad(n::text,2,'0') FROM generate_series(1,20) n""")
    fake.drop = True
    assert t.once()["uncertain"] == 19
    created = deepcopy(fake.calls[-1]["commands"])
    t.skip_delay()
    assert t.once()["accepted"] == 19
    assert fake.calls[-1]["commands"] == created
    t.settle()
    first = t.edit("home", "new-task Heading")
    fallback = t.edit("home", "new-task Waiting for a section")
    t.edit(first, "project Area 01")
    t.edit(fallback, "project Area 20")
    t.edit(first, "deadline 2027-01-19")
    fake.drop = True
    assert t.once()["uncertain"] == 2
    t.skip_delay()
    t.edit(first, "priority 2")
    t.settle()
    main = t.remote(first)
    other = t.remote(fallback)
    assert len(fake.rows["items"]) == 4
    section = fake.item(main)["section_id"]
    assert (
        section
        and section != "external"
        and fake.rows["sections"][section]["name"] == "Area 01"
    )
    assert not fake.item(other)["section_id"]
    assert t.op("status")["held"] == 1
    assert fake.item(main)["deadline"] is None and fake.item(main)["priority"] == 3
    assert fake.item(main)["description"].endswith("Deadline 2027-01-19")
    fake.change(
        "items",
        main,
        description="User text\n" + fake.item(main)["description"] + "\nLast line",
    )
    t.edit(first, "deadline 2027-01-21")
    fake.change("sections", "external", is_archived=True)
    t.settle()
    assert (
        fake.item(main)["description"]
        == "User text\n[mrassistant] " + first + " · Deadline 2027-01-21\nLast line"
    )
    assert t.remote(fallback) == other and fake.item(other)["section_id"]
    assert t.op("status")["held"] == 0 and len(fake.rows["sections"]) == 21
    print(
        "Passed same-name refusal, lost section and task receipts, 21st section recovery and optional deadline fallback"
    )
    t.edit(fallback, "parent " + first)
    t.settle()
    assert fake.item(other)["parent_id"] == main
    assert fake.item(other)["section_id"] == section
    t.edit(fallback, "unparent")
    t.settle()
    assert (
        not fake.item(other)["parent_id"] and fake.item(other)["section_id"] != section
    )
    fake.change("sections", section, is_archived=True)
    t.edit(fallback, "project Area 01")
    assert t.once()["submitted"] == 0 and t.op("status")["held"] == 1
    fake.change("sections", section, is_archived=False)
    t.settle()
    assert fake.item(other)["section_id"] == section

    fake.change("projects", home, is_shared=True)
    t.edit(first, "priority P1")
    assert t.once()["submitted"] == 0 and t.op("status")["held"] >= 1
    fake.change("projects", home, is_shared=False)
    # A privacy gap does not justify writing from stale task data.
    assert t.once()["submitted"] == 0
    assert t.op("rebaseline")["submitted"] == 0
    t.settle()
    assert fake.item(main)["priority"] == 4
    fake.change("items", main, project_id="outside", priority=1)
    fake.change("items", other, due={"date": "2027-02-01", "is_recurring": True})
    assert t.once()["submitted"] == 0
    assert "Recurring" in t.task(fallback)["sync"] and t.task(first)["priority"] == 1
    t.edit(first, "priority 2")
    t.edit(fallback, "priority 2")
    assert t.once()["submitted"] == 0 and t.op("status")["held"] == 2
    fake.change("items", main, is_deleted=True)
    fake.change("items", other, due=None)
    assert t.once()["submitted"] == 1
    assert fake.calls[-1]["commands"][0]["args"]["id"] == other
    assert not t.task(first)["completed"] and t.remote(first) == main
    assert t.op("rebaseline")["submitted"] == 0 and t.once()["submitted"] == 0
    assert not t.task(first)["completed"] and len(fake.rows["items"]) == 4
    print(
        "Passed nested placement, archived section, sharing, workspace move, recurrence and missing-item safety"
    )
    t.edit(fallback, "priority 3")
    fake.fail[other] = {"http_code": 400}
    assert t.once()["submitted"] == 1
    (problem,) = t.op("status")["operations"]
    assert problem["state"] == "held"
    fake.fail.clear()
    assert t.once()["submitted"] == 0
    t.op("retry", problem["id"])
    assert t.once()["accepted"] == 1
    t.settle()
    assert fake.item(other)["priority"] == 2
    # A lost create cannot be reissued under a fresh UUID after expiry.
    pending = t.edit("home", "new-task Missing receipt")
    fake.drop = True
    assert t.once()["uncertain"] == 1
    t.skip_delay()
    t.query(
        "UPDATE pilot.todoist_writes SET first_attempt=now()-interval '13 days' WHERE state='sent'"
    )
    assert t.once()["submitted"] == 0 and t.remote(pending) is None
    (held,) = t.op("status")["operations"]
    assert "expired" in held["problem"] and "rejected" in t.op(
        "retry", held["id"], ok=False
    )
    assert t.once()["submitted"] == 0 and len(fake.rows["items"]) == 5
    print(
        "Passed definitive rejection, scoped operator retry and expired UUID replay guard"
    )


def reader(t, fake):
    from prototype_triage import terminal, wait_for

    root = t.edit("home", "new-task Arrange repair")
    child = t.edit(root, "subtask Request estimate")
    leaf = t.edit(child, "subtask Call technician")
    t.edit(root, "deadline 2027-01-15")
    t.op("enable", t.op("preview")["approval"])
    t.settle()
    t.edit(root, "deadline 2027-01-20")
    fake.change("items", t.remote(root), deadline={"date": "2027-01-18"})
    assert t.once()["submitted"] == 0

    def review(_, screen, keys):
        wait_for(screen, "Briefing · All contexts")
        view = wait_for(screen, ":resolve")
        assert "Synchronization conflict" in view, view
        keys(":resolve", "Enter")
        view = wait_for(screen, "Use Todoist")
        assert all(
            v in view
            for v in ("2027-01-15", "2027-01-18", "2027-01-20", "Use mrassistant")
        ), view
        keys("Escape")
        wait_for(screen, "Briefing · All contexts")
        assert t.task(root)["sync_reviews"]
        keys("l")
        wait_for(screen, ":resolve")
        keys(":resolve", "Enter")
        wait_for(screen, "Use mrassistant")
        keys("j", "Enter")
        wait_for(screen, root + " saved")
        assert t.once()["submitted"] == 0
        assert t.task(root)["deadline"] == "2027-01-18"
        keys("r")
        wait_for(screen, "Arrange repair")
        keys("zc", "x")
        wait_for(screen, "2 subtasks are still open")
        keys("Enter")
        view = wait_for(screen, "Call technician")
        assert "Request estimate" in view, view
        keys("Escape")
        wait_for(screen, "Arrange repair")
        assert not any(t.task(key)["completed"] for key in (root, child, leaf))
        keys("x")
        wait_for(screen, "Show open subtasks")
        keys("X")
        wait_for(screen, root + " saved")
        assert all(t.task(key)["completed"] for key in (root, child, leaf))

    home = t.cli[-1]
    terminal(home.parent, t.cli[0], None, review, ui_dir=home)
    t.settle()
    t.edit(leaf, "reopen")
    t.settle()
    t.edit(root, "item Follow up")
    fake.close(t.remote(root))
    assert t.once()["submitted"] == 0 and t.task(root)["completed"]

    def completed(_, screen, keys):
        wait_for(screen, "Briefing · All contexts")
        view = wait_for(screen, "Needs clarification")
        assert "Arrange repair" in view, view
        keys("x")
        wait_for(screen, "Reopen task")
        keys("j", "Enter")
        wait_for(screen, root + " saved")

    terminal(home.parent, t.cli[0], None, completed, ui_dir=home)
    t.settle()
    assert not t.task(root)["completed"] and t.task(leaf)["completed"]
    print(
        "Passed real reader conflict resolution, folded completion, Esc, Enter, Shift-X and completed-task review"
    )


def recovery(t, fake):
    project = t.edit("home", "new-task Recover creation")
    t.op("enable", t.op("preview")["approval"])
    fake.drop = True
    assert t.once()["uncertain"] == 2
    t.skip_delay()
    fake.invalid = True
    t.once(False)
    t.skip_delay()
    assert t.once()["baseline"]
    assert t.once()["accepted"] == 2
    for _ in range(7):
        t.once()
        if t.op("status")["pending"] == 0:
            break
    assert t.op("status")["pending"] == 0 and t.op("status")["held"] == 0, t.op(
        "status"
    )
    assert len(fake.rows["projects"]) == 4 and t.remote(project)
    new = t.edit(project, "subtask Nested work")
    t.settle()
    nested = t.edit(new, "subtask Unseen grandchild")
    fake.close(t.remote(project))
    assert t.once()["submitted"] == 0 and t.op("status")["reviews"] == 1
    t.review(project, "open")
    t.settle()
    assert not t.task(new).get("sync_reviews") and not t.task(project)["completed"]
    assert t.remote(nested) and not fake.item(t.remote(nested))["checked"]
    print(
        "Passed cursor loss during uncertain creation and a single decision for new nested work"
    )
    t.edit(nested, "note Concurrent instruction")
    t.edit(nested, "done")
    assert t.once()["submitted"] == 1
    t.review(nested, "reopen")
    t.settle()
    assert (
        not t.task(nested)["completed"] and not fake.item(t.remote(nested))["checked"]
    )
    t.edit(nested, "done")
    t.settle()
    t.query("UPDATE pilot.issues SET summary='Generated' WHERE completed")
    assert t.once()["submitted"] == 0 and not t.task(nested).get("sync_reviews")
    print(
        "Passed a new-work decision before acknowledgement and no prompt for summary changes"
    )
    # Simulate adapter restart. It has lost its account verification and target cache.
    with_server = t.socket_server
    with_server.transport = Transport("fixture", "101", fake)
    n = len(fake.calls)
    assert t.once()["submitted"] == 0
    assert len(fake.calls) == n + 2 and fake.calls[n]["resource_types"] == [
        "user",
        "projects",
    ]
    with_server.transport = Transport("fixture", "102", fake)
    n = len(fake.calls)
    assert "Account changed" in t.once(False)
    assert len(fake.calls) == n and t.op("status")["problem"] == "account changed"
    print("Passed adapter restart and fail-closed account switch")


def automatic(t, fake):
    from prototype import wait_for

    key = t.edit("home", "new-task Scheduled check")
    assert t.op("status")["enabled"] is False
    assert fake.calls == []
    t.op("enable", t.op("preview")["approval"])

    def counts():
        r = t.op("status")
        return [f"{r['projects']}p {r['items']}t {r['pending']}q"]

    wait_for(counts, "2p 0t 3q")
    t.query("UPDATE pilot.todoist_account SET next_poll=now()")
    wait_for(counts, "2p 1t 1q")
    t.query("UPDATE pilot.todoist_account SET next_poll=now()")
    wait_for(counts, "2p 1t 0q")
    assert t.remote(key) and t.op("status")["batches"] == 2
    t.query("UPDATE pilot.todoist_account SET idle=20,next_poll=now()")
    wait_for(lambda: [t.query("SELECT idle FROM pilot.todoist_account")], "21")
    assert (
        t.query(
            "SELECT next_poll>now()+interval '100 seconds' FROM pilot.todoist_account"
        )
        == "t"
    )
    t.op("pause")
    assert t.op("status")["enabled"] is False
    print(
        "Passed state service startup, background dispatch, verification, idle backoff and pause"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("binary", type=Path)
    parser.add_argument("--deployment-base", type=Path)
    suites = [workflows, scale, resilience, reader, recovery, automatic]
    parser.add_argument("--suite", choices=[s.__name__ for s in suites])
    args = parser.parse_args()
    for suite in suites:
        if args.suite and suite.__name__ != args.suite:
            continue
        with (
            tempfile.TemporaryDirectory(prefix="mra-todoist-") as root,
            ExitStack() as stack,
        ):
            trial = stack.enter_context(
                installation(
                    Path(root),
                    args.binary.resolve(),
                    args.deployment_base,
                    background=suite is automatic,
                )
            )
            fake = Fake()
            with trial.adapter(fake):
                suite(trial, fake)
