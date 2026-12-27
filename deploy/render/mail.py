"""One-way IMAPS setup, a frozen first-pull receipt and explicit activation."""

import datetime as dt
import getpass
import imaplib
import ipaddress
import json
from pathlib import Path
import re
import shutil
import socket
import sys

import yaml

from store import DEPLOY, ROOT, Error, need, atomic, read, obj, digest, encode
from workloads import STATE, APP, container, empty, env, mount, gw

SCRIPT = "/opt/pilot/examples/pilot/primary_sync.py"


def options(p):
    cmds = p.add_subparsers(dest="action", required=True)
    setup = cmds.add_parser("configure", help="Verify IMAPS and stage only the preview")
    setup.add_argument("--address", required=True)
    setup.add_argument("--alias", action="append", default=[])
    setup.add_argument("--host", required=True)
    setup.add_argument("--port", default=993, type=int)
    setup.add_argument("--login", required=True)
    setup.add_argument("--password-file", type=Path)
    setup.add_argument("--ca", type=Path)
    setup.add_argument(
        "--allow-private",
        action="store_true",
        help="Allow this explicitly private IMAPS endpoint",
    )
    window = setup.add_mutually_exclusive_group(required=True)
    window.add_argument("--new-only", action="store_true")
    window.add_argument(
        "--history-from", type=dt.date.fromisoformat, metavar="YYYY-MM-DD"
    )
    cmds.add_parser(
        "preview", help="Inspect the successful first pull without importing it"
    )
    approve = cmds.add_parser(
        "commit", help="Pin the preview, then plan and apply to import"
    )
    approve.add_argument("--accept", required=True)
    reconnect = cmds.add_parser(
        "reconnect",
        help="Verify the original account before rotating its password or resuming after recovery",
    )
    reconnect.add_argument("--password-file", type=Path)
    reconnect.add_argument("--ca", type=Path)
    reconnect.add_argument("--allow-private", action="store_true")
    seen = cmds.add_parser(
        "seen", help="Keep Seen decisions local or preview future write-back"
    )
    seen.add_argument("mode", choices=("status", "local", "future", "replay"))
    seen.add_argument("--uid", type=int)
    seen.add_argument("--accept")
    cmds.add_parser("status")
    cmds.add_parser("sync", help="Request a pull on the next worker tick")
    cmds.add_parser(
        "reindex", help="Re-scan existing local mail without changing the boundary"
    )


def save(site):
    atomic(site.base / "site.yaml", yaml.safe_dump(site.s, sort_keys=False).encode())
    print("Next run plan, inspect it and apply the reviewed plan.")


def mailbox(value):
    need(
        re.fullmatch(r"[a-zA-Z0-9._+%-]{1,64}@[a-zA-Z0-9.-]{1,253}", value)
        and ".." not in value
        and "." in value.split("@")[-1],
        "Supply one bare mailbox address",
    )
    return value.lower()


def host_name(host):
    need(
        len(host) <= 253
        and "." in host
        and all(
            re.fullmatch(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?", label)
            for label in host.split(".")
        ),
        "Supply a plain IPv4 address or host name",
    )
    return host


def resolve(site, host, port, allow_private=False):
    need(type(port) is int and 1 <= port <= 65535, "Invalid endpoint port")
    addresses = sorted(
        {
            r[4][0]
            for r in socket.getaddrinfo(
                host_name(host), port, socket.AF_INET, socket.SOCK_STREAM
            )
        }
    )
    need(1 <= len(addresses) <= 16, "Expected one to sixteen IPv4 addresses")
    c = site.s["cluster"]
    for ip in map(ipaddress.IPv4Address, addresses):
        need(
            not (
                ip.is_link_local
                or ip.is_unspecified
                or ip.is_loopback
                or ip.is_multicast
                or ip.is_reserved
            )
            and not any(
                ip in ipaddress.ip_network(c[k]) for k in ("podCIDR", "serviceCIDR")
            )
            and (ip.is_global or allow_private)
            and (str(ip), port) != (c["api"], c["apiPort"]),
            "Refusing this endpoint. For a trusted private mailbox use --allow-private.",
        )
    return addresses


def hidden(path, label):
    if path:
        raw = read(path).decode().removesuffix("\n")
    else:
        need(
            sys.stdin.isatty(),
            "Supply an owner-only password file or use a private terminal",
        )
        raw = getpass.getpass(label + ": ")
    need(1 <= len(raw) <= 1024 and raw.isprintable(), "Use a printable credential")
    return raw


def validate(config):
    need(
        set(config)
        == {
            "address",
            "aliases",
            "host",
            "port",
            "login",
            "classify_from",
            "new_only",
            "validity",
            "identity",
            "addresses",
            "retention",
        },
        "Unexpected primary configuration",
    )
    for address in [config["address"], *config["aliases"]]:
        mailbox(address)
    host_name(config["host"])
    need(
        isinstance(config["new_only"], bool)
        and config["retention"] == "keep"
        and 1 <= config["port"] <= 65535
        and 0 < config["validity"] < 2**32,
        "Invalid primary setup",
    )
    need(
        1 <= len(config["login"]) <= 254 and config["login"].isprintable(),
        "Invalid IMAP login",
    )
    need(
        config["new_only"] == (config["classify_from"] == "9999-12-31")
        and dt.date.fromisoformat(config["classify_from"]),
        "Invalid import window",
    )
    for address in config["addresses"]:
        ipaddress.IPv4Address(address)
    need(
        config["identity"] == account_id(config),
        "Mailbox identity changed. Reconcile the original account before proceeding.",
    )


def account_id(config):
    return digest(
        {
            k: config[k]
            for k in (
                "address",
                "aliases",
                "host",
                "port",
                "login",
                "validity",
                "new_only",
                "classify_from",
            )
        }
    )


def configure(site, a):
    path = site.base / "primary.json"
    need(
        not path.exists() and site.s["mail"]["primary"] == "disabled",
        "A primary mailbox is already bound. Use rotation or isolated recovery.",
    )
    host = host_name(a.host.lower())
    aliases = sorted({mailbox(v) for v in a.alias})
    date = "9999-12-31" if a.new_only else a.history_from.isoformat()
    need(
        a.new_only or 1970 <= a.history_from.year <= 9998,
        "Use a supported UTC start date",
    )
    need(
        1 <= len(a.login) <= 254 and a.login.isprintable() and len(aliases) <= 32,
        "Invalid login or alias count",
    )
    cfg = dict(
        address=mailbox(a.address),
        aliases=aliases,
        host=host,
        port=a.port,
        login=a.login,
        classify_from=date,
        new_only=a.new_only,
        retention="keep",
        addresses=resolve(site, host, a.port, a.allow_private),
    )
    secret = hidden(a.password_file, "IMAP password")
    sys.path.insert(0, str(ROOT / "examples/pilot"))
    from primary_sync import examine

    try:
        info = examine(cfg, secret, a.ca)
    except (OSError, ValueError, imaplib.IMAP4.error):
        raise Error(
            "IMAPS verification failed. Check hostname, CA, port and credentials."
        ) from None
    cfg.update(validity=info["validity"])
    cfg.update(identity=account_id(cfg))
    validate(cfg)
    # The generated channel must parse back to exactly the same identity.
    if a.ca:
        atomic(site.base / "primary-ca.pem", a.ca.read_bytes())
    atomic(site.base / "primary-password", secret.encode())
    atomic(path, cfg)
    site.s["mail"]["primary"] = "preview"
    print(
        "Verified",
        cfg["address"],
        "· INBOX",
        info["count"],
        "messages · estimated bytes",
        info["bytes"] if info["bytes"] is not None else "unknown",
    )
    if site.s["profile"] != "existing":
        print("Free K3s disk", shutil.disk_usage("/var/lib/rancher/k3s").free, "bytes")
    print(
        "The entire INBOX will be copied locally. Expiry is off. Deleting a local copy cannot delete a remote message."
    )
    print(
        "Filing starts",
        "with arrivals after the frozen preview"
        if a.new_only
        else "at " + date + " 00:00 UTC",
        "after explicit commit.",
    )
    save(site)


def quoted(text):
    need(0 < len(text) <= 1024 and text.isprintable(), "Invalid mbsync input")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def mbsync(cfg, password, ca):
    trust = (
        'SystemCertificates no\nCertificateFile "/run/primary/ca.pem"\n' if ca else ""
    )
    return f"""IMAPAccount primary
Host {quoted(cfg["host"])}
Port {cfg["port"]}
User {quoted(cfg["login"])}
Pass {quoted(password)}
SSLType IMAPS
{trust}
IMAPStore remote
Account primary

MaildirStore local
Path ~/maildir/
Inbox ~/maildir/INBOX
SubFolders Verbatim

Channel inbox
Far :remote:INBOX
Near :local:INBOX
Create Near
Remove None
Expunge None
Sync PullNew
SyncState *
"""


def attach(w, control, worker):
    site = w.site
    s = site.s
    mail = s["mail"]
    env(
        control,
        MRASSISTANT_FILING="manual"
        if s["models"]["background"] == "off" and not site.state.get("hold_filing")
        else "broker",
        MRASSISTANT_SEEN="write" if mail["writeSeen"] else "local",
    )
    if mail["primary"] == "disabled":
        return
    active = mail["primary"] == "active"
    config = obj(site.base / "primary.json")
    validate(config)
    ca = site.base / "primary-ca.pem"
    if mail["writeSeen"]:
        need(
            obj(site.base / "seen.json", {}).get("account") == config["identity"],
            "Review mail seen future first",
        )
    password = read(site.base / "primary-password").decode()
    approved = obj(site.base / "primary-commit.json") if active else None
    if active:
        note = approved["preview"]
        need(
            approved["binding"] == digest(note)
            and note["account"] == config["identity"]
            and note["validity"] == config["validity"],
            "First pull was not authorized for this account",
        )
    elif (site.base / "primary-commit.json").exists():
        raise Error("A committed inbox cannot restart in preview mode")
    cfg = dict(account=config, commit=approved, email_me=mail["emailMe"])
    values = {
        "config.json": encode(cfg),
        "mbsyncrc": mbsync(config, password, ca.exists()),
    }
    if ca.exists():
        values["ca.pem"] = read(ca)
    w.secret("primary", values)
    w.volume("mail-status", empty("2Mi", True))
    w.volume("sync-tmp", empty("128Mi"))
    sync = container(
        site, "sync", "application", ["python3", "-IBu", SCRIPT], memory=576, request=40
    )
    mount(sync, "sync-tmp", "/tmp")
    mount(sync, "mail", "/mail")
    mount(sync, "mail-status", "/mail-status")
    mount(sync, "primary", "/run/primary", True)
    w.run.append(sync)
    w.objects.append(
        gw.policy(
            STATE,
            "primary-imaps",
            APP,
            egress=[
                {
                    "to": [gw.ip(ip) for ip in config["addresses"]],
                    "ports": gw.ports(config["port"]),
                },
                {
                    "to": [gw.peer("kube-system", {"k8s-app": "kube-dns"})],
                    "ports": [dict(protocol="UDP", port=53), *gw.ports(53)],
                },
            ],
        )
    )
    if active:
        mount(worker, "mail-status", "/mail-status", True)
        mount(worker, "primary", "/run/primary", True)
        worker["args"].append("--flags")
        if mail["writeSeen"]:
            worker["args"].append("--write-seen")
        env(control, MRASSISTANT_PRIMARY_BINDING=approved["binding"])
        env(
            worker,
            MRASSISTANT_PRIMARY_BINDING=approved["binding"],
            MRASSISTANT_IMPORT_RECEIPT="/mail-status/ready",
            MRASSISTANT_PRIMARY_CONFIG="/run/primary/mbsyncrc",
        )


def reconnect(site, cfg, a):
    sys.path.insert(0, str(ROOT / "examples/pilot"))
    from primary_sync import examine

    cfg["addresses"] = resolve(site, cfg["host"], cfg["port"], a.allow_private)
    password = hidden(a.password_file, "IMAP password")
    ca = site.base / "primary-ca.pem"
    try:
        info = examine(cfg, password, a.ca or (ca if ca.exists() else None))
    except (OSError, ValueError, imaplib.IMAP4.error):
        raise Error("Could not verify the original IMAPS account") from None
    need(
        info["validity"] == cfg["validity"],
        "UIDVALIDITY changed. Keep the existing binding offline and reconcile the mailbox.",
    )
    if a.ca:
        atomic(ca, a.ca.read_bytes())
    atomic(site.base / "primary-password", password.encode())
    atomic(site.base / "primary.json", cfg)
    committed = (site.base / "primary-commit.json").exists()
    site.s["mail"]["primary"] = "active" if committed else "preview"
    print(
        "Verified the original IMAPS account. No change to prior import decisions or the UID boundary."
    )
    save(site)


def seen_policy(site, kube, cfg, a):
    from maintenance import query

    current = site.s["mail"]
    need(
        current["primary"] == "active", "Apply the primary inbox before managing flags"
    )
    need(
        (a.uid is None) == (a.mode != "replay"),
        "Specify exactly one --uid only for replay",
    )
    counts = json.loads(
        query(
            kube,
            """SELECT json_build_object(
      'local',(SELECT count(*) FROM pilot.sources WHERE local_seen IS NOT NULL),
      'pending',(SELECT count(*) FROM pilot.flag_queue WHERE retry_at<'infinity' AND failure IS DISTINCT FROM 'duplicate'),
      'held',(SELECT count(*) FROM pilot.flag_queue WHERE retry_at='infinity'))""",
        )
    )
    print(
        "Staged Seen behavior",
        "future" if current["writeSeen"] else "local",
        "·",
        counts,
    )
    if a.mode == "status":
        return
    if a.mode == "local":
        current["writeSeen"] = False
        return save(site)
    if a.mode == "future":
        print(
            "Subsequent reviews may set or clear IMAP Seen. Previous local decisions stay local."
        )
        need(
            not counts["pending"] or current["writeSeen"],
            "Reconcile outstanding changes before resuming writes",
        )
        token = digest([site.install, cfg["identity"], "future"])[:16]
        if not a.accept:
            print("To enable after planning, repeat with --accept", token)
            return
        need(a.accept == token, "Review the current flag policy")
        current["writeSeen"] = True
        atomic(site.base / "seen.json", dict(account=cfg["identity"]))
        return save(site)
    need(
        current["writeSeen"] and 0 < a.uid < 2**32,
        "First enable and apply future Seen updates",
    )
    from reconcile import snapshot
    from render import render

    need(
        not snapshot(site, kube, render(site))[0],
        "Apply all staged changes before replay",
    )
    # All identifiers and state are resolved on the server. Pin the revision and
    # value again when writing, retaining the worker's independent IMAP check.
    base = (
        """ FROM pilot.sources s JOIN pilot.messages m ON m.id=s.message_id
       LEFT JOIN pilot.flag_queue q ON q.message_id=m.id
       WHERE NOT s.suppressed AND s.uid="""
        + str(a.uid)
        + """
       AND nullif(s.external_id,'') IS NOT NULL
       AND NOT EXISTS(SELECT FROM pilot.sources b WHERE b.external_id=s.external_id AND b.message_id<>m.id)
       AND ((q.message_id IS NULL AND s.local_seen IS NOT NULL) OR q.failure='recovery_review')"""
    )
    item = query(
        kube,
        "SELECT json_build_object('revision',m.revision,'seen',coalesce(q.seen,s.local_seen))"
        + base,
    )
    need(item and "\n" not in item, "No unambiguous local review at that UID")
    row = json.loads(item)
    token = digest([site.install, cfg["identity"], a.uid, row])[:16]
    print(
        "Queue a single IMAP update · UID",
        a.uid,
        "· Seen",
        row["seen"],
        "· revision",
        row["revision"],
    )
    if not a.accept:
        print("To queue this review only, repeat with --accept", token)
        return
    need(a.accept == token, "Review the current message revision")
    changed = query(
        kube,
        """WITH selected AS (
      SELECT m.id,m.revision,coalesce(q.seen,s.local_seen) AS seen"""
        + base
        + " AND m.revision="
        + str(int(row["revision"]))
        + " AND coalesce(q.seen,s.local_seen)="
        + str(bool(row["seen"]))
        + """
      FOR UPDATE OF m,s), queued AS (
       INSERT INTO pilot.flag_queue AS q(message_id,revision,seen)
       SELECT id,revision,seen FROM selected
       ON CONFLICT(message_id) DO UPDATE SET revision=excluded.revision,seen=excluded.seen,
       attempts=0,retry_at=now(),failure=NULL WHERE q.failure='recovery_review' RETURNING message_id
      ), updated AS (
        UPDATE pilot.sources s SET local_seen=NULL FROM queued WHERE s.message_id=queued.message_id RETURNING 1)
        SELECT count(*) FROM updated""",
    )
    need(changed == "1", "Message changed. Review it again.")
    print("Queued one verified local decision. Check :sync for the remote result.")


def command(site, kube, a):
    if a.action == "configure":
        return configure(site, a)
    cfg = obj(site.base / "primary.json")
    validate(cfg)

    if a.action == "reconnect":
        return reconnect(site, cfg, a)
    if a.action == "seen":
        return seen_policy(site, kube, cfg, a)

    def ask(action):
        v = kube.cmd(
            "exec",
            "-n",
            STATE,
            "deployment/" + APP,
            "-c",
            "sync",
            "--",
            "python3",
            "-IB",
            SCRIPT,
            action,
            quiet=True,
            timeout=3700,
        )
        need(
            v.returncode == 0,
            "Primary sync is not ready. Apply the plan, inspect mail status and check the mailbox before retrying.",
        )
        return json.loads(v.stdout) if v.stdout else None

    if a.action in ("sync", "reindex", "status"):
        result = ask("now" if a.action == "sync" else a.action)
        if result:
            print("Status", result)
        else:
            print("Requested", a.action)
        return
    need(
        site.s["mail"]["primary"] == "preview",
        "This inbox already has a committed boundary",
    )
    preview = ask("preview")
    need(
        preview["account"] == cfg["identity"]
        and preview["validity"] == cfg["validity"]
        and preview["classify_from"] == cfg["classify_from"],
        "Mailbox preview changed",
    )
    token = digest(preview)
    print(
        "Verified",
        cfg["address"],
        cfg["host"],
        "· UIDVALIDITY",
        cfg["validity"],
        "· highest pulled UID",
        preview["boundary"],
    )
    print(
        "New arrivals only"
        if cfg["new_only"]
        else "From " + cfg["classify_from"] + " 00:00 UTC inclusive"
    )
    print("Counts", preview["counts"])
    print(
        "Remote effects after activation · models",
        site.s["models"]["background"],
        "· IMAP Seen",
        site.s["mail"]["writeSeen"],
        "· sending",
        site.s["mail"]["smtp"],
    )
    if a.action == "preview":
        print("To accept use mail commit --accept", token[:16])
        return
    need(
        token[:16] == a.accept and not (site.base / "primary-commit.json").exists(),
        "Stale or incorrect preview",
    )
    need(
        site.s["models"]["background"] == "off" and not site.s["mail"]["writeSeen"],
        "Commit the first local review with models and Seen writes off",
    )
    atomic(site.base / "primary-commit.json", dict(preview=preview, binding=token))
    site.s["mail"]["primary"] = "active"
    save(site)
