"""Set one INBOX message's Seen flag using verified IMAPS."""
from email.parser import BytesHeaderParser
import imaplib
import json
from pathlib import Path
import re
import ssl
import sys


class DuplicateMessageID(ValueError):
    """Multiple mailbox entries share an exact Message-ID."""


def require_ok(result, operation):
    status, data = result
    if status != "OK":
        raise ValueError(f"IMAP server refused {operation}")
    return data


def set_seen(client, message_id, seen, *, expected_uid=None, validity=None):
    require_ok(client.select("INBOX"), "INBOX selection")
    if validity is not None and int(client.response("UIDVALIDITY")[1][0]) != validity:
        raise ValueError("remote UID validity changed")
    # IMAP HEADER search is a substring search. Check the actual header before writing.
    target = f"<{message_id}>"
    term = '"' + target.replace("\\", "\\\\").replace('"', '\\"') + '"'
    hits = require_ok(client.uid("SEARCH", None, "HEADER", "Message-ID", term), "UID search")
    matches = []
    for uid in hits[0].split():
        if not re.fullmatch(rb"[1-9][0-9]*", uid):
            raise ValueError("invalid IMAP UID")
        parts = require_ok(client.uid("FETCH", uid, "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])"),
                           "Message-ID lookup")
        for part in parts:
            if isinstance(part, tuple):
                headers = BytesHeaderParser().parsebytes(part[1])
                if [value.strip() for value in headers.get_all("Message-ID", [])] == [target]:
                    matches.append(uid)
    if len(set(matches)) > 1:
        raise DuplicateMessageID("multiple matching Message-IDs in the remote INBOX")
    if len(matches) != 1:
        raise ValueError("expected exactly one matching Message-ID in the remote INBOX")
    uid = matches[0]
    if expected_uid is not None and int(uid) != expected_uid:
        raise ValueError("INBOX identity mismatch")
    require_ok(client.uid("STORE", uid, "+FLAGS.SILENT" if seen else "-FLAGS.SILENT", r"(\Seen)"),
               "read flag update")
    rows = require_ok(client.uid("FETCH", uid, "(UID FLAGS)"), "read flag verification")
    for row in rows:
        if isinstance(row, bytes) and re.search(rb"\bUID " + uid + rb"\b", row, re.I):
            flags = re.search(rb"\bFLAGS \(([^)]*)\)", row, re.I)
            if flags and ((rb"\seen" in flags[1].lower().split()) == seen):
                return
    raise ValueError("server did not confirm the requested read flag; retry the command")


def main():
    root, message_id, state = sys.argv[1:]
    root = Path(root)
    config = json.loads((root / "imap-flags.json").read_text())
    password = (root / "imap.password").read_text().rstrip("\r\n")
    with imaplib.IMAP4_SSL(config["host"], config.get("port", 993), timeout=30,
                           ssl_context=ssl.create_default_context()) as client:
        client.login(config["user"], password)
        set_seen(client, message_id, state == "read")


if __name__ == "__main__":
    try:
        main()
    except (OSError, EOFError, ValueError, KeyError, imaplib.IMAP4.error) as error:
        sys.exit(f"Cannot set IMAP read status: {error}")
