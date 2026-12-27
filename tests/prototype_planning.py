#!/usr/bin/env python3
"""Exercise the cross-context briefing, agenda and local calendar edits."""

import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path
from uuid import uuid4

from prototype import ReaderPane, database, read, run, serve, sql, stable, wait_for


def task(state, title):
    return next(t for t in state["todos"] if title in t["title"])


def blocks(state):
    return [e for e in state["planning"]["events"] if e["kind"] == "block"]


def plan(cli, edit, error=None):
    result = subprocess.run(
        [*cli, "plan"],
        input=json.dumps(edit),
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if error:
        assert result.returncode and error in result.stderr, result
        return None
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def command(task, action, **kw):
    return dict(
        request_id=str(uuid4()), key=task["key"], revision=task["revision"], action=action, **kw
    )


def service_checks(cli, container):
    def state():
        return read(cli, "list")

    initial = state()
    today = date.fromisoformat(initial["planning"]["today"])
    events = initial["planning"]["events"]
    recurring = [e["start"] for e in events if e["title"] == "Print review"]
    assert recurring[0] == f"{today}T13:15"
    assert recurring[1] == f"{today + timedelta(days=7)}T14:15"
    assert recurring[2] == f"{today + timedelta(days=21)}T13:15"
    assert len({e["id"] for e in events}) == len(events)
    assert [b["group"] for b in initial["planning"]["briefing"]] == [
        "Overdue",
        "Today",
        "Today",
        "Due soon",
        "Priority",
        "Other open work",
    ]
    assert len(initial["todos"]) == 7 and not initial["status"]["pending"]
    assert len(initial["planning"]["windows"]) == 3
    read(cli, "calendar-samples")
    assert stable(state()) == stable(initial)

    # Guard the same capacity across unrelated contexts, including manual
    # times, late changes, retries and a stale source.
    stamp = task(initial, "swap stamps")
    interview = task(initial, "Confirm interview")
    day = today + timedelta(days=8)
    while day.weekday() > 4:
        day += timedelta(days=1)

    def event(calendar, start="10:00", end="10:45"):
        return {
            "start": f"{day}T{start}",
            "end": f"{day}T{end}",
            "title": "Test",
            "calendar": calendar,
        }

    plan(cli, command(interview, "block", event=event("Household")), "writable calendar")
    plan(cli, command(interview, "block", event=event("Work", "15:00", "15:45")), "allowed window")
    sql(container, "UPDATE pilot.calendars SET stale=true WHERE name='Studio'")
    plan(cli, command(interview, "block", event=event("Work")), "Availability incomplete")
    sql(container, "UPDATE pilot.calendars SET stale=false WHERE name='Studio'")
    window = {"mode": "once", "from": f"{day}T09:00", "until": f"{day}T12:00", "minutes": 45}
    save = command(stamp, "window", window=window)
    assert plan(cli, save) == plan(cli, save)
    plan(cli, command(stamp, "clear"), "changed")
    stamp = task(state(), "swap stamps")
    plan(cli, command(stamp, "block", event=event("Household", "11:30", "12:15")), "bounds")
    attempts = [
        command(stamp, "block", event=event("Household")),
        command(interview, "block", event=event("Work")),
    ]

    def race(edit):
        return subprocess.run(
            [*cli, "plan"],
            text=True,
            input=json.dumps(edit),
            check=False,
            capture_output=True,
            timeout=10,
        )

    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        results = list(pool.map(race, attempts))
    (index,) = [i for i, r in enumerate(results) if r.returncode == 0]
    assert "conflict" in results[1 - index].stderr
    receipt = plan(cli, attempts[index])
    assert receipt == json.loads(results[index].stdout)
    assert blocks(state()) == [receipt["event"]]
    booked = stamp if index == 0 else interview

    def latest():
        return task(state(), booked["title"])

    moved = {**receipt["event"], **event(receipt["event"]["calendar"], "10:30", "11:15")}
    moved = plan(cli, command(latest(), "move", event=moved))["event"]
    assert moved["revision"] == 2
    assert blocks(state()) == [moved]
    plan(cli, command(latest(), "remove", event=receipt["event"]), "Reservation changed")
    plan(cli, command(latest(), "remove", event=moved))
    plan(cli, command(task(state(), "swap stamps"), "clear"))
    assert not blocks(state())
    assert state()["planning"]["windows"] == initial["planning"]["windows"]
    assert state()["messages"] == initial["messages"]
    assert state()["status"] == initial["status"]
    assert [{k: v for k, v in t.items() if k != "revision"} for t in state()["todos"]] == [
        {k: v for k, v in t.items() if k != "revision"} for t in initial["todos"]
    ]
    print(
        "Passed relative ranking, calendar scope, stale data, one-off bounds, race, replay, move and removal"
    )


def terminal(root, cli):
    env = dict(os.environ, HOME=str(root), TERM="xterm-256color", LC_ALL="C.UTF-8")
    for key in ("TMUX", "TMUX_PANE", "XDG_CONFIG_HOME", "MRASSISTANT_PROTOTYPE_WORK_PANES"):
        env.pop(key, None)

    def tmux(*args):
        return run(["tmux", "-f", "/dev/null", "-S", root / "ui.sock"], *args, env=env)

    def screen():
        return tmux("capture-pane", "-p", "-t", "pilot")

    def keys(*parts):
        tmux("send-keys", "-t", "pilot", *parts)

    def expect(needle):
        return wait_for(screen, needle)

    def state():
        return read(cli, "list")

    reader = ReaderPane(root, tmux, cli)
    reader.start("--vim", width=137, height=39)
    try:
        expect("Triage  ")
        keys("Space", "m", "bx", "C-h", "Enter")
        brief = expect("Briefing · All contexts · 6 tasks")
        # A missed planned date is still undated. The frame loan is due
        # tomorrow even though work on it isn't planned until next week.
        sections = [
            "Overdue · 1 ─", "Wegweiser", "Due today · 1 ─", "winter catalogue",
            "Due tomorrow · 1 ─", "frame loan", "Later · 1 ─", "press bearings",
            "No deadline · 2 ─", "interview slots", "swap stamps",
        ]
        positions = [brief.index(part) for part in sections]
        assert positions == sorted(positions) and "Mira Klein" not in brief, brief
        keys(":filter attention", "Enter")
        focused = expect("Attention · 5 tasks")
        assert "press bearings" not in focused and "Later · No tasks ─" in focused, focused
        keys("l")
        expect("Esc returns to Briefing")
        keys("Escape")
        expect("Attention · 5 tasks")
        keys("Space", "m", "c", "Enter")
        expect("Calendar · All contexts")
        keys("M-b")
        expect("Briefing · All contexts · 6 tasks")
        keys(":filter context:bestellungen", "Enter")
        empty = expect("No open tasks in this view.")
        assert empty.count("· No tasks ─") == 5, empty
        keys(":filter allx", "C-h", "Enter")
        expect("Briefing · All contexts · 6 tasks")
        keys("/", "catalogue", "Enter")
        expect("Only Deep Work")
        keys("l")
        assert "[studio 1M 3T]" in expect("Esc returns to Briefing")
        keys("Escape")
        returned = expect("Briefing · All contexts")
        assert "[pilot 3M 2T]" in returned and "Only Deep Work" in returned, returned
        keys("/", "swap stamps", "Enter")
        expect("No time reserved")
        keys(":window", "Enter")
        expect("Scheduling window")
        keys("n", "callsx", "C-h", "Enter", "d", "35", "Enter", "s")
        assert "Only Calls" in expect("Scheduling window saved")
        assert task(state(), "swap stamps")["key"] in state()["planning"]["windows"]
        keys(":window clear", "Enter")
        expect("No window")
        keys("Enter")
        expect("Scheduling window cleared")
        keys("/", "interview slots", "Enter")
        expect("Only Calls")
        keys(":block", "Enter")
        assert "45 min" in expect("Reserve time")
        keys("Enter")
        expect("Preview reservation")
        keys("Escape")
        expect("Reserve time")
        keys("Escape")
        expect("Briefing · All contexts")
        assert not blocks(state())
        keys(":block", "Enter")
        expect("Reserve time")
        keys("t", "Interview work", "Enter", "Enter")
        expect("Preview reservation")
        keys("Enter")
        assert "Reserved" in expect("Time reserved")
        (block,) = blocks(state())
        assert block["title"] == "Interview work"
        assert block["task"] == task(state(), "interview slots")["key"]
        assert len(state()["todos"]) == 7 and state()["status"]["pending"] == 0
        keys("l")
        expect("Esc returns to Briefing")
        keys(":calendar", "Enter")
        assert "Interview work  ·  Reserved" in expect("Esc returns to Task")
        keys("h")
        expect("Esc returns to Briefing")
        keys("h")
        expect("Briefing · All contexts")
        keys(":calendar", "Enter")
        assert "Interview work  ·  Reserved" in expect("Esc returns to Briefing")
        keys("h")
        expect("Briefing · All contexts")
        keys("Space", "m", "c", "Enter")
        expect("Calendar · All contexts")
        keys("/", "Interview work", "Enter")
        expect("Interview work  ·  Reserved")
        keys("l")
        expect("Esc returns to Calendar")
        keys("h")
        expect("Interview work  ·  Reserved")
        keys(":move-block", "Enter")
        expect("Move block")
        keys("j", "Enter")
        expect("Preview move")
        keys("Enter")
        expect("Calendar block moved")
        (moved,) = blocks(state())
        assert moved["id"] == block["id"] and moved["start"] != block["start"]
        keys(":remove-block", "Enter")
        expect("Remove block?")
        keys("Escape")
        expect("Calendar · All contexts")
        assert blocks(state()) == [moved]
        keys(":filter windows", "Enter")
        expect("Window ·")
        keys(":filter all", "Enter", ":date today", "Enter")
        expect("Calendar · All contexts")
        keys(":q", "Enter")
        reader.exited()
        reader.respawn()
        expect("Triage  ")
        keys("Space", "m", "b", "Enter")
        expect("Briefing · All contexts")
        keys("/", "swap stampsx", "C-h", "Enter")
        expect("No time reserved")
        keys("x")
        expect("saved locally")
        assert task(state(), "swap stamps")["completed"]
        keys("Space", "m", "c", "Enter")
        expect("Calendar · All contexts")
        keys("/", "Interview work", "Enter")
        expect("Interview work  ·  Reserved")
        keys("q")
        reader.exited()
        print(
            "Passed global views, task round trips, window editing, reservation previews and both keymaps"
        )
    finally:
        tmux("kill-server")


def trial(root, binary):
    cli = [binary, "prototype", "--dir", root / "home"]
    with database(root, disposable=True) as (db, container):
        run(cli, "migrate", env={**os.environ, **db})
        with serve(cli, db):
            assert all(
                {"Briefing", "Calendar"} <= set(p["views"]) for p in read(cli, "capabilities")
            )
            read(cli, "seed")
            read(cli, "samples")
            read(cli, "calendar-samples")
            service_checks(cli, container)
            terminal(root, cli)
            before = read(cli, "list")
        with serve(cli, db):
            read(cli, "calendar-samples")
            snapshot = read(cli, "list")
            assert stable(snapshot) == stable(before)
            print("Passed calendar restart and sample reimport")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="mra-plan-", dir="/tmp") as name:
        trial(Path(name), Path(sys.argv[1]).resolve())
