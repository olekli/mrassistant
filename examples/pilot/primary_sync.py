"""One primary INBOX. Credentials are only read from a mounted Secret."""

import contextlib
import datetime as dt
import fcntl
import hashlib
import imaplib
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
import signal
import tempfile
import time

sys.path[:0] = [
    str(Path(__file__).resolve().parent),
    str(Path(__file__).resolve().parents[2] / "src"),
]
import mail_retention
from mailbox_source import Mailbox, UID, fields

BASE = Path("/mail/source")
CONFIG = Path("/run/primary")
RUN = Path("/mail-status")
INTERVAL = 90


def put(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        try:
            f.write(json.dumps(data, sort_keys=True).encode() + b"\n")
            f.flush()
            os.fsync(f.fileno())
            f.close()
            os.replace(f.name, path)
            fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            Path(f.name).unlink(missing_ok=True)


def get(path, default=None):
    if default is not None and not path.exists():
        return default
    if path.is_symlink() and path.parent != CONFIG:
        raise ValueError("Invalid metadata path")
    return json.loads(path.read_bytes())


def identity(data):
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def examine(config, password, ca):
    with imaplib.IMAP4_SSL(
        config["host"],
        config["port"],
        timeout=30,
        ssl_context=ssl.create_default_context(cafile=ca),
    ) as client:
        client.login(config["login"], password)
        status, data = client.select("INBOX", readonly=True)
        if status != "OK":
            raise ValueError("Cannot examine remote inbox")
        validity = int(client.response("UIDVALIDITY")[1][0])
        if not 0 < validity < 2**32:
            raise ValueError("Invalid UID validity")
        count = int(data[0])
        size = None
        if (
            b"STATUS=SIZE" in client.capabilities
            or "STATUS=SIZE" in client.capabilities
        ):
            code, values = client.status("INBOX", "(SIZE)")
            m = re.search(rb"\bSIZE ([0-9]+)", values[0]) if code == "OK" else None
            if m:
                size = int(m[1])
    return dict(validity=validity, count=count, bytes=size)


def status():
    record = get(BASE / "index/mrassistant-mail-sync.json", {})
    return {
        "checked_at": int(time.time()),
        "last_success": record.get("last_success"),
        "ok": False,
        "interval_seconds": INTERVAL,
    }


def scan(config, box, state, pairs):
    box.locate()
    bound = state.get("MaxPulledUid", 0)
    count = dict(history=0, unread=0, already_seen=0, deferred=0, bytes=0)
    first = config["classify_from"]
    epoch = int(dt.datetime.fromisoformat(first + "T00:00:00+00:00").timestamp())
    visited = set()
    for key, path in box.paths.items():
        try:
            m = UID.search(key)
            remote = pairs.get(int(m[1])) if m else None
            if not remote or remote > bound or remote in visited:
                raise ValueError("No unique UID")
            raw, _, modified = box.read(key)
            mail, _ = fields(raw, modified)
            visited.add(remote)
            count["bytes"] += len(raw)
            if config["new_only"] or mail["timestamp"] < epoch:
                count["history"] += 1
            elif "S" in path.name.partition(":2,")[2]:
                count["already_seen"] += 1
            else:
                count["unread"] += 1
        except (ValueError, TypeError, KeyError, OSError, UnicodeError, IndexError):
            count["deferred"] += 1
    count["deferred"] += len(set(pairs.values()) - visited)
    return dict(
        counts=count,
        boundary=bound,
        validity=config["validity"],
        account=config["identity"],
        classify_from=first,
    )


def cycle():
    settings = get(CONFIG / "config.json")
    config = settings["account"]
    committed = settings["commit"]
    ident = config["identity"]
    preview = BASE / "preview.json"
    if get(BASE / "source.json", ident) != ident:
        raise ValueError("Mailbox identity changed")
    if not (BASE / "source.json").exists():
        if any((BASE / "maildir").iterdir()):
            raise ValueError("Unbound Maildir")
        put(BASE / "source.json", ident)
    if preview.exists():
        sample = get(preview)
        if (
            sample["account"] != ident
            or sample["classify_from"] != config["classify_from"]
        ):
            raise ValueError("Preview mismatch")
        if not committed:
            put(RUN / "preview", sample)
            return
        if sample != committed["preview"] or committed["binding"] != identity(sample):
            raise ValueError("Different preview")
    elif committed:
        raise ValueError("Missing import record")
    cfg = mail_retention.account(CONFIG / "mbsyncrc")
    if (cfg["host"], int(cfg["port"]), cfg["user"]) != (
        config["host"],
        config["port"],
        config["login"],
    ):
        raise ValueError("Unexpected synchronization settings")

    def upstream():
        metadata = examine(
            config,
            cfg["pass"],
            CONFIG / "ca.pem" if (CONFIG / "ca.pem").exists() else None,
        )
        if metadata["validity"] != config["validity"]:
            raise ValueError("UIDVALIDITY changed")
        return metadata

    before = upstream()
    box = Mailbox(BASE, Path("/tmp"), account=config)
    env = dict(os.environ, HOME=str(BASE), NOTMUCH_CONFIG=str(box.config))
    env.pop("NOTMUCH_DATABASE", None)

    def run(*cmd):
        subprocess.run(
            cmd,
            env=env,
            check=True,
            timeout=3600,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    if (box.inbox / ".mbsyncstate").exists() and not (
        box.inbox / ".mbsyncstate.journal"
    ).exists():
        state, _ = mail_retention.mapping(box.inbox)
        if state["FarUidValidity"] != config["validity"]:
            raise ValueError("Unexpected local UID mapping")
    run("mbsync", "-c", str(CONFIG / "mbsyncrc"), "inbox")
    run("notmuch", "new", "--no-hooks", "--quiet")
    run("notmuch", "count", "*")
    state, pairs = mail_retention.mapping(box.inbox)
    after = upstream()
    if state["FarUidValidity"] != config["validity"] or (after["count"] and not pairs):
        raise ValueError("Incomplete pull or unexpected server identity")
    if not committed:
        sample = scan(config, box, state, pairs)
        # A first pull can race an arrival. Freeze only the successfully
        # pulled range. Later UIDs always go through normal intake.
        put(preview, sample)
        put(RUN / "preview", sample)
    else:
        if state.get("MaxPulledUid", 0) < sample["boundary"]:
            raise ValueError("Lost committed import boundary")
        put(
            RUN / "ready",
            dict(
                binding=committed["binding"],
                boundary=sample["boundary"],
                validity=config["validity"],
                classify_from=sample["classify_from"],
                account=ident,
                email_me=settings.get("email_me", False),
            ),
        )
    stamp = int(time.time())
    put(
        BASE / "index/mrassistant-mail-sync.json",
        dict(checked_at=stamp, ok=True, last_success=stamp, interval_seconds=INTERVAL),
    )


def one():
    path = BASE / "index/mrassistant-mail-sync.json"
    with (BASE / "mail-sync.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        (RUN / "ready").unlink(missing_ok=True)
        try:
            cycle()
        except Exception as error:
            put(path, status())
            print(
                "Mail sync delayed",
                type(error).__name__,
                getattr(error, "returncode", ""),
                flush=True,
            )
            return False
    return True


def main():
    os.umask(0o077)
    if len(sys.argv) > 1:
        if sys.argv[1] == "preview":
            print(json.dumps(get(RUN / "preview")))
        elif sys.argv[1] == "status":
            print(json.dumps(get(BASE / "index/mrassistant-mail-sync.json", {})))
        elif sys.argv[1] == "now":
            (RUN / "requested").touch()
        elif sys.argv[1] == "reindex":
            config = get(CONFIG / "config.json")["account"]
            with (BASE / "mail-sync.lock").open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                box = Mailbox(BASE, Path("/tmp"), account=config)
                subprocess.run(
                    ["notmuch", "new", "--no-hooks", "--quiet", "--full-scan"],
                    check=True,
                    env=dict(os.environ, NOTMUCH_CONFIG=str(box.config)),
                    timeout=3600,
                )
        else:
            sys.exit(2)
        return
    while True:
        success = one()
        for _ in range(INTERVAL if success else 20):
            time.sleep(1)
            if (RUN / "requested").exists():
                (RUN / "requested").unlink()
                break


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        main()
    except Exception as e:
        sys.exit("Primary mailbox unavailable · " + type(e).__name__)
