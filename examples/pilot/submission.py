#!/usr/bin/env python3
"""Submit reviewed replies through a private, single-purpose socket."""

import argparse
import json
import os
import re
import shutil
import signal
import socket
import smtplib
import ssl
import subprocess
import threading
from email.message import EmailMessage
from email.policy import SMTP, EmailPolicy
from email.utils import formatdate
from pathlib import Path
from uuid import UUID

# Same exclusions as the service. LF and tab are allowed in the body only.
UNSAFE = re.compile(
    r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]"
)


def address(value, *, message_id=False):
    local, _, domain = value.partition("@")
    if (
        len(value) > 254
        or not re.fullmatch(r"[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+", local)
        or local.startswith(".")
        or local.endswith(".")
        or ".." in local
        or (not message_id and (local.startswith("-") or len(local) > 64))
        or not all(
            re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
            for label in domain.split(".")
        )
    ):
        raise ValueError("Invalid address or message ID")
    return value if message_id else local + "@" + domain.lower()


def accounts(config):
    """Only direct named accounts with a single fixed From are supported."""
    senders = {}
    account = None
    with config.open("rb") as stream:
        for raw in stream:
            parts = raw.split()
            if not parts or parts[0] not in (b"account", b"from"):
                continue
            if len(parts) != 2:
                raise ValueError("Unsupported account declaration")
            value = parts[1].decode("ascii")
            if parts[0] == b"account":
                if account or not re.fullmatch(r"[a-zA-Z0-9_.+@-]+", value):
                    raise ValueError("Expected fixed account")
                account = value
            else:
                sender = address(value)
                if (
                    not account
                    or any(c in value for c in "*?%")
                    or account in senders.values()
                    or sender in senders
                ):
                    raise ValueError("Ambiguous sending identity")
                senders[sender] = account
                account = None
    if account or not senders:
        raise ValueError("Missing sending identity")
    return senders


class ReplyPolicy(EmailPolicy):
    def fold_binary(self, name, value):
        # A long Message-ID must remain a literal atom. Otherwise Python can
        # turn it into multiple RFC 2047 encoded words, breaking threading.
        if name in ("In-Reply-To", "References", "Message-ID", "To", "Cc", "From"):
            return SMTP.clone(max_line_length=320).fold_binary(name, value)
        return super().fold_binary(name, value)


def serialize(row):
    if set(row) - {"cc", "bcc"} != {
        "id",
        "revision",
        "from",
        "to",
        "subject",
        "body",
        "parent",
        "references",
    }:
        raise ValueError("Invalid submission fields")
    sender = address(row["from"])
    recipient = address(row["to"])
    cc = row.get("cc", [])
    if not isinstance(cc, list) or len(cc) > 20:
        raise ValueError("Invalid Cc list")
    seen = {recipient.lower()}
    for copy in cc:
        if not isinstance(copy, str) or address(copy) != copy or copy.lower() in seen:
            raise ValueError("Invalid or duplicate Cc recipient")
        seen.add(copy.lower())
    bcc = row.get("bcc")
    if bcc is not None and (
        not isinstance(bcc, str) or address(bcc) != bcc or bcc.lower() in seen
    ):
        raise ValueError("Invalid or duplicate Bcc recipient")
    subject, body = row["subject"], row["body"]
    parent, refs = row["parent"], row["references"]
    if (
        str(UUID(row["id"])) != row["id"]
        or type(row["revision"]) is not int
        or row["revision"] <= 0
        or sender != row["from"]
        or recipient != row["to"]
        or "\n" in subject
        or "\t" in subject
        or UNSAFE.search(subject)
        or not 1 <= len(subject) <= 2000
        or not body.strip()
        or len(body.encode()) > 32768
        or UNSAFE.search(body)
        or not isinstance(refs, list)
        or len(refs) > 20
        or (parent is not None and refs[-1:] != [parent])
    ):
        raise ValueError("Invalid reply")
    mail = EmailMessage(policy=ReplyPolicy(linesep="\r\n"))
    mail["From"] = sender
    mail["To"] = recipient
    if cc:
        mail["Cc"] = ", ".join(cc)
        if [item.addr_spec for item in mail["Cc"].addresses] != cc:
            raise ValueError("Ambiguous Cc header")
    mail["Subject"] = subject
    if any(str(mail[key]) != row[key.lower()] for key in ("To", "From", "Subject")):
        raise ValueError("Ambiguous header")
    mail["Date"] = formatdate(usegmt=True)
    mail["Message-ID"] = f"<reply.{row['id']}@{sender.split('@')[1]}>"
    if parent is not None:
        mail["In-Reply-To"] = f"<{address(parent, message_id=True)}>"
    if refs:
        mail["References"] = " ".join(
            f"<{address(ref, message_id=True)}>" for ref in refs
        )
    # The string content manager appends a newline. Preserve the reviewed
    # text exactly apart from SMTP's required CRLF line separators.
    mail.set_content(
        body.replace("\n", "\r\n").encode(),
        maintype="text",
        subtype="plain",
        params={"charset": "utf-8"},
        cte="base64",
    )
    return mail.as_bytes()


class Sender:
    def __init__(self, directory, config):
        self.socket = str(directory / "sender.sock")
        self.config = config
        self.accounts = accounts(config)
        self.senders = list(self.accounts)

    def call(self, op, **args):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(10)
            sock.connect(self.socket)
            sock.sendall(json.dumps(dict(op=op, **args)).encode() + b"\n")
            with sock.makefile("rb") as stream:
                line = stream.readline(512 * 1024)
        if not line.endswith(b"\n"):
            raise ValueError("Incomplete sender frame")
        reply = json.loads(line)
        if set(reply) != {"result"}:
            raise ValueError("Sender request rejected")
        return reply["result"]

    def submit(self, row):
        try:
            account = self.accounts[row["from"]]
            message = serialize(row)
            if accounts(self.config) != self.accounts:
                raise ValueError("Sender configuration changed")
        except Exception:  # noqa: BLE001 - malformed MIME must not expose mail in logs
            return "unsent"
        # The blind copy belongs only in the SMTP envelope.
        recipients = [row["to"], *row.get("cc", [])]
        if row.get("bcc") is not None:
            recipients.append(row["bcc"])
        # Disable local aliases and logging even if enabled in the shared configuration.
        try:
            result = subprocess.run(
                [
                    "msmtp",
                    "-C",
                    self.config,
                    f"--account={account}",
                    f"--from={row['from']}",
                    "--auto-from=off",
                    "--set-from-header=off",
                    "--tls=on",
                    "--tls-certcheck=on",
                    "--tls-trust-file=system",
                    "--tls-fingerprint=",
                    "--tls-host-override=",
                    "--timeout=30",
                    "--logfile=",
                    "--syslog=off",
                    "--aliases=",
                    "--",
                    *recipients,
                ],
                input=message,
                check=False,
                timeout=60,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return "sent" if result.returncode == 0 else "unknown"
        except (OSError, subprocess.SubprocessError):
            return "unknown"

    def step(self):
        # Rust commits the once-only claim before returning it. A disconnect
        # after that point can lose a receipt, never trigger another attempt.
        row = self.call("next_submission", senders=self.senders)
        if row is None:
            return False
        outcome = self.submit(row)
        self.call(
            "submission_result",
            id=row["id"],
            revision=row["revision"],
            outcome=outcome,
        )
        return True


class DirectSender(Sender):
    """Submit one reviewed envelope. Never deliver to a subset of recipients.

    Before DATA there is no body on the wire. After DATA, only a final reply
    establishes an outcome. A lost connection never authorizes another try.
    """

    def __init__(self, directory, config):
        self.socket = str(directory / "sender.sock")
        self.config = config
        self.accounts = json.loads(config.read_bytes())
        if not 1 <= len(self.accounts) <= 32:
            raise ValueError("Invalid account count")
        for sender, cfg in self.accounts.items():
            if address(sender) != cfg["address"] or type(cfg["starttls"]) is not bool:
                raise ValueError("Unexpected account")
        self.senders = sorted(self.accounts)

    def submit(self, row):
        conn = None
        after_data = False
        try:
            cfg = self.accounts[row["from"]]
            message = serialize(row)
            if json.loads(self.config.read_bytes()) != self.accounts:
                return "unsent"
            recipients = [row["to"], *row.get("cc", [])]
            if row.get("bcc") is not None:
                recipients.append(row["bcc"])
            context = ssl.create_default_context(cadata=cfg["ca"])
            if cfg["starttls"]:
                conn = smtplib.SMTP(cfg["host"], cfg["port"], timeout=25)
                conn.ehlo()
                conn.starttls(context=context)
            else:
                conn = smtplib.SMTP_SSL(
                    cfg["host"], cfg["port"], timeout=25, context=context
                )
            conn.ehlo()
            conn.login(cfg["username"], cfg["password"])
            if conn.mail(row["from"])[0] != 250:
                return "rejected"
            for recipient in recipients:
                if conn.rcpt(recipient)[0] not in (250, 251):
                    return "rejected"
            after_data = True
            try:
                code, _ = conn.data(message)
            except smtplib.SMTPDataError as exc:
                code = exc.smtp_code
            if code == 250:
                return "sent"
            return "rejected" if 400 <= code < 600 else "unknown"
        except Exception:  # noqa: BLE001 - never disclose SMTP responses or mail data
            return "unknown" if after_data else "unsent"
        finally:
            # Do not let a failed QUIT turn a final SMTP answer into a lost receipt.
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", type=Path, required=True)
    transport = parser.add_mutually_exclusive_group(required=True)
    transport.add_argument(
        "--config", type=Path, help="Existing static msmtp configuration"
    )
    transport.add_argument(
        "--accounts", type=Path, help="Named TLS accounts staged by mractl"
    )
    args = parser.parse_args()
    os.umask(0o077)
    if args.config and not shutil.which("msmtp"):
        raise SystemExit("Sender transport unavailable")
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        sender = (
            DirectSender(args.dir, args.accounts)
            if args.accounts
            else Sender(args.dir, args.config)
        )
    except (OSError, ValueError):
        raise SystemExit("Sender configuration unavailable") from None
    delayed = False
    while not stop.is_set():
        try:
            sender.step()
            delayed = False
        except Exception:  # noqa: BLE001 - redact socket payloads and transport errors
            if not delayed:
                print("Sender socket unavailable", flush=True)
            delayed = True
        stop.wait(2)


if __name__ == "__main__":
    main()
