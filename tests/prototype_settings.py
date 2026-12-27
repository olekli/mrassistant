#!/usr/bin/env python3
"""Exercise the standalone live reader, external editor and real settings transactions.

Only disposable PostgreSQL, a private tmux server and synthetic adapter calls.
"""

import argparse
import json
import tempfile
import time
from pathlib import Path

from prototype_drafts import request
from prototype_live import POLICIES, Adapter, database, deploy, read, serve, sql
from prototype_triage import terminal, wait_for
from worker import mail_sync

CALENDARS = """calendars:
  talks:
    username: alex
    collection_url: https://calendar.example.test/alex/talks/
    credential_ref: talks-calendar
"""
WORKSPACE = {"workspace_id": "T012", "workspace": "Oak Studio"}
SET_SENDERS = (
    "UPDATE pilot.live SET reply_senders=ARRAY['primary@example.test','alex@campus.example.test']"
)


def settings(home):
    return request(home, {"op": "get_settings"}, version=7)["result"]


def add_thread(call, channel, label, seconds, *messages):
    posts = [
        {
            "ts": f"{seconds}.{i:06}",
            "text": text,
            "author": "Mira" if i else "Alex",
            "user_id": "U456" if i else "U123",
            "own": not i and len(messages) > 1,
        }
        for i, text in enumerate(messages)
    ]
    assert call(
        "slack_thread",
        **WORKSPACE,
        channel_id=channel,
        conversation=label,
        thread_ts=posts[0]["ts"],
        posts=posts,
    )


def rehearse(root, binary, base):
    home = root / "home"
    adapter = root / "adapter"
    adapter.mkdir(mode=0o700)
    cli = [binary, "prototype", "--dir", home]
    options = ["--live-policy", POLICIES, "--adapter-dir", adapter]
    call = Adapter(adapter)
    editor = root / "test editor"
    change = home / "next"
    previous = home / "previous"
    editor.write_text(
        '#!/bin/sh\nset -eu\nprintf "%s" "${1##*/}" > "$HOME/edited-name"\n'
        'cp "$1" "$HOME/previous"\ncp "$HOME/next" "$1"\n'
    )
    editor.chmod(0o700)

    def subscriptions(*ids):
        empty = "".join(f"  {name}: []\n" for name in descriptions)
        return f"contexts:\n{empty}  events: [{', '.join(ids)}]\n"

    def mail(bcc=None, default=None):
        copy = "    always_bcc: archive@example.test\n"
        text = """accounts:
  primary:
    address: primary@example.test
"""
        if bcc == "primary":
            text += copy
        text += """  campus:
    address: alex@campus.example.test
    imap_host: inbox.example.test
    credential_ref: campus-mail
"""
        if bcc == "campus":
            text += copy
        text += f"default_senders:\n  events: {default}\n" if default else "default_senders: {}\n"
        return text + subscriptions("campus")

    def save(text):
        result = request(
            home,
            {"op": "save_settings", "revision": settings(home)["revision"], "config": text},
            version=7,
        )
        assert "result" in result, result

    def edit(screen, keys, filename, text, expect="Settings updated"):
        change.write_text(text)
        keys(":config", "Enter")
        wait_for(screen, "Mail Accounts")
        if filename.endswith(".md"):
            keys("contexts", "Enter")
            wait_for(screen, "Add New Context")
        keys(Path(filename).stem, "Enter")
        view = wait_for(screen, expect)
        assert (home / "edited-name").read_text() == filename
        return view

    def configure(initial, screen, keys):
        # A fresh installation has no Triage work in any context.
        view = wait_for(screen, "Briefing · All contexts")
        assert "[prints 0M 0T]" in view and "briefing" not in view.splitlines()[0], view
        keys(":config", "Enter")
        menu = wait_for(screen, "Configuration")
        labels = ["Mail Accounts", "Slack Channels", "Calendars", "Contexts", "Navigation"]
        assert [line.strip() for line in menu.splitlines() if line.strip() in labels] == labels
        keys("contexts", "Enter")
        contexts = wait_for(screen, "Add New Context")
        assert all(name in contexts for name in descriptions)
        keys("Escape")
        wait_for(screen, "Mail Accounts")
        assert settings(home)["config"] == initial
        keys("Escape")
        wait_for(screen, "? help")
        # A deliberately selected empty queue must remain accessible.
        keys("Space", "m", "tri", "Enter")
        assert "[prints" in wait_for(screen, "No unread mail without a task")
        keys(":config", "Enter", "contexts", "Enter", "Enter")
        wait_for(screen, "Context name")
        keys("prints", "Enter")
        wait_for(screen, "already exists")
        keys("C-u", "briefing", "Enter")
        wait_for(screen, "reserved")
        keys("Escape")
        wait_for(screen, "Add New Context")
        assert settings(home)["config"] == initial
        keys("Enter")
        keys("evens", "C-h", "ts", "Enter")
        wait_for(screen, "Settings updated")
        assert not previous.exists()
        assert call("source_settings")["contexts"]["events"]["description"] == "events"
        edit(screen, keys, "events.md", "Lectures and conferences\n")
        assert previous.read_text() == "events\n"
        original = settings(home)
        edit(screen, keys, "events.md", "Lectures and conferences\n", "Settings unchanged")
        assert settings(home) == original

        # Preferences apply to the standalone reader without rewriting server
        # policy, switching the selected context or changing its settings revision.
        local = home / ".config/mrassistant/navigation.yaml"
        invalid = "context_order: [events, events]\n"
        edit(screen, keys, "navigation.yaml", invalid, "List each context only once")
        generated = previous.read_text()
        assert "# context_order:" in generated and "previous_context:" in generated
        assert not local.exists()
        change.write_text("context_order: [events, prints]\nprevious_context: F11\nnext_context: F12\n")
        keys("Enter")
        top = wait_for(screen, "Navigation saved").splitlines()[0]
        assert top.index("events 0M 0T") < top.index("[prints 0M 0T]"), top
        assert previous.read_text() == invalid
        assert local.stat().st_mode & 0o077 == 0 and settings(home) == original
        keys("F11")
        wait_for(screen, "[events 0M 0T]")
        keys("F12")
        wait_for(screen, "[prints 0M 0T]")

        # A rejected mail edit must never reach the worker or leak secrets into the UI.
        invalid = mail().replace("credential_ref: campus-mail", "password: forbidden")
        error = edit(screen, keys, "mail.yaml", invalid, "Never enter passwords")
        assert "forbidden" not in error
        generated = previous.read_text()
        assert "primary@example.test" in generated and "always_bcc" in generated
        assert any(line.startswith("#") and "imap_host" in line for line in generated.splitlines())
        assert "Lectures and conferences" not in generated and "collection_url" not in generated
        assert settings(home) == original
        change.write_text(mail())
        keys("Enter")
        wait_for(screen, "Settings updated")
        assert previous.read_text() == invalid
        edit(screen, keys, "calendars.yaml", CALENDARS + subscriptions("talks"))
        generated = previous.read_text()
        assert "collection_url" in generated and "campus-mail" not in generated
        assert any(
            line.startswith("#") and "collection_url" in line for line in generated.splitlines()
        )
        edit(screen, keys, "slack.yaml", subscriptions("C789", "D012"))
        generated = previous.read_text()
        assert all(token in generated for token in ("#workshop", "@mira", "C789", "D012"))
        assert "campus-mail" not in generated and "talks-calendar" not in generated
        config_before = call("source_settings")["contexts"]["events"]
        assert config_before == {
            "description": "Lectures and conferences",
            "mail": ["campus"],
            "calendars": ["talks"],
            "slack": ["C789", "D012"],
        }

        # A second reader updates settings between opening the menu and saving.
        keys(":config", "Enter")
        wait_for(screen, "Mail Accounts")
        updated = settings(home)["config"].replace("Lectures and conferences", "Conferences")
        save(updated)
        change.write_text(subscriptions("C789"))
        keys("slack", "Enter")
        wait_for(screen, "Settings changed")
        keys("Escape")
        wait_for(screen, "? help")
        assert settings(home)["config"] == updated

        # If both readers changed the displayed section, keep the first
        # reader's edit and show the intervening revision before saving.
        keys(":config", "Enter", "contexts", "Enter")
        wait_for(screen, "Add New Context")
        save(updated.replace("Conferences", "Saved on another device"))
        change.write_text("My pending description\n")
        keys("events", "Enter")
        wait_for(screen, "Settings changed")
        assert previous.read_text() == "Conferences\n"
        change.write_text("Conferences\n")
        keys("Enter")
        wait_for(screen, "Settings updated")
        comparison = previous.read_text()
        assert "<<<<<<< Your unsaved settings\nMy pending description\n" in comparison
        assert "======= Current saved settings\nSaved on another device\n" in comparison
        assert "campus-mail" not in comparison
        assert call("source_settings")["contexts"]["events"]["description"] == "Conferences"

        # A sending identity without IMAP credentials has no worker subscription.
        bcc = "SELECT context_settings->'always_bcc'->>'{}' FROM pilot.live"
        edit(screen, keys, "mail.yaml", mail("primary"))
        assert sql(container, bcc.format("primary@example.test")) == "archive@example.test"
        assert list(call("source_settings")["mail"]) == ["campus"]
        edit(screen, keys, "mail.yaml", mail())
        assert "archive@example.test" in previous.read_text()
        assert not sql(container, bcc.format("primary@example.test"))

        # An existing IMAP account can also be a provisioned From address.
        edit(screen, keys, "mail.yaml", mail("campus"))
        assert sql(container, bcc.format("alex@campus.example.test")) == "archive@example.test"
        assert not sql(container, bcc.format("primary@example.test"))
        assert "always_bcc" not in call("source_settings")["mail"]["campus"]

        # No default is assumed. The user can set, replace and clear the sender.
        default = "SELECT context_settings #>> '{contexts,events,default_sender}' FROM pilot.live"
        assert not sql(container, default)
        for address in ("alex@campus.example.test", "primary@example.test"):
            edit(screen, keys, "mail.yaml", mail("campus", address))
            assert sql(container, default) == address
            assert "default_sender" not in call("source_settings")["contexts"]["events"]

        # A saved choice must remain clearable when no identities are connected.
        sql(container, "UPDATE pilot.live SET reply_senders='{}'")
        edit(screen, keys, "mail.yaml", mail("campus"))
        assert not sql(container, default)
        assert call("source_settings")["contexts"]["events"] == {
            **config_before,
            "description": "Conferences",
        }
        sql(container, SET_SENDERS)

    def reopened(_initial, screen, keys):
        inbox = wait_for(screen, "First request in the thread")
        assert "[events 2M 0T]" in inbox and "Slack #workshop" in inbox and "Slack @mira" in inbox
        assert "Slack thread unavailable" not in inbox
        keys("F12")
        wait_for(screen, "[prints 0M 0T]")
        keys("F11")
        wait_for(screen, "First request in the thread")
        keys("l", "G")
        wait_for(screen, "Last reply in the thread")
        keys("h", "j")
        wait_for(screen, "The rehearsal starts tomorrow")
        keys("A")
        edit(screen, keys, "slack.yaml", subscriptions("C789"), "Apply or clear staged choices")
        keys("Escape")
        wait_for(screen, "W Apply")
        keys(":clear", "Enter")
        after = edit(screen, keys, "slack.yaml", subscriptions("C789"))
        assert "Slack @mira" not in after and "Slack #workshop" in after
        keys("Space", "m", "cal", "Enter")
        agenda = wait_for(screen, "Room booking rehearsal")
        assert "caldav:talks" in agenda
        keys("Space", "m", "tri", "Enter")
        wait_for(screen, "First request in the thread")

        edit(screen, keys, "events.md", "Workshop planning\n")
        assert previous.read_text() == "Conferences\n"
        assert call("source_settings")["contexts"]["events"]["description"] == "Workshop planning"
        assert "archive@example.test" in settings(home)["config"]

    def shared_review(_initial, screen, keys):
        wait_for(screen, "First request in the thread")
        wait_for(screen, "! Sync 2m ago")
        keys(":sync", "Enter")
        wait_for(screen, "Pull or indexing failed")
        keys("Escape")
        recovered = int(time.time())
        call("mail_sync", report=dict(checked_at=recovered, last_success=recovered, ok=True, interval_seconds=120))
        view = wait_for(screen, "Sync <1m ago")
        assert "! Sync" not in view
        # A healthy IMAP pull must never clear a source account failure.
        bad = dict(host="a.example.test", checked_at=recovered, last_success=recovered - 90,
                   failure="authentication")
        good = dict(host="b.example.test", checked_at=recovered, last_success=recovered, failure=None)
        polls = dict(interval_seconds=90, accounts=[bad, good], problem=None)
        call("fetchmail", report=polls)
        wait_for(screen, "! Fetchmail  Sync <1m ago")
        generation = request(home, {"op":"changes"}, version=7)["result"]
        call("fetchmail", report=polls)
        assert request(home, {"op":"changes"}, version=7)["result"] == generation
        assert read(cli, "status")["live"]["fetchmail"] == dict(polls, ok=False)
        keys(":sync", "Enter")
        details = wait_for(screen, "Authentication failed")
        assert all(word in details for word in ("a.example.test", "b.example.test", "Last success")), details
        call("fetchmail", report=None)
        keys("r")
        details = wait_for(screen, "Monitor unavailable")
        assert "Last result OK" in details and "Authentication failed" in details
        keys("Escape")
        polls["accounts"][0] = dict(good, host=bad["host"])
        call("fetchmail", report=polls)
        assert read(cli, "list")["status"]["live"]["fetchmail"] == dict(polls, ok=True)
        wait_for(lambda: "" if "! Fetchmail" in (s := screen()) else s, "Sync <1m ago")
        keys(":add-context prints", "Enter", "W")
        wait_for(screen, "Apply 1 choice")
        keys("Enter")
        wait_for(screen, "[prints 1M 0T]")
        keys("A", "F11")
        wait_for(screen, "[events 1M 0T]")
        keys("A", "W")
        review = wait_for(screen, "Apply 2 choices · All contexts")
        assert review.count("Slack #workshop") == 2, review
        assert review.index("\n  events\n") < review.index("\n  prints\n"), review
        keys("Enter")
        wait_for(screen, "Briefing · All contexts")
        row = next(m for m in read(cli, "list")["messages"] if m["slack"]["conversation"] == "#workshop")
        assert row["seen"] and not row["triage_contexts"]
        assert row["reviewed_contexts"] == ["events", "prints"]

    with database(root, disposable=True) as (db, container):
        db = deploy(cli, db, container, base)
        with serve(cli, db, *options):
            descriptions = {p["name"]: f"Description of {p['name']}" for p in call("config")}
            call("seed_settings", descriptions=descriptions)
            # A fresh Maildir scan cannot mask a failed upstream IMAP pull.
            now = int(time.time())
            call("check", component="mail", ok=True)
            sync = dict(checked_at=now, last_success=now - 135, ok=False, interval_seconds=120)
            index = root / "index"
            index.mkdir()
            marker = index / "mrassistant-mail-sync.json"
            assert mail_sync(root) is None
            marker.write_text(json.dumps(dict(sync, diagnostic="local-only")))
            assert mail_sync(root) is None
            marker.write_text(json.dumps(sync))
            assert mail_sync(root) == sync
            call("mail_sync", report=mail_sync(root))
            assert read(cli, "list")["status"]["live"]["mail_sync"] == sync
            assert read(cli, "status")["live"]["mail_sync"] == sync
            assert request(home, {"op":"sync_details"}, version=7)["result"]["live"]["mail_sync"] == sync
            generation = request(home, {"op":"changes"}, version=7)["result"]
            call("mail_sync", report=sync)
            assert request(home, {"op":"changes"}, version=7)["result"] == generation
            call("mail_sync", report=dict(sync, last_success=now, ok=True))
            assert request(home, {"op":"changes"}, version=7)["result"] > generation
            sql(container, SET_SENDERS)
            call(
                "slack_catalog",
                **WORKSPACE,
                conversations=[
                    {"id": "C789", "label": "#workshop"},
                    {"id": "D012", "label": "@mira"},
                ],
            )
            initial = settings(home)["config"]
            assert "Description of prints" in initial
            terminal(home, binary, initial, configure, editor=editor)
            saved = settings(home)
            add_thread(
                call,
                "C789",
                "#workshop",
                1797000010,
                "First request in the thread",
                "projector " * 390,
                "Last reply in the thread",
            )
            add_thread(call, "D012", "@mira", 1797000020, "The rehearsal starts tomorrow")
            snapshot = read(cli, "list")
            assert all(m["triage_contexts"] == ["events"] for m in snapshot["messages"])
            assert any(
                m["slack"]["post_count"] == 3 and not m["slack"]["posts"]
                for m in snapshot["messages"]
            )
            today = snapshot["planning"]["today"]
            call(
                "account_calendar",
                account="talks",
                settings=call("source_settings")["calendar"]["talks"],
                events=[
                    {
                        "id": "test",
                        "title": "Room booking rehearsal",
                        "start": today + "T11:00",
                        "end": today + "T12:00",
                        "location": "Room 204",
                        "free": False,
                        "all_day": False,
                    }
                ],
            )
        with serve(cli, db, *options):
            call("seed_settings", descriptions={"prints": "Do not replace saved descriptions"})
            assert settings(home) == saved
            terminal(home, binary, initial, reopened, editor=editor)

            # Older clients may still archive and restore via the settings protocol.
            edited = settings(home)["config"]
            save(initial)
            assert "events" not in call("source_settings")["contexts"]
            assert not read(cli, "list")["messages"]
            save(edited)
            assert any(m["triage_contexts"] == ["events"] for m in read(cli, "list")["messages"])
            # The next worker heartbeat repopulates the cache after restart.
            now = int(time.time())
            marker.write_text(json.dumps(dict(sync, checked_at=now, last_success=now - 135)))
            call("mail_sync", report=mail_sync(root))
            terminal(home, binary, initial, shared_review)
            assert sql(container, "SELECT count(*) FROM pilot.flag_queue") == "0"
            assert not list(home.glob("mra-edit-*"))
    print(
        "Passed live configuration menu, YAML, sender rules, shared revision, restart and restore"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--deployment-base", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="mra-settings-", dir="/tmp") as name:
        rehearse(Path(name), args.binary.resolve(), args.deployment_base)
