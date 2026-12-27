"""Small synthetic IMAPS/SMTPS fixture. Only run inside a disposable, firewalled lab."""

import argparse
import collections
import datetime
from email.message import EmailMessage
import email.policy
import json
from pathlib import Path
import re
import secrets
import socketserver
import ssl
import threading
import time

COUNT = collections.Counter()
LOCK = threading.Lock()


def record(key):
    with LOCK:
        COUNT[key] += 1
        tmp = BASE / "counts.tmp"
        tmp.write_text(json.dumps(COUNT))
        tmp.replace(BASE / "counts.json")


def messages():
    n = int((BASE / "count").read_text())
    for i in range(1, n + 1):
        m = EmailMessage(policy=email.policy.SMTP)
        m["From"] = "lab@inbox.test" if i == 4 else "Fixture Sender <sender@inbox.test>"
        m["To"] = "owner@inbox.test"
        m["Subject"] = f"Synthetic #{i}"
        m["Message-ID"] = f"<item-{3 if i == 5 else i}@inbox.test>"
        m["Date"] = (
            "Wed, 01 Jan 2020 10:00:00 +0000"
            if i == 1
            else f"Sat, 26 Dec 2026 10:{i % 60:02}:00 +0000"
        )
        if i == 6:
            m["In-Reply-To"] = "<item-3@inbox.test>"
        m.set_content(f"Test message {i} for planning next week's seminar.")
        yield i, m.as_bytes(), (i == 2 or (BASE / f"seen-{i}").exists())


def match(n, key, total):
    for group in key.replace("*", str(total)).split(","):
        a, _, b = group.partition(":")
        if int(a) <= n <= int(b or a):
            return True
    return False


class Encrypted(socketserver.StreamRequestHandler):
    def setup(self):
        self.request.settimeout(30)
        self.request = TLS.wrap_socket(self.request, server_side=True)
        super().setup()

    def line(self, text):
        self.wfile.write(text.encode() + b"\r\n")


class Inbox(Encrypted):
    def handle(self):
        self.line("* OK fixture")
        signed = False
        writable = False
        data = []
        while raw := self.rfile.readline(32768):
            tag, cmd, *args = raw.decode().strip().split()
            cmd = cmd.upper()
            if cmd == "UID":
                cmd = "UID " + args.pop(0).upper()
            if not re.fullmatch(r"[A-Z ]{2,24}", cmd):
                return
            record(cmd)
            if cmd == "CAPABILITY":
                self.line("* CAPABILITY IMAP4rev1 UIDPLUS")
            elif cmd == "LOGOUT":
                self.line("* BYE")
                self.line(tag + " OK")
                return
            elif cmd == "LOGIN":
                signed = (
                    len(args) == 2
                    and args[0].strip('"') == "lab"
                    and args[1].strip('"') == PASSWORD
                )
                if not signed:
                    self.line(tag + " NO login")
                    continue
            elif not signed:
                self.line(tag + " BAD sign in first")
                continue
            elif cmd in ("SELECT", "EXAMINE"):
                writable = cmd == "SELECT"
                data = list(messages())
                validity = int((BASE / "validity").read_text())
                self.line("* FLAGS (\\Seen \\Answered \\Draft \\Deleted \\Flagged)")
                self.line(
                    "* OK [PERMANENTFLAGS (\\Seen \\Answered \\Draft \\Deleted \\Flagged)]"
                )
                self.line(f"* {len(data)} EXISTS")
                self.line("* 0 RECENT")
                self.line(f"* OK [UIDVALIDITY {validity}] valid")
                self.line(f"* OK [UIDNEXT {len(data) + 1}] next")
                self.line(
                    tag
                    + (" OK [READ-WRITE]" if writable else " OK [READ-ONLY]")
                    + " selected"
                )
                continue
            elif cmd == "LIST":
                self.line('* LIST (\\HasNoChildren) "/" "INBOX"')
            elif cmd in ("UID FETCH", "FETCH"):
                request = " ".join(args[1:]).upper()
                for n, payload, seen in data:
                    if not match(n, args[0], len(data)):
                        continue
                    out = ["UID " + str(n)]
                    if "FLAGS" in request:
                        out.append("FLAGS (" + ("\\Seen" if seen else "") + ")")
                    if "INTERNALDATE" in request:
                        out.append('INTERNALDATE "26-Dec-2026 10:00:00 +0000"')
                    if "RFC822.SIZE" in request:
                        out.append("RFC822.SIZE " + str(len(payload)))
                    if "BODY" in request:
                        if not "BODY.PEEK" in request:
                            record("implicit-seen")
                        if (BASE / "interrupt").exists():
                            record("interrupted")
                            return
                        fragment = re.search(r"BODY(?:\.PEEK)?(\[.*?\])", request)
                        label = fragment[1] if fragment else "[]"
                        if label != "[]":
                            payload = payload.partition(b"\r\n\r\n")[0] + b"\r\n\r\n"
                        out.append(f"BODY{label} {{{len(payload)}}}")
                        self.line(f"* {n} FETCH (" + " ".join(out))
                        self.wfile.write(payload)
                        self.line(")")
                    else:
                        self.line(f"* {n} FETCH (" + " ".join(out) + ")")
            elif cmd == "UID SEARCH":
                request = " ".join(args).upper()
                target = re.search(r"\bUID ([0-9:*]+)", request)
                ids = [
                    str(n)
                    for n, raw, seen in data
                    if ("UNSEEN" not in request or not seen)
                    and (not target or match(n, target[1], len(data)))
                    and (
                        "MESSAGE-ID" not in request
                        or ("<ITEM-" + str(3 if n == 5 else n) + "@INBOX.TEST>")
                        in request
                    )
                ]
                self.line("* SEARCH " + " ".join(ids))
            elif cmd == "UID STORE" and writable:
                if args.sample:
                    self.line(tag + " NO read-only sample")
                    continue
                for n, _, _ in data:
                    if match(n, args[0], len(data)):
                        p = BASE / f"seen-{n}"
                        if "+" in args[1]:
                            p.touch()
                        else:
                            p.unlink(missing_ok=True)
                data = list(messages())
            elif cmd in ("CHECK", "CLOSE", "NOOP"):
                pass
            else:
                record("unsupported")
                self.line(tag + " BAD unsupported")
                continue
            self.line(tag + " OK done")


class Sink(Encrypted):
    """No routing. Accept only synthetic envelopes under the fixture domain."""

    def handle(self):
        import base64
        import email.parser

        self.line("220 mail.inbox.test ready")
        authed = False
        envelope = []
        mode = "accept"
        while raw := self.rfile.readline(4096):
            cmd, _, arg = raw.strip().partition(b" ")
            cmd = cmd.upper()
            if cmd == b"EHLO":
                self.line("250-mail.inbox.test")
                self.line("250 AUTH PLAIN")
            elif cmd == b"QUIT":
                self.line("221 bye")
                return
            elif cmd == b"AUTH" and arg.startswith(b"PLAIN"):
                val = arg.partition(b" ")[2]
                if not val:
                    self.line("334 ")
                    val = self.rfile.readline(4096).strip()
                authed = base64.b64decode(val, validate=True).split(b"\0")[-2:] == [
                    b"lab",
                    PASSWORD.encode(),
                ]
                self.line(
                    "235 authenticated" if authed else "535 authentication failed"
                )
                record("smtp-auth" if authed else "smtp-denied")
            elif not authed:
                self.line("530 not authenticated")
            elif cmd == b"RSET":
                envelope = []
                self.line("250 reset")
            elif cmd in (b"MAIL", b"RCPT"):
                match = re.fullmatch(
                    rb"(FROM:|TO:)\s*<([a-z0-9._+-]+@inbox\.test)>(?: .*)?", arg, re.I
                )
                if not match:
                    self.line("550 synthetic recipients only")
                    continue
                addr = match[2].decode()
                if cmd == b"MAIL":
                    mode = (
                        (BASE / "delivery").read_text().strip()
                        if (BASE / "delivery").exists()
                        else "accept"
                    )
                    envelope = [addr]
                    record("smtp-attempt")
                elif mode == "reject":
                    self.line("550 rejected")
                    record("smtp-reject")
                    continue
                else:
                    envelope.append(addr)
                self.line("250 ok")
            elif cmd == b"DATA" and len(envelope) > 1:
                self.line("354 input")
                msg = bytearray()
                while line := self.rfile.readline(8192):
                    if line == b".\r\n":
                        break
                    msg.extend(line[1:] if line.startswith(b"..") else line)
                    if len(msg) > 2097152:
                        return
                else:
                    return
                mail = email.parser.BytesParser(policy=email.policy.SMTP).parsebytes(
                    bytes(msg)
                )
                # Store only synthetic assertions and simulated envelope addresses.
                with (BASE / "envelopes.jsonl").open("a") as out:
                    print(
                        json.dumps(
                            dict(
                                mode=mode,
                                addresses=envelope,
                                from_ok=mail["From"] == envelope[0],
                                cc_ok=mail["Cc"] == "copy@inbox.test",
                                to_ok=mail["To"] == "recipient@inbox.test",
                                bcc_hidden="Bcc" not in mail
                                and b"blind@inbox.test" not in msg,
                                body_ok=mail.get_content().strip()
                                == "Approved synthetic message.",
                            )
                        ),
                        file=out,
                    )
                record("smtp-data")
                if mode == "disconnect":
                    record("smtp-lost")
                    return
                record("smtp-accepted")
                self.line("250 accepted")
                envelope = []
            else:
                self.line("500 unsupported")


class Calendar(Encrypted):
    def handle(self):
        import base64
        import email.parser

        request = self.rfile.readline(4096)
        raw = bytearray()
        while (line := self.rfile.readline(8192)) and line != b"\r\n":
            raw.extend(line)
            if len(raw) > 16384:
                return
        headers = email.parser.BytesHeaderParser().parsebytes(bytes(raw))
        self.rfile.read(min(65536, int(headers.get("Content-Length", 0))))
        auth = "Basic " + base64.b64encode(("lab:" + PASSWORD).encode()).decode()
        if (
            request.strip() != b"REPORT /cal/ HTTP/1.1"
            or headers.get("Authorization") != auth
        ):
            self.line("HTTP/1.1 403 Forbidden")
            content = b""
            record("dav-denied")
        else:
            record("dav-report")
            start = (
                datetime.datetime.now(datetime.timezone.utc)
                + datetime.timedelta(days=1)
            ).date()
            text = f"""<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
<d:response><d:href>/cal/fixture.ics</d:href><d:propstat><d:prop><c:calendar-data>BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:fixture-1@inbox.test
SUMMARY:Example meeting
DTSTART:{start:%Y%m%d}T120000Z
DTEND:{start:%Y%m%d}T130000Z
END:VEVENT
END:VCALENDAR
</c:calendar-data></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>"""
            content = text.encode()
            self.line("HTTP/1.1 207 Multi-Status")
        self.line("Content-Type: application/xml")
        self.line("Content-Length: " + str(len(content)))
        self.line("Connection: close")
        self.line("")
        self.wfile.write(content)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request, client_address):
        record("disconnect")


def initialize(folder, host):
    import datetime as dt
    import ipaddress
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    folder.mkdir(mode=0o700, parents=True)
    (folder / "password").write_text(secrets.token_hex(18))
    (folder / "validity").write_text("7301")
    (folder / "count").write_text("0")
    now = dt.datetime.now(dt.timezone.utc)
    ca = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic inbox trust")])
    signer = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(ca.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=1))
        .not_valid_after(now + dt.timedelta(days=3))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
        .sign(ca, hashes.SHA256())
    )
    key = ec.generate_private_key(ec.SECP256R1())
    leaf = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)]))
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=1))
        .not_valid_after(now + dt.timedelta(days=2))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.IPAddress(ipaddress.ip_address(host)),
                    x509.DNSName("mail.inbox.test"),
                ]
            ),
            False,
        )
        .sign(ca, hashes.SHA256())
    )
    for path, cert in (("ca.pem", signer), ("cert.pem", leaf)):
        (folder / path).write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (folder / "key.pem").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )


if __name__ == "__main__":
    import os

    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--init", action="store_true")
    parser.add_argument(
        "--sample",
        action="store_true",
        help="Serve six read-only synthetic messages on IMAPS only, without SMTP or calendar",
    )
    args = parser.parse_args()
    BASE = args.folder.absolute()
    if args.sample:
        import ipaddress

        address = ipaddress.IPv4Address(args.bind)
        if (
            args.init
            or os.geteuid() == 0
            or not any(
                address in ipaddress.IPv4Network(cidr)
                for cidr in (
                    "127.0.0.0/8",
                    "10.0.0.0/8",
                    "172.16.0.0/12",
                    "192.168.0.0/16",
                )
            )
        ):
            parser.error(
                "Use an unprivileged account and an isolated private address for --sample"
            )
        if not BASE.exists():
            initialize(BASE, args.bind)
            (BASE / "count").write_text("6")
            (BASE / "sample").write_text(args.bind)
        if (BASE / "sample").read_text() != args.bind or (
            BASE / "count"
        ).read_text() != "6":
            parser.error("Choose a fresh sample directory for this address")
        if (BASE / "counts.json").exists():
            COUNT.update(json.loads((BASE / "counts.json").read_bytes()))
    if args.init:
        initialize(BASE, args.bind)
    else:
        PASSWORD = (BASE / "password").read_text()
        TLS = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        TLS.load_cert_chain(BASE / "cert.pem", BASE / "key.pem")
        if args.sample:
            with Server((args.bind, 1993), Inbox) as server:
                server.serve_forever()
            raise SystemExit
        with (
            Server((args.bind, 1993), Inbox) as server,
            Server((args.bind, 1465), Sink) as smtp,
            Server((args.bind, 1443), Calendar) as dav,
        ):
            for other in (smtp, dav):
                threading.Thread(target=other.serve_forever, daemon=True).start()
            server.serve_forever()
