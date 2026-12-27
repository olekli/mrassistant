"""Synchronize Seen only. No IMAP copies, deletes, moves, expunges or sends."""

import imaplib
import os
from pathlib import Path
import ssl
import time

from imap_seen import DuplicateMessageID, require_ok, set_seen
from mail_retention import account


class MissingMessageID(ValueError):
    """The local source has no usable Message-ID."""


def observed(client, validity, uids):
    require_ok(client.select("INBOX", readonly=True), "read-only INBOX")
    if int(client.response("UIDVALIDITY")[1][0]) != validity:
        raise ValueError("Remote UID validity changed")
    # Missing upstream messages do not imply a read or a deletion.
    unseen = set(
        map(int, require_ok(client.uid("SEARCH", None, "UNSEEN"), "unread")[0].split())
    )
    existing = set()
    for block in sorted({(uid - 1) // 30000 for uid in uids}):
        interval = f"{block * 30000 + 1}:{(block + 1) * 30000}"
        rows = require_ok(
            client.uid("SEARCH", None, "UID", interval, "UNDELETED"), "UID inventory"
        )
        existing.update(map(int, rows[0].split()))
    return {uid: uid not in unseen for uid in uids.intersection(existing)}


def apply(client, mailbox, entry):
    if not entry["external"]:
        raise MissingMessageID("Missing local Message-ID")
    if not entry["unique"]:
        raise DuplicateMessageID("Duplicate local Message-ID")
    if entry["uid"] not in mailbox.uids:
        raise ValueError("IMAP UID unavailable")
    mailbox.read(entry["key"], entry["fingerprint"])
    set_seen(
        client,
        entry["external"],
        entry["seen"],
        expected_uid=entry["uid"],
        validity=mailbox.validity,
    )


class Flags:
    def __init__(self, mailbox, writable=False):
        self.mailbox = mailbox
        self.writable = writable
        self.last = {}
        self.next_pull = 0

    def sync(self, call):
        if self.mailbox.validity is None:
            return False
        writes = call("flags") if self.writable else []
        if not writes and time.monotonic() < self.next_pull:
            return False
        receipt = os.environ.get("MRASSISTANT_IMPORT_RECEIPT")
        if receipt and not Path(receipt).is_file():
            return False
        cfg = account(Path(os.environ.get("MRASSISTANT_PRIMARY_CONFIG", self.mailbox.root / "mbsyncrc")))
        with imaplib.IMAP4_SSL(
            cfg["host"],
            int(cfg.get("port", 993)),
            timeout=30,
            ssl_context=ssl.create_default_context(cafile=cfg.get("certificatefile")),
        ) as client:
            client.login(cfg["user"], cfg["pass"])
            if time.monotonic() >= self.next_pull:
                current = observed(client, self.mailbox.validity, self.mailbox.uids)
                changes = [
                    {"uid": uid, "seen": seen}
                    for uid, seen in current.items()
                    if self.last.get(uid) != seen
                ]
                for pos in range(0, len(changes), 5000):
                    call("seen", rows=changes[pos : pos + 5000])
                self.last = current
                self.next_pull = time.monotonic() + 180
            for entry in writes:
                if entry not in call("flags"):
                    continue
                result = {"verified": False}
                try:
                    apply(client, self.mailbox, entry)
                except DuplicateMessageID:
                    result["exception"] = "duplicate"
                except MissingMessageID:
                    result["exception"] = "missing"
                except (ValueError, KeyError, OSError, imaplib.IMAP4.error):
                    pass  # All other failures remain retryable.
                else:
                    self.last[entry["uid"]] = entry["seen"]
                    result["verified"] = True
                call(
                    "flag_result",
                    id=entry["id"],
                    revision=entry["revision"],
                    **result,
                )
        return None
