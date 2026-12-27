"""Review one controlled message in mail_fixture.py and assert local persistence."""

import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reader
from desktop import Client, arguments, check


def sample(client):
    deadline = time.monotonic() + 120
    while True:
        data = client.cli("list")
        if len(data["messages"]) >= 6:
            break
        check(
            time.monotonic() < deadline,
            "Incomplete import. Check mail status and :sync.",
        )
        time.sleep(1)
    rows = {m["subject"]: m for m in data["messages"]}
    check(
        len(data["messages"]) == 6
        and set(rows) == {f"Synthetic #{i}" for i in range(1, 7)},
        "Expected the six distinct test messages only",
    )
    items = {i: rows[f"Synthetic #{i}"] for i in range(1, 7)}
    for i, row in items.items():
        check(
            row["id"].startswith("local-5-")
            if i == 5
            else row["id"] == f"item-{i}@inbox.test",
            "Wrong synthetic message identity or lost duplicate",
        )
    check(
        not items[1]["triage_contexts"]
        and not items[2]["triage_contexts"]
        and not items[1]["seen"]
        and items[2]["seen"],
        "Unexpected review status for old or read mail",
    )
    check(items[4]["from"] == "lab@inbox.test", "Missing note from the alias")
    check(items[6]["route"] != "thread", "Inherited from ambiguous Message-ID")
    for i in (4, 5, 6):
        row = items[i]
        check(
            not row["seen"] and not row["issue"] and row["triage_contexts"] == ["misc"],
            "Alias, duplicate or ambiguous reply missing from Triage",
        )
    return items[3], data["todos"]


def review(client, keys, see):
    screen = see("Undecided")
    check("Triage  1/4" in screen, "Expected four rows at startup")
    keys("a")
    screen = see("Mail · misc")
    check(
        "/6" in screen and all(f"Synthetic #{i}" in screen for i in range(1, 7)),
        "Incomplete history",
    )
    keys("u")
    screen = see("Triage  1/4")
    check(
        all(f"Synthetic #{i}" in screen for i in (3, 4, 5, 6))
        and all(f"Synthetic #{i}" not in screen for i in (1, 2)),
        "Unexpected Triage list",
    )
    for n in range(1, 5):
        if "Test message 3 for planning" in screen:
            break
        check(n < 4, "Could not select the synthetic message")
        keys("j")
        screen = see(f"Triage  {n + 1}/4")
    keys(":needs-action Record the seminar", "Enter")
    see("[Action]")
    for confirm in (False, True):
        keys(":apply", "Enter")
        screen = see("Apply 1 choice · misc")
        check(
            "needs-action Record the seminar" in screen
            and "Synthetic #3" in screen
            and "Enter apply" in screen,
            "Unexpected staged action",
        )
        check(not client.cli("list")["todos"], "Task created before confirmation")
        keys("Enter" if confirm else "Escape")
        see("Applied 1 choice" if confirm else "[Action]", 30)
    print("Verified the Mail and Triage lists, staging, cancellation and confirmation")


def main():
    args = arguments()
    client = Client(args)
    client.main(keep=True)
    try:
        row, tasks = sample(client)
        if args.review_sample:
            check(
                not tasks
                and not row["seen"]
                and not row["issue"]
                and row["triage_contexts"] == ["misc"],
                "Unexpected review or nonempty task list",
            )
            with tempfile.TemporaryDirectory(dir="/tmp") as name:
                reader.ui(
                    client,
                    Path(name),
                    modify=False,
                    populated=True,
                    exercise=lambda keys, see: review(client, keys, see),
                )
            row, tasks = sample(client)
        check(
            len(tasks) == 1 and tasks[0]["deadline"] == "2026-12-29",
            "Expected one task with a three-day deadline",
        )
        check(
            row["seen"]
            and not row["triage_contexts"]
            and row["issue"] == tasks[0]["key"],
            "Lost local decision or task link",
        )
        print(
            "Verified cutoff, read mail, self-mail, duplicate isolation, retained review and deadline"
        )
    finally:
        client.logout()


if __name__ == "__main__":
    main()
