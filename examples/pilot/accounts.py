"""Read-only, credential-bound additional IMAP and CalDAV accounts.

The primary Maildir, SMTP and iCloud adapters never consume these credentials.
No secrets, raw MIME or provider diagnostics go through the worker socket.
"""

import base64
import datetime as dt
import hashlib
import http.client
import imaplib
import json
import os
import re
import ssl
import stat
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from icloud import events
from mailbox_source import fields
from reading import reading

from imap_seen import require_ok

UID_MAX = 2**32 - 1
FETCH_LIMIT = 4 * 1024 * 1024
REPORT_LIMIT = 16 * 1024 * 1024
REPORT = b"""<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
<d:prop><c:calendar-data/></d:prop>
<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT"/>
</c:comp-filter></c:filter></c:calendar-query>"""


def secret(directory, settings, kind, *, with_context=False):
    """Pin credentials to the approved identity and endpoint before opening a socket."""
    ref = settings["credential_ref"]
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}", ref):
        raise ValueError("Invalid credential reference")
    # Kubernetes Secret volumes use symlinks to generation directories.
    base = directory.resolve(strict=True)
    file = (base / ref).resolve(strict=True)
    if base == file or not file.is_relative_to(base):
        raise ValueError("Unexpected credential location")
    with os.fdopen(os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 16384:
            raise ValueError("Invalid credential file")
        data = json.loads(stream.read(16385))
    if kind == "mail":
        keys = ("address", "imap_host")
        if data.get("imap_port", 993) != settings.get("imap_port", 993):
            raise ValueError("Unapproved IMAP port")
        user = data.get("username", settings["address"])
    else:
        keys = ("username", "collection_url")
        user = settings["username"]
    if any(data[key] != settings[key] for key in keys):
        raise ValueError("Unapproved account or endpoint")
    password = data["password"]
    for field in (user, password):
        if not isinstance(field, str) or not field or not field.isprintable():
            raise ValueError("Invalid account credentials")
    if with_context:
        return (user, password), ssl.create_default_context(cadata=data.get("ca_pem"))
    return user, password


def resources(payload):
    # Reject partial snapshots and entity declarations rather than replacing
    # appointments with a successful-looking empty result.
    xml = payload.decode("utf-8-sig")
    if "<!DOCTYPE" in xml or "<!ENTITY" in xml:
        raise ValueError("Unexpected DTD")
    root = ET.fromstring(xml)
    if root.tag != "{DAV:}multistatus":
        raise ValueError("Expected DAV multistatus")
    for item in root:
        if item.tag != "{DAV:}response":
            raise ValueError("Unexpected CalDAV response")
        href = item.findtext("{DAV:}href")
        if not href or item.find("{DAV:}status") is not None:
            raise ValueError("Calendar resource unavailable")
        result = item.findall("{DAV:}propstat")
        if len(result) != 1 or (result[0].findtext("{DAV:}status") or "").split()[1:2] != ["200"]:
            raise ValueError("Calendar properties unavailable")
        ical = result[0].findtext("{DAV:}prop/{urn:ietf:params:xml:ns:caldav}calendar-data")
        if not ical or "BEGIN:VCALENDAR" not in ical or "END:VCALENDAR" not in ical:
            raise ValueError("Missing calendar data")
        yield {"id": hashlib.sha256(href.encode()).hexdigest(), "ical": ical}


def appointments(settings, credentials, zone, *, context=None):
    user, password = credentials
    url = urlsplit(settings["collection_url"])
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.fragment
        or url.query
        or not url.path.startswith("/")
        or ":" in user
    ):
        raise ValueError("Invalid collection")
    auth = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
    # HTTPSConnection has no automatic redirects or proxy authorization.
    client = http.client.HTTPSConnection(
        url.hostname, url.port or 443, timeout=30, context=context or ssl.create_default_context()
    )
    try:
        client.request(
            "REPORT",
            url.path,
            REPORT,
            {
                "Depth": "1",
                "Content-Type": "application/xml; charset=utf-8",
                "Authorization": f"Basic {auth}",
            },
        )
        response = client.getresponse()
        if response.status != 207:
            raise ValueError("Calendar read failed")
        body = response.read(REPORT_LIMIT + 1)
        if len(body) > REPORT_LIMIT:
            raise ValueError("Calendar snapshot too large")
    finally:
        client.close()
    return list(events(resources(body), zone, dt.datetime.now(zone).date()))


def fetch(client, uid):
    items = require_ok(
        client.uid("FETCH", str(uid), f"(UID FLAGS RFC822.SIZE BODY.PEEK[]<0.{FETCH_LIMIT}>)"),
        "read-only message",
    )
    data = [item for item in items if isinstance(item, tuple)]
    if len(data) != 1:
        raise ValueError("Expected one message")
    header, raw = data[0]
    # Some servers put FLAGS and UID after the literal.
    metadata = header + b" " + b" ".join(s for s in items if isinstance(s, bytes))
    if (
        re.findall(rb"\bUID (\d+)", metadata) != [str(uid).encode()]
        or b"FLAGS (" not in metadata
        or len(raw) > FETCH_LIMIT
    ):
        raise ValueError("Unexpected IMAP identity")
    size = int(re.search(rb"RFC822\.SIZE (\d+)", metadata)[1])
    if len(raw) != min(size, FETCH_LIMIT):
        raise ValueError("Incomplete IMAP literal")
    mail, parents = fields(raw, time.time())
    mail.update(
        seen=b"\\seen" in (flag.lower() for flag in imaplib.ParseFlags(metadata)),
        fingerprint=hashlib.sha256(raw).hexdigest(),
    )
    details = reading(raw, details=True, preview=True)
    body = details["rendered" if details["use_html"] else "plain"] or "[No text body]"
    if size > FETCH_LIMIT:
        body += "\n[Large message truncated. Open the original in your mail app.]"
    return {"uid": uid, "mail": mail, "parents": parents, "body": body, "details": details}


def inbox(settings, credentials, submit, *, context=None):
    with imaplib.IMAP4_SSL(
        settings["imap_host"],
        settings.get("imap_port", 993),
        timeout=30,
        ssl_context=context or ssl.create_default_context(),
    ) as client:
        client.login(*credentials)
        require_ok(client.select("INBOX", readonly=True), "read-only INBOX")
        validity = int(client.response("UIDVALIDITY")[1][0])
        last = int(client.response("UIDNEXT")[1][0]) - 1
        if not 0 < validity <= UID_MAX or not 0 <= last <= UID_MAX:
            raise ValueError("Invalid IMAP checkpoint")
        # A new account starts with the latest 50 UID slots. The state service
        # only accepts this baseline once, including across worker restarts.
        cursor = submit(validity=validity, initial=max(0, last - 50))
        if last <= cursor:
            return
        high = min(cursor + 5000, last)
        raw = require_ok(
            client.uid("SEARCH", None, "UID", f"{cursor + 1}:{high}", "UNDELETED"),
            "UID inventory",
        )
        uids = sorted(set(map(int, raw[0].split())))
        if any(not cursor < uid <= high for uid in uids):
            raise ValueError("Unexpected UID")
        for uid in uids[:25]:
            cursor = submit(validity=validity, delivery=fetch(client, uid))
        if len(uids) <= 25 and cursor < high:
            submit(validity=validity, through=high)


class Accounts:
    def __init__(self, directory, call, timezone="Europe/Berlin"):
        self.directory = Path(directory)
        self.call = call
        self.zone = ZoneInfo(timezone)
        self.calendars = {}

    def poll(self, config):
        failed = False
        active = set()
        for kind, field in (("mail", "mail"), ("calendar", "calendars")):
            subscribed = {
                name
                for context in config.get("contexts", {}).values()
                for name in context.get(field, [])
            }
            for name in sorted(subscribed):
                settings = config[kind][name]
                payload = {"account": name, "settings": settings}
                try:
                    if kind == "mail":
                        credentials, ctx = secret(self.directory, settings, kind, with_context=True)
                        inbox(
                            settings,
                            credentials,
                            lambda payload=payload, **args: self.call(
                                "account_mail", **payload, **args
                            ),
                            context=ctx,
                        )
                    else:
                        active.add(name)
                        old, due = self.calendars.get(name, (None, 0))
                        if old == settings and time.monotonic() < due:
                            continue
                        credentials, ctx = secret(self.directory, settings, kind, with_context=True)
                        rows = appointments(settings, credentials, self.zone, context=ctx)
                        self.call("account_calendar", **payload, events=rows)
                        self.calendars[name] = (settings, time.monotonic() + 900)
                except Exception:  # noqa: BLE001 - redact diagnostics and continue other accounts
                    failed = True
                    if kind == "calendar":
                        self.calendars.pop(name, None)
                        try:
                            self.call("account_calendar", **payload, events=None)
                        except (OSError, ValueError):
                            pass
        self.calendars = {k: v for k, v in self.calendars.items() if k in active}
        if failed:
            raise ValueError("One or more additional accounts were unavailable")
