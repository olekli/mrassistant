"""Private mail_fixture.py tests only. Never submit to a routable recipient."""

from pathlib import Path
import sys
import json
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import desktop
from desktop import check
from interaction import encode, wait, exercise

COPY = "copy@inbox.test"
EXPECTED = {"accept": "sent", "reject": "ready", "disconnect": "unknown"}
HIDDEN = "blind@inbox.test"
IDENTITY = "owner@inbox.test"
RECIPIENT = "recipient@inbox.test"


def test(run, mode):
    def rpc(op, deny=False, **args):
        with run.connection("state") as sock:
            sock.sendall(encode(dict(version=7, request=dict(op=op, **args))))
            response = json.loads(sock.makefile().readline())
        check(
            ("error" in response) == deny,
            "Unexpected result for " + op + " " + str(args.get("action", "")),
        )
        return response.get("result")

    def rows():
        return {r["subject"]: r for r in rpc("outbox", context="misc")}

    settings = rpc("get_settings")
    config = settings["config"]
    if mode == "accounts":
        check(
            "mail.fixture" not in config and "calendar.fixture" not in config,
            "Existing subscription",
        )
        # Only the operator can grant access to this test-only host.
        config += """
[contexts.trials]
description = "Controlled synthetic calendar and mail"
mail = ["fixture"]
calendars = ["fixture"]

[mail.fixture]
address = "reader@inbox.test"
imap_host = "192.0.2.1"
imap_port = 1993
credential_ref = "lab-imap"

[calendar.fixture]
username = "lab"
collection_url = "https://192.0.2.1:1443/cal/"
credential_ref = "lab-dav"
"""
        import ipaddress, os

        host = ipaddress.ip_address(os.environ["MAIL_FIXTURE_IP"])
        check(host.is_private and host.version == 4, "Use only a private lab address")
        rpc(
            "save_settings",
            revision=settings["revision"],
            config=config.replace("192.0.2.1", str(host)),
        )
        print("Saved subscriptions using credential references only")
        return
    if mode == "verify":
        got = rows()
        for case in ("accept", "reject", "disconnect"):
            row = got["Checked envelope " + case]
            expected = EXPECTED[case]
            check(
                row["reply"]["state"] == expected, "Wrong persisted state after restart"
            )
            check(row["reply"]["bcc"] == HIDDEN, "Lost exact BCC")
        print("Verified accepted, refused and lost-receipt states after restart")
        return
    subject = "Checked envelope " + mode

    def draft():
        return rows()[subject]

    def edit(action, deny=False, **args):
        row = draft()
        return rpc(
            "draft",
            id=row["reply"]["id"],
            revision=row["revision"],
            request_id=str(uuid.uuid4()),
            action=action,
            deny=deny,
            **args,
        )

    r = draft()
    check(
        r["reply"]["state"] == "ready" and not r["from"],
        "New mail must have no selected account",
    )
    check(
        sorted(r["reply"]["senders"]) == [IDENTITY, "team@inbox.test"],
        "Unexpected sending accounts",
    )
    if "always_bcc" not in config:
        rpc(
            "save_settings",
            revision=settings["revision"],
            config=config
            + f'\n[mail.archive]\naddress = "{IDENTITY}"\nalways_bcc = "{HIDDEN}"\n',
        )
    edit("send", deny=True)
    edit("from", body=IDENTITY)
    edit("cc", cc=[COPY])
    edit("send", deny=True, cc=[COPY])
    edit("send", deny=True, bcc=HIDDEN)
    sent = draft()
    review = sent["reply"]
    check(
        sent["from"] == IDENTITY
        and sent["to"] == RECIPIENT
        and sent["cc"] == COPY
        and review["bcc"] == HIDDEN
        and review["body"] == "Approved synthetic message."
        and review["state"] == "ready"
        and sent["contexts"] == ["misc"],
        "Envelope, body or context changed",
    )
    payload = dict(
        id=review["id"],
        revision=sent["revision"],
        cc=[COPY],
        bcc=HIDDEN,
        request_id=str(uuid.uuid4()),
        action="send",
    )
    result = rpc("draft", **payload)
    check(
        result["state"] == "queued" and rpc("draft", **payload) == result,
        "Idempotent approval failed",
    )
    wait(
        lambda: draft()["reply"]["state"] == EXPECTED[mode],
        "No final receipt",
    )
    if mode == "reject":
        check("SMTP refused" in draft()["reply"]["problem"], "Unclear refusal")
        rpc("draft", deny=True, **dict(payload, request_id=str(uuid.uuid4())))
    else:
        edit("send", deny=True, cc=[COPY], bcc=HIDDEN)
    print("Verified explicit From, CC, BCC, one approval and no automatic retry", mode)


if __name__ == "__main__":
    a = desktop.arguments()
    check(
        a.delivery is not None and desktop.ORIGIN == "https://assistant.test",
        "Use the isolated fixture",
    )
    exercise(a, lambda transport: test(transport, a.delivery))
