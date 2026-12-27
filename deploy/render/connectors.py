"""Stage independently authenticated secondary sources and explicit SMTP identities."""

import imaplib
import ipaddress
from pathlib import Path
import re
import smtplib
import ssl
import sys
import http.client
from urllib.parse import urlsplit

from mail import hidden, host_name, mailbox, resolve, save
from store import ROOT, Error, need, atomic, obj, encode
from workloads import STATE, APP, gw, container, mount, empty, env


def options(command):
    def endpoint(p, port):
        p.add_argument("--host", required=True, help="Name on the TLS certificate")
        p.add_argument("--port", type=int, default=port)
        p.add_argument("--address", required=True)

    def login(p):
        p.add_argument("--login", required=True)
        p.add_argument("--password-file", type=Path)
        p.add_argument("--ca", type=Path, help="Dedicated trusted CA in PEM format")
        p.add_argument("--allow-private", action="store_true")

    smtp = command("smtp", "Manage sender accounts. Every submission needs approval.")
    sub = smtp.add_subparsers(dest="action", required=True)
    s = sub.add_parser("configure", help="Verify TLS and login without sending")
    endpoint(s, 465)
    login(s)
    s.add_argument(
        "--starttls",
        action="store_true",
        help="Require STARTTLS, normally with --port 587",
    )
    sub.add_parser("remove").add_argument("address")
    sub.add_parser("list")
    sub.add_parser("disable")
    extra = command(
        "account", "Stage credentials for the reader's additional subscriptions"
    )
    sub = extra.add_subparsers(dest="action", required=True)
    for k in ("imap", "caldav"):
        s = sub.add_parser(k)
        s.add_argument("reference")
        login(s)
        if k == "imap":
            endpoint(s, 993)
        else:
            s.add_argument(
                "--collection", required=True, help="HTTPS calendar collection URL"
            )
    sub.add_parser("slack", help="Verify one user token via auth.test").add_argument(
        "--token-file", type=Path
    )
    sub.add_parser("remove").add_argument("reference")
    sub.add_parser("list")


def endpoints(addresses, port):
    need(
        type(port) is int and 1 <= port <= 65535 and 1 <= len(addresses) <= 16,
        "Invalid destination",
    )
    return {
        "to": [gw.ip(str(ipaddress.IPv4Address(ip))) for ip in addresses],
        "ports": gw.ports(port),
    }


def dns():
    return {
        "to": [gw.peer("kube-system", {"k8s-app": "kube-dns"})],
        "ports": [dict(protocol="UDP", port=53), *gw.ports(53)],
    }


def username(value):
    need(re.fullmatch(r"[a-zA-Z0-9._+@%-]{1,254}", value), "Use a simple account login")
    return value


def trust(path):
    if path is None:
        return None
    data = path.read_text("ascii")
    need(
        len(data) < 65536 and "PRIVATE" not in data and "BEGIN CERTIFICATE" in data,
        "Supply only a public CA certificate",
    )
    ssl.create_default_context(cadata=data)
    return data


def refname(value):
    need(
        re.fullmatch(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?", value)
        and value != "slack-token",
        "Use a short lowercase credential reference. slack-token is reserved.",
    )
    return value


def verify_smtp(row, ctx):
    smtp = smtplib.SMTP if row["starttls"] else smtplib.SMTP_SSL
    with smtp(
        row["host"],
        row["port"],
        timeout=20,
        **({} if row["starttls"] else {"context": ctx}),
    ) as conn:
        conn.ehlo()
        if row["starttls"]:
            conn.starttls(context=ctx)
            conn.ehlo()
        conn.login(row["username"], row["password"])


def verify(site, a):
    # No account data or server responses are included in exception messages.
    sys.path[:0] = [str(ROOT / "examples/pilot"), str(ROOT / "src")]
    if a.action == "slack":
        from slack_source import request, SlackError

        token = hidden(a.token_file, "Slack user token")
        need(
            re.fullmatch(r"xoxp-[a-zA-Z0-9-]{8,4096}", token),
            "Expected a Slack user token",
        )
        addresses = resolve(site, "slack.com", 443)
        try:
            result = request(token, "auth.test")
            need(
                result.get("team_id") and result.get("user_id"),
                "Unidentified Slack user",
            )
        except (SlackError, OSError, http.client.HTTPException, ValueError):
            raise Error(
                "Slack auth.test failed. Verify the token and workspace."
            ) from None
        print("Verified Slack user and workspace. The reader chooses conversations.")
        return "slack-token", dict(
            kind="slack", token=token, addresses=addresses, port=443
        )
    name = refname(a.reference) if a.command == "account" else mailbox(a.address)
    data = dict(
        username=username(a.login), password=hidden(a.password_file, "Account password")
    )
    ca = trust(a.ca)
    ctx = ssl.create_default_context(cadata=ca)
    if a.action == "caldav":
        url = urlsplit(a.collection)
        need(
            url.scheme == "https"
            and url.hostname
            and url.path.startswith("/")
            and not (url.username is not None or url.fragment or url.query)
            and len(a.collection) < 2048
            and a.collection.isascii()
            and a.collection.isprintable(),
            "Use the full HTTPS collection URL without credentials or a query",
        )
        host, port = host_name(url.hostname), url.port or 443
        data.update(collection_url=a.collection)
    else:
        host, port = host_name(a.host.lower()), a.port
        data.update(address=mailbox(a.address))
    addresses = resolve(site, host, port, a.allow_private)
    try:
        if a.command == "smtp":
            need(
                "%" not in name, "Sender addresses cannot contain expansion characters"
            )
            row = dict(
                **data,
                host=host,
                port=port,
                starttls=a.starttls,
                addresses=addresses,
                ca=ca,
            )
            verify_smtp(row, ctx)
            print(
                "TLS and SMTP login verified. Nothing sent. No default account selected."
            )
            return name, row
        if a.action == "imap":
            data.update(imap_host=host, imap_port=port)
            with imaplib.IMAP4_SSL(host, port, timeout=20, ssl_context=ctx) as imap:
                imap.login(data["username"], data["password"])
                need(
                    imap.select("INBOX", readonly=True)[0] == "OK",
                    "Read-only INBOX unavailable",
                )
        else:
            from accounts import appointments
            from zoneinfo import ZoneInfo

            appointments(
                data,
                (data["username"], data["password"]),
                ZoneInfo(site.s["node"]["timezone"]),
                context=ctx,
            )
    except (
        OSError,
        imaplib.IMAP4.error,
        http.client.HTTPException,
        ValueError,
        smtplib.SMTPException,
    ):
        raise Error(
            "Account check failed. Verify the TLS host, port, authentication and permissions."
        ) from None
    if ca:
        data.update(ca_pem=ca)
    print(
        "Verified read-only access. Select the matching endpoint and credential_ref in Settings."
    )
    return name, dict(kind=a.action, values=data, port=port, addresses=addresses)


def command(site, kube, a):
    smtp = a.command == "smtp"
    mail = site.s["mail"]
    path = site.base / ("sender.json" if smtp else "features.json")
    records = obj(path, {})
    if a.action == "list":
        for key, row in sorted(records.items()):
            print(key, "SMTP" if smtp else row["kind"])
        if not records:
            print("No credentials staged.")
        return
    if a.action == "disable":
        records = {}
    elif a.action == "remove":
        name = mailbox(a.address) if smtp else a.reference
        need(name in records, "Unknown account")
        del records[name]
    else:
        key, row = verify(site, a)
        records[key] = row
        need(
            len(records) <= 32 and len(encode(records)) < 360000,
            "Too many or too large accounts",
        )
    if smtp:
        mail["smtp"] = "enabled" if records else "disabled"
    else:
        mail["extra"] = sorted(records)
    atomic(path, records)
    save(site)


def sending(w, control):
    records = obj(w.site.base / "sender.json")
    need(
        1 <= len(records) <= 32, "Set up at least one named account with smtp configure"
    )
    egress = [dns()]
    for sender, row in records.items():
        need(sender == mailbox(sender) == row["address"], "Unexpected sender mapping")
        host_name(row["host"])
        egress.append(endpoints(row["addresses"], row["port"]))
        username(row["username"])
        need(row["password"] and row["password"].isprintable(), "Invalid password")
    w.secret("smtp", {"accounts.json": encode(records)})
    w.volume("sender", empty("2Mi", True))
    c = container(
        w.site,
        "sender",
        "application",
        [
            "/usr/bin/tini",
            "--",
            "python3",
            "-IBu",
            "/opt/pilot/examples/pilot/submission.py",
            "--dir",
            "/sender",
            "--accounts",
            "/run/smtp/accounts.json",
        ],
        memory=160,
        request=20,
    )
    mount(c, "smtp", "/run/smtp", True)
    mount(c, "sender", "/sender")
    mount(control, "sender", "/sender")
    control["command"].extend(["--sender-dir", "/sender"])
    w.run.append(c)
    w.objects.append(gw.policy(STATE, "approved-smtp", APP, egress=egress))


def attach(w, control, worker):
    mail = w.site.s["mail"]
    if mail["smtp"] == "enabled":
        sending(w, control)
    if not mail["extra"]:
        return
    files = {}
    rules = [dns()]
    entries = obj(w.site.base / "features.json")
    for ref in mail["extra"]:
        row = entries[ref]
        if ref == "slack-token":
            need(row["kind"] == "slack", "Expected a Slack user token")
            files[ref] = row["token"]
        else:
            files[refname(ref)] = encode(row["values"])
        rules.append(endpoints(row["addresses"], row["port"]))
    w.secret("secondary", files)
    mount(worker, "secondary", "/accounts", True)
    env(worker, MRASSISTANT_SOURCE_STATE="/mail/source/index")
    w.objects.append(gw.policy(STATE, "secondary-sources", APP, egress=rules))
