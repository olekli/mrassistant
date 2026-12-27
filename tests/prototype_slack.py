"""Drive the mixed Slack and email preview through the real terminal reader."""

import argparse
import tempfile
from pathlib import Path

from prototype_triage import terminal, wait_for
from fixture_slack import action_deadline, preview, samples


def deadlines(root):
    # Apply day is 18 Dec 2026 in the preview, independent of the message date.
    header = "Thu, 31 Dec 2026 23:30:00 -0500"
    for note, expected in (
        ("18th December", "2026-12-18"),
        ("by 17th of Dec.", "2027-12-17"),
        ("deadline 3rd Sept., 2028", "2028-09-03"),
        ("bis zum 1. März 2026 prüfen", "2026-03-01"),
        ("bis 22. Dez.", "2026-12-22"),
        ("until 29 Feb", "2028-02-29"),
        ("until 22nd Dec, no deadline", None),
        ("no deadline, actually until 22 DEC", "2026-12-22"),
        ("Check invoice dated 22nd Dec", "2027-01-03"),
        ("22nd Dec invoice", "2027-01-03"),
    ):
        assert action_deadline(header, note) == expected, note

    with preview(root, channels=("workshop", "programme", "garden")) as server:

        def apply(mid, line):
            decision = server.request(
                {
                    "op": "review",
                    "line": line,
                    "message_id": mid,
                    "revision": server.rows[mid]["revision"],
                    "request_id": str(server.generation),
                }
            )
            return server.todos[decision["issue"]].get("deadline")

        server.rows["booking"]["date"] = header
        assert apply("booking", "needs-action Check invoice dated 2026-12-10") == "2027-01-03"
        assert apply("booking", "needs-action by tomorrow") == "2027-01-03"
        assert apply("mention", "needs-action") == "2026-12-21"
        assert apply("garden", "needs-action Check invoice until 22nd Dec") == "2026-12-22"
        assert server.rows["garden"]["note"] == "Check invoice until 22nd Dec"
        assert apply("chairs", "needs-action Bitte bis 1.1.2027 klären") == "2027-01-01"
        assert apply("coffee", "needs-action 2026-12-30") == "2026-12-30"
        assert apply("reply", "needs-action by tomorrow, no deadline") is None
        assert apply("mira-dm", "needs-reply due today") is None
        count = len(server.todos)
        for invalid in ("by 2027-02-29", "until 29th Feb 2027", "until 31st April"):
            try:
                apply("dm", f"needs-action {invalid}")
            except ValueError as error:
                assert "Invalid deadline" in str(error)
            else:
                raise AssertionError("Invalid date accepted")
            assert not server.rows["dm"]["seen"] and len(server.todos) == count
        assert apply("dm", "needs-action by tomorrow") == "2026-12-19"


def configuration(root):
    path = root / "settings.toml"
    settings = """# Keep this comment
[contexts.events]
description = "Organise conferences"
mail = ["field", "office"]
calendars = ["team"]
slack = ["#workshop", "@mira"]

[contexts.pilot]
description = "Plan workshops"
mail = ["office"]
calendars = ["team"]
slack = ["#workshop"]

[mail.office]
address = "alex@example.test"
imap_host = "imap.example.test"
smtp_host = "smtp.example.test"
credential_ref = "office-login"

[mail.field]
address = "field@example.test"
imap_host = "mail.example.test"
smtp_host = "mail.example.test"
smtp_port = 587

[calendar.team]
username = "alex@example.test"
collection_url = "https://calendar.example.test/team/"
"""
    with preview(root, config=path) as server:

        def save(text, staged=(), **extra):
            req = {"op": "preview_contexts", "config": text, "generation": server.generation}
            return server.request({**req, "staged": list(staged), **extra})

        def reject(text, **kwargs):
            before, disk = server.request({"op": "list"}), path.read_text()
            try:
                save(text, **kwargs)
            except ValueError:
                assert server.request({"op": "list"}) == before and path.read_text() == disk
            else:
                raise AssertionError("Invalid configuration accepted")

        assert path.read_text() == server.context_config and path.stat().st_mode & 0o077 == 0
        snap = save(settings, staged=[["pilot", "mention"]])
        assert snap["context_config"] == path.read_text() == settings
        assert [p["name"] for p in snap["policies"]] == ["events", "pilot"]
        assert all("Briefing" in p["views"] for p in snap["policies"])
        rows = {r["id"]: r for r in snap["messages"]}
        for mid in ("booking", "mention"):
            assert set(rows[mid]["triage_contexts"]) == {"events", "pilot"}
        assert rows["mail-field"]["contexts"] == rows["mira-dm"]["contexts"] == ["events"]
        assert "field@example.test" in rows["mail-field"]["to"]
        # Scoped pages count each shared row once and retain the other
        # contexts' messages for Triage and linked tasks.
        assert snap["page"]["context_filter"] and "context" not in snap["page"]
        for context in ("events", "pilot"):
            scoped = server.request({"op": "archive", "context": context})
            page = scoped["page"]
            assert page["context"] == context and scoped["messages"] == snap["messages"]
            assert page["ids"] == [mid for mid, row in rows.items() if context in row["contexts"]]
            assert page["total"] == len(page["ids"])
            assert {"mention", "booking"} <= set(page["ids"])
        req = {"op": "archive", "query": "markers"}
        assert server.request(req)["page"]["ids"] == ["mira-dm"]
        assert server.request({**req, "context": "pilot"})["page"]["total"] == 0
        plan = snap["planning"]
        assert [e["calendar"] for e in plan["events"]] == ["team"]
        assert set(plan["calendars"][0]["contexts"]) == {"pilot", "events"}

        reject(settings, generation=server.generation - 1)
        reject(settings.replace('"#workshop", ', ""), staged=[["events", "mention"]])
        reject(
            settings.replace('["field", "office"]', '["office"]'), staged=[["events", "mail-field"]]
        )
        for original, invalid in (
            ("contexts.events", "contexts.briefing"),
            ("#workshop", "#unknown"),
            ("mail.field", "mail.missing"),
            ("calendar.team", "calendar.missing"),
            ("credential_ref", "password"),
            ("587", "65536"),
            ("https://", "https://user:secret@"),
            ("https://", "http://"),
        ):
            reject(settings.replace(original, invalid))

        server.request(
            {
                "op": "edit",
                "key": "PILOT-1",
                "revision": 1,
                "line": "note Kept",
                "request_id": "edit",
            }
        )
        archived = save('[contexts.events]\ndescription = "No subscriptions"\n')
        assert not archived["todos"] and not archived["planning"]["briefing"]
        assert not archived["planning"]["events"] and not archived["messages"]
        assert save(settings)["todos"][0]["note"] == "Kept"
        path.write_text(settings + "# external change\n")
        reject(settings.replace("conferences", "meetings"))

    with preview(root, config=path) as reopened:
        assert reopened.context_config == settings + "# external change\n"
        assert reopened.contexts["events"]["description"] == "Organise conferences"


def search(server, screen, keys):
    wait_for(screen, "Triage  1/7")
    keys("/Room booking", "Enter")
    view = wait_for(screen, "Match 1 of 1")
    assert "Triage  2/7" in view and "From:" in view
    keys("A", "l")
    wait_for(screen, "Do you have the spare key?")
    keys("//projector")
    view = wait_for(screen, "2 in Mail")
    assert "Global search" in view and "Arrange the projector" in view
    assert "Projector pickup" in view and "Do we need an adapter?" in view
    keys("Escape")
    assert "[Triage]" in wait_for(screen, "Do you have the spare key?")
    keys("h")
    assert "[Ack]" in wait_for(screen, "Triage  3/7")
    # Open a linked task, then a different mail result matching only the
    # body of a post. The server also returns many non-matching triage rows.
    keys("//PILOT-1", "Enter")
    view = wait_for(screen, "[Task]")
    assert "Arrange the projector" in view
    keys("//speakers")
    view = wait_for(screen, "1 in Mail")
    assert "Global search   1/1" in view and "Slack" in view
    keys("Enter")
    view = wait_for(screen, "Mail · pilot  1/1 ")
    assert "That works for the speakers." in view and "/speakers" in view
    keys("Escape")
    wait_for(screen, "/10 ")
    keys("//studio", "Enter")
    wait_for(screen, "[studio 0M 0T]")
    keys("//pilot", "Enter")
    view = wait_for(screen, "Triage  1/7")
    assert "[Ack]" in view and not server.reviews
    keys("j", "A")
    wait_for(screen, "Choice cleared")
    assert not server.reviews


def mixed(server, screen, keys):
    inbox = wait_for(screen, "Triage  1/7")
    assert "Slack #workshop" in inbox and "Slack DM" in inbox and "Room booking" in inbox
    assert "Coffee is ready" in inbox and "six folding chairs" in inbox
    assert "That works for the speakers." in inbox and "3 posts" in inbox
    assert "From:" not in inbox and "U Links" not in inbox and "projector" not in inbox
    keys("X")
    wait_for(screen, "Ignore sender is for email")
    keys("R", "Confirm the new slot", "Enter")
    email = wait_for(screen, "Triage  2/7")
    assert "From:" in email and "[Reply]" in email
    keys("A", ":assign-task PILOT-1", "Enter")
    view = wait_for(screen, "Triage  4/7")
    assert "[Ack]" in view and "[Link]" in view and "You  09:26" in view
    keys("W")
    view = wait_for(screen, "Apply 3 choices")
    assert "Slack review is local" in view and "Slack DM" in view
    assert not server.reviews and len(server.todos) == 1
    keys("Enter")
    wait_for(screen, "Applied 3 choices")
    assert server.rows["dm"]["issue"] == "PILOT-1"
    assert server.rows["mention"]["issue"] == "PILOT-2"
    assert server.rows["mention"]["note"] == "Confirm the new slot"
    assert server.rows["booking"]["seen"]

    keys("t")
    view = wait_for(screen, "Your note:")
    assert "Reply to Mira Klein in #workshop" in view and "Confirm the new slot" in view
    keys("gg", "l")
    view = wait_for(screen, "Tab tasks")
    assert "Projector pickup" in view and "Slack #workshop" in view and "Slack DM" in view
    keys("/adapter", "Enter")
    wait_for(screen, "Do we need an adapter?")
    keys("k")
    wait_for(screen, "The projector is ready for collection")
    keys("h", "a", "/speakers", "Enter")
    view = wait_for(screen, "Mail · pilot  1/1 ")
    assert "That works for the speakers." in view
    keys("Escape")
    wait_for(screen, "/10 ")
    keys("a")
    wait_for(screen, "Triage  1/4")
    keys("A", "x", "A", "A", "W")
    wait_for(screen, "Apply 4 choices")
    keys("Enter")
    view = wait_for(screen, "[Briefing]")
    assert "[pilot 0M 2T]" in view and "Briefing · All contexts · 2 tasks" in view
    assert "Reply to Mira Klein" in view and "Arrange the projector" in view
    assert server.rows["coffee"]["ignored"] and server.rows["chairs"]["reviewed"]


def edited(server, screen, keys):
    wait_for(screen, "Triage  1/7")
    keys("A", "k", "W")
    wait_for(screen, "Apply 1 choice")
    thread = server.rows["mention"]
    thread["slack"]["posts"][0]["text"] = "Could we change the day instead?"
    thread["revision"] += 1
    server.generation += 1
    keys("Enter")
    updated = wait_for(screen, "Triage changed")
    assert "change the day instead" in updated and "to the afternoon?" not in updated
    assert not server.reviews
    del server.rows["mention"]
    server.generation += 1
    keys("r")
    updated = wait_for(screen, "Triage  1/6")
    assert "Room 204 is reserved" in updated and "change the day instead" not in updated
    assert "staged until Apply" not in updated and not server.reviews


def settings(server, screen, keys):
    root = server.config_path.parent
    change = root / "next"
    previous = root / "previous"

    def edit(section, text, expect="Settings updated"):
        keys(":config", "Enter")
        wait_for(screen, "Mail Accounts")
        change.write_text(text)
        keys(section, "Enter")
        return wait_for(screen, expect)

    wait_for(screen, "Triage  1/7")
    keys(":config", "Enter", "contexts", "Enter")
    choices = wait_for(screen, "Add New Context")
    assert all(name in choices for name in server.contexts)
    assert "Remove" not in choices and "Rename" not in choices
    keys("Enter")
    wait_for(screen, "Context name")
    keys("events", "Enter")
    updated = wait_for(screen, "Settings updated")
    assert "events" in updated and "[pilot" in updated and "Triage  1/7" in updated
    assert list(server.contexts) == ["pilot", "studio", "personal", "events"]
    assert server.contexts["events"]["description"] == "events"

    # Existing contexts edit just their description, never the source mappings.
    change.write_text("Home.\n\nPrivate appointments and errands.\n")
    keys(":config", "Enter", "contexts", "Enter")
    wait_for(screen, "Add New Context")
    keys("personal", "Enter")
    wait_for(screen, "Settings updated")
    assert previous.read_text() == "Private appointments and errands.\n"
    assert (
        server.contexts["personal"]["description"] == "Home.\n\nPrivate appointments and errands."
    )
    assert server.contexts["events"]["description"] == "events"

    keys("Space", "c", "eve", "Enter")
    assert "[events" in wait_for(screen, "[Task]")
    keys("u")
    wait_for(screen, "Triage  0/0")
    before = server.context_config
    edit("slack", "contexts: [", "Invalid YAML")
    assert "#garden" in previous.read_text() and "imap_host" not in previous.read_text()
    assert server.context_config == before
    slack = """contexts:
  pilot: ['#workshop', '#programme', '@leo', '@mira']
  studio: []
  personal: []
  events: ['#garden']
"""
    change.write_text(slack)
    keys("Enter")
    assert "seedlings" in wait_for(screen, "Settings updated")
    assert previous.read_text() == "contexts: ["
    keys("A")
    removed = slack.replace("['#garden']", "[]")
    edit("slack", removed, "Apply or clear staged choices")
    assert server.contexts["events"]["slack"] == ["#garden"]
    keys("Escape")
    wait_for(screen, "W Apply")

    mail = """accounts:
  office:
    address: alex@example.test
    imap_host: imap.example.test
    smtp_host: smtp.example.test
    credential_ref: mail-office
  personal:
    address: me@example.test
    always_bcc: copy@example.test
  campus:
    address: alex@campus.example.test
    imap_host: mail.campus.example.test
default_senders: {events: me@example.test}
contexts: {pilot: [office], studio: [], personal: [], events: [campus]}
"""
    inbox = edit("mail", mail)
    assert "Sample email for campus" in inbox and "[Ack]" in inbox
    assert "mail-personal" not in server.rows
    keys(":clear", "Enter")
    assert "seedlings" not in edit("slack", removed)

    keys("a")
    archive = wait_for(screen, "Mail · events  1/1")
    assert "Sample email for campus" in archive and "Room booking" not in archive
    keys("/speakers", "Enter")
    wait_for(screen, "Mail · events  0/0")
    # A global Slack result switches to its owning context. On return the
    # unreviewed mail in events takes precedence over its remembered archive.
    keys("//speakers", "Enter")
    archive = wait_for(screen, "Mail · pilot  1/1")
    assert "That works for the speakers." in archive and "Sample email for campus" not in archive
    keys("Space", "c", "eve", "Enter")
    assert "Sample email for campus" in wait_for(screen, "Triage  1/1")
    keys("m")
    archive = wait_for(screen, "Mail · events  1/1")
    assert "Sample email for campus" in archive and "/speakers" not in archive
    keys("Space", "c", "per", "Enter")
    assert "[personal" in wait_for(screen, "[Task]")
    keys("m")
    archive = wait_for(screen, "Mail · personal  0/0")
    assert "Sample email for campus" not in archive and "Room booking" not in archive
    keys("Space", "c", "eve", "Enter")
    wait_for(screen, "Triage  1/1")
    keys("m")
    wait_for(screen, "Mail · events  1/1")

    calendars = """calendars:
  team:
    username: alex@example.test
    collection_url: https://calendar.example.test/alex/team/
    credential_ref: calendar-team
  talks:
    username: alex
    collection_url: https://calendar.example.test/alex/talks/
contexts: {pilot: [team], studio: [], personal: [], events: [talks]}
"""
    edit("calendars", calendars)
    keys("Space", "m", "cal", "Enter")
    agenda = wait_for(screen, "talks · Sample appointment")
    assert "team · Sample appointment" in agenda and "iCloud" not in agenda
    keys(":filter context:events", "Enter")
    assert "team · Sample appointment" not in wait_for(screen, "Calendar · events")
    assert server.config_path.read_text() == server.context_config
    assert 'always_bcc = "copy@example.test"' in server.context_config
    assert server.contexts["events"] == {
        "description": "events",
        "default_sender": "me@example.test",
        "mail": ["campus"],
        "slack": [],
        "calendars": ["talks"],
    }
    assert not list(root.glob("mra-edit-*"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    binary = parser.parse_args().binary.resolve()
    chosen = list(samples(channels=("garden",), dms=("mira",)))
    assert {row["id"] for row in chosen} == {"booking", "projector-mail", "garden", "mira-dm"}
    with tempfile.TemporaryDirectory(prefix="mra-settings-test-", dir="/tmp") as name:
        deadlines(Path(name))
        configuration(Path(name))
    for scenario in (search, mixed, edited, settings):
        with tempfile.TemporaryDirectory(prefix="mra-slack-test-", dir="/tmp") as name:
            root = Path(name)
            editor = root / "test editor"
            editor.write_text(
                """#!/usr/bin/env python3
import sys
from pathlib import Path
path = Path(sys.argv[1])
assert path.name in {"mail.yaml", "slack.yaml", "calendars.yaml", "personal.md"}
assert path.stat().st_mode & 0o077 == 0
assert path.parent.stat().st_mode & 0o077 == 0
root = Path.home()
(root / "previous").write_text(path.read_text())
path.write_text((root / "next").read_text())
"""
            )
            editor.chmod(0o700)
            with preview(
                root, config=root / "settings.toml" if scenario == settings else None
            ) as server:
                terminal(root, binary, server, scenario, editor=editor)
            assert not (root / "state.sock").exists()
    print("Passed mixed triage, task links, search, Briefing, settings, subscriptions and Calendar")


if __name__ == "__main__":
    main()
