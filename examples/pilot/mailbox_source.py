"""Read the existing Maildir and index without changing either of them."""

import datetime as dt
import email.errors
import email.header
import email.policy
import email.utils
import fcntl
import hashlib
import html.parser
import json
import os
import re
import socketserver
import stat
import subprocess
import threading
from email.parser import BytesHeaderParser, BytesParser
from pathlib import Path

from mail_retention import mapping
from reading import reading

UID = re.compile(r",U=([1-9][0-9]*)(?=[: ,]|$)")
MESSAGE_ID = re.compile(r"<([^<>\s\x00-\x1f]{1,998})>")


def line(value, limit=2000):
    value = str(value or "").encode("utf-8", "replace").decode()
    return " ".join(value.replace("\0", "").split())[:limit]


class Text(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.skip = 0
        self.text = []

    def handle_starttag(self, tag, attrs):
        if tag in {"head", "style", "script", "template"}:
            self.skip += 1
        if tag in {"p", "div", "br", "li", "tr", "h1", "h2"}:
            self.text.append("\n")

    def handle_endtag(self, tag):
        if tag in {"head", "style", "script", "template"} and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.text.append(data)


def decoded(raw):
    message = BytesParser(policy=email.policy.default).parsebytes(raw)
    part = message.get_body(preferencelist=("plain", "html"))
    if part is None:
        return "[No text body]"
    try:
        text = part.get_content(errors="replace")
    except (LookupError, UnicodeError):
        text = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
    if part.get_content_type() == "text/html":
        parsed = Text()
        parsed.feed(text)
        text = "\n".join(
            line(s, 100000) for s in "".join(parsed.text).splitlines() if s.strip()
        )
    text = "".join(
        c for c in text if c in "\n\t" or (c.isprintable() and c not in "\u202e\u202d")
    )
    if len(text.encode()) > 240000:
        return (
            text.encode()[:240000].decode("utf8", "ignore") + "\n[Long body truncated]"
        )
    return text


def model_text(body):
    """Exclude recognizable quoted history, signatures and reply blocks."""
    result = []
    for row in body.splitlines():
        stripped = row.strip()
        if re.match(
            r"^(--$|[- ]*(Original Message|Ursprüngliche Nachricht|Forwarded message)|"
            r"On .+ wrote:|Am .+ schrieb .+:|From: |Von: )",
            stripped,
            re.IGNORECASE,
        ):
            break
        if not stripped.startswith(">"):
            result.append(row)
    return "\n".join(result).strip()[:9000]


def fields(raw, mtime):
    # Malformed address phrases and obsolete Message-ID syntax can raise
    # inside headerregistry even with the permissive default policy. Keep
    # the original RFC header for just that field, never an invented ID.
    headers = BytesHeaderParser(policy=email.policy.default).parsebytes(raw[:262144])
    values = {}
    for key, value in headers.raw_items():
        values.setdefault(key.lower(), []).append(value)

    def header(key):
        try:
            return str(headers.get(key, ""))
        except (
            email.errors.MessageError,
            UnicodeError,
            ValueError,
            IndexError,
            TypeError,
            RecursionError,
        ):
            fallback = values[key.lower()][0]
            try:
                return str(
                    email.header.make_header(email.header.decode_header(fallback))
                )
            except (email.errors.MessageError, LookupError, UnicodeError, ValueError):
                return fallback

    try:
        date = email.utils.parsedate_to_datetime(header("Date"))
        if not date.tzinfo:
            date = date.replace(tzinfo=dt.timezone.utc)
        stamp = int(date.timestamp())
    except (ValueError, OverflowError, TypeError, OSError):
        stamp = int(mtime)
    mid = (
        MESSAGE_ID.fullmatch(line(values["message-id"][0]))
        if len(values.get("message-id", [])) == 1
        else None
    )
    ids = MESSAGE_ID.findall(line(header("In-Reply-To")))
    ids.extend(reversed(MESSAGE_ID.findall(line(header("References"), 16000))))
    parents = list(dict.fromkeys(ids))[:64]
    data = {
        field.lower(): line(header(field))
        for field in ("From", "To", "Cc", "Subject", "Date")
    }
    if len(values.get("from", [])) != 1:
        data["from"] = "[Ambiguous From]"
    data.update(id=mid[1] if mid else "", summary="", timestamp=stamp)
    return data, parents


def email_me(raw, mail):
    """Report receiver evidence, never a request to create a task.

    Only support receivers that prepend their own Authentication-Results
    before the first Received trace. Sender-supplied headers below that
    boundary, forwarded notes, and ambiguous origins are ordinary mail.
    """
    if not re.fullmatch(r"\[emailme\](?: .*)?", mail["subject"]) or not mail["id"]:
        return None
    try:
        headers = BytesHeaderParser(policy=email.policy.default).parsebytes(raw[:262144])
        names = [name.lower() for name in headers.keys()]
        if (
            any(names.count(k) != 1 for k in ("from", "to", "subject", "message-id"))
            or any(k in names for k in ("cc", "in-reply-to", "references"))
            or any(k.startswith("resent-") for k in names)
            or "received" not in names
            or names[: names.index("received")].count("authentication-results") != 1
        ):
            return None
        for field in ("From", "To"):
            value = headers[field]
            if value.defects or len(value.addresses) != 1:
                return None
        if headers["From"].addresses[0].addr_spec != "info@emailmeapp.net":
            return None
        # Match complete result clauses. A token in a comment, reason string
        # or unrelated passing signature cannot vouch for the app domain.
        auth = next(v for k, v in headers.raw_items() if k.lower() == "authentication-results")
        server, *checks = line(auth, 8192).lower().split(";")
        if not re.fullmatch(r"[a-z0-9.-]{1,253}", server):
            return None
        for method, field in (("dmarc", "from"), ("dkim", "d")):
            pattern = rf'\s*{method}=pass(?: \([^();]*\))? header\.{field}=(?:"emailmeapp\.net"|emailmeapp\.net)(?: |$)'
            if not any(re.match(pattern, check) for check in checks):
                return None
        text = model_text(decoded(raw))
        if text and text != "[No text body]":
            return {"authserv_id": server, "transcript": text}
    except (email.errors.MessageError, UnicodeError, ValueError, IndexError, TypeError, RecursionError):
        # Never strand the inbox on malformed optional evidence.
        pass
    return None


class IncompleteScan(ValueError):
    """Some files need a retry after the rest of the mailbox was captured."""


def index_identity(account):
    """Derive notmuch's user section from the same account as the pull channel."""
    if account is None:
        return ""
    primary = account["address"]
    aliases = account["aliases"]
    if not isinstance(aliases, list) or len(aliases) > 32:
        raise ValueError("Invalid mailbox aliases")
    # Avoid introducing key-file syntax or copying unrelated account settings.
    for address in [primary, *aliases]:
        if not isinstance(address, str) or not re.fullmatch(
            r"[a-zA-Z0-9._+%-]{1,64}@[a-zA-Z0-9.-]{1,253}", address
        ):
            raise ValueError("Invalid index address")
    others = "".join(f"{alias};" for alias in aliases if alias != primary)
    return f"[user]\nprimary_email={primary}\nother_email={others}\n"


class Mailbox:
    def __init__(self, root, adapter, *, account=None):
        self.root = Path(root)
        self.files = Path(os.getenv('MRASSISTANT_FILE_ROOT', self.root))
        self.inbox = self.root / "maildir/INBOX"
        self.paths = {}
        self.validity = None
        self.uids = set()
        self.config = Path(adapter) / "notmuch.ini"
        self.config.write_text(
            f"[database]\npath={self.root}/index\nmail_root={self.root}/maildir\n"
            + index_identity(account)
            + "[maildir]\nsynchronize_flags=false\n"
        )

    def matches(self, query):
        """Only fixed tag queries or an escaped literal phrase reach notmuch."""
        env = dict(os.environ, NOTMUCH_CONFIG=str(self.config))
        env.pop("NOTMUCH_DATABASE", None)
        raw = subprocess.check_output(
            [
                "notmuch",
                "search",
                "--format=json",
                "--exclude=false",
                "--output=messages",
                query,
            ],
            env=env,
            timeout=15,
            stderr=subprocess.DEVNULL,
        )
        return json.loads(raw)

    def locate(self):
        paths = {}
        for folder in ("new", "cur"):
            parent = self.inbox / folder
            if parent.is_symlink():
                raise ValueError("Unexpected Maildir")
            with os.scandir(parent) as entries:
                for file in entries:
                    if not file.is_file(follow_symlinks=False) or file.name.startswith(
                        "."
                    ):
                        continue
                    key = file.name.split(":2,", 1)[0]
                    if key in paths:
                        raise ValueError("Duplicate Maildir key")
                    paths[key] = Path(file.path)
        self.paths = paths

    def read(self, key, fingerprint=None, *, max_size=128 * 1024 * 1024):
        path = self.paths.get(key)
        if path is None or not path.exists():
            self.locate()
            path = self.paths[key]
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_size > max_size
            ):
                raise ValueError("Ambiguous mail source")
            data = stream.read()
        digest = hashlib.sha256(data).hexdigest()
        if fingerprint is not None and digest != fingerprint:
            raise ValueError("Mail fingerprint changed")
        return data, digest, info.st_mtime

    def body(self, key, fingerprint):
        return decoded(self.read(key, fingerprint)[0])

    def scan(self, call, policies):
        with (self.root / "mail-sync.lock").open("rb") as guard:
            fcntl.flock(guard, fcntl.LOCK_SH)
            state, pairs = mapping(self.inbox)
            receipt = {}
            if active := os.environ.get("MRASSISTANT_IMPORT_RECEIPT"):
                path = Path(active)
                receipt = json.loads(path.read_bytes())
                if (receipt["binding"] != os.environ["MRASSISTANT_PRIMARY_BINDING"]
                    or state["FarUidValidity"] != receipt["validity"]
                    or state.get("MaxPulledUid",0) < receipt["boundary"]):
                    raise ValueError("First import identity does not match the current pull")
            self.locate()
        validity = state["FarUidValidity"]
        inventory = call(
            "inventory",
            max_uid=receipt["boundary"] if receipt else state["MaxPulledUid"],
            validity=validity,
            classify_from=receipt["classify_from"] if receipt else (self.root / "classify-from").read_text().strip(),
            **({"binding":receipt["binding"]} if receipt else {}),
        )
        known = set(inventory["keys"])
        todo = []
        failures = 0
        committed = set()
        for key in self.paths:
            match = UID.search(key)
            remote = match and pairs.get(int(match[1]))
            if key in known:
                if remote:
                    committed.add(remote)
                continue
            if not remote:
                failures += 1
                continue
            todo.append((remote, key))
        tags = {}
        if any(uid <= inventory["boundary"] for uid, _ in todo):
            for policy in policies:
                name = policy["name"]
                for msg in self.matches(f"tag:ctx-{name}"):
                    tags.setdefault(msg, []).append(name)
        captured = 0
        batch = []

        def commit():
            nonlocal captured, failures
            if not batch:
                return
            try:
                captured += call("capture", rows=batch)["captured"]
                committed.update(entry["uid"] for entry in batch)
            except ValueError:
                # A single malformed header must not strand later mail.
                for entry in batch:
                    try:
                        captured += call("capture", rows=[entry])["captured"]
                        committed.add(entry["uid"])
                    except ValueError:
                        failures += 1
            batch.clear()

        for remote, key in sorted(todo):
            try:
                raw, digest, mtime = self.read(key)
                mail, parents = fields(raw, mtime)
                flags = self.paths[key].name.partition(":2,")[2]
                mail.update(fingerprint=digest, seen="S" in flags)
                note = email_me(raw, mail) if (not receipt or receipt["email_me"]) and remote > inventory["boundary"] and not parents else None
                batch.append(
                    {
                        "key": key,
                        "uid": remote,
                        "mail": mail,
                        "parents": parents,
                        "contexts": tags.get(mail["id"], []),
                        **({"email_me": note} if note else {}),
                    }
                )
            except (OSError, KeyError, ValueError, UnicodeError, IndexError, TypeError):
                failures += 1
            if len(batch) >= 180:
                commit()
        commit()
        # Flags caches each observed UID until its server state changes.
        # Publish one snapshot only after those rows are in the database,
        # including on a partial import with failed files still to retry.
        self.uids = committed
        self.validity = validity
        if failures:
            print(f"Mail import deferred {failures} sources", flush=True)
            raise IncompleteScan("Incomplete mail import")
        if not inventory["imported"]:
            call("imported")
        return captured


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, adapter, mailbox):
        path = Path(adapter) / "source.sock"
        if path.is_socket():
            path.unlink()
        self.mailbox = mailbox
        super().__init__(str(path), Handler)

    def start(self):
        threading.Thread(target=self.serve_forever, daemon=True).start()


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(15)
        mailbox = self.server.mailbox
        try:
            request = json.loads(self.rfile.readline(512 * 1024))
            if "reply_envelope" in request:
                # Imported here because replies also uses this module's
                # normalizers. The session itself has no Maildir access.
                from replies import reply_envelope

                key, fingerprint = request["reply_envelope"]
                if not fingerprint:
                    raise ValueError("Missing source fingerprint")
                result = reply_envelope(mailbox.read(key, fingerprint)[0])
            elif "attachments" in request:
                from mail_attachments import attachments

                result = attachments(mailbox, request["attachments"])
            elif set(request) == {"upload_snapshot"}:
                from session_uploads import snapshot

                result = snapshot(mailbox.files, request["upload_snapshot"])
            elif "uploads" in request:
                from session_uploads import uploads

                result = uploads(mailbox.files, request["uploads"])
            elif "correspondence" in request:
                from correspondence import correspondence

                result = correspondence(mailbox, request["correspondence"])
            elif "phrase" in request:
                phrase = request["phrase"]
                if not 0 < len(phrase) <= 1024 or not phrase.isprintable():
                    raise ValueError("Invalid archive search")
                result = mailbox.matches('"' + phrase.replace('"', '""') + '"')
            else:
                sources = request["sources"]
                if not 0 < len(sources) <= 64:
                    raise ValueError("Invalid projection size")
                result = []
                for key, fingerprint in sources:
                    try:
                        raw = mailbox.read(key, fingerprint)[0]
                        result.append(
                            reading(
                                raw,
                                request.get("details", False),
                                preview=request.get("preview") is True,
                            )
                        )
                    except (ValueError, OSError, KeyError, TypeError, UnicodeError):
                        result.append("[Original message unavailable or changed]")
            response = {"result": result}
        except Exception:  # noqa: BLE001 - never emit source data or provider diagnostics
            response = {"error": "Source unavailable"}
        self.wfile.write(json.dumps(response, ensure_ascii=False).encode() + b"\n")
