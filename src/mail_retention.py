"""Expire verified INBOX cache files. The caller holds mail-sync.lock throughout."""
import calendar
import datetime as dt
import imaplib
import json
import os
from pathlib import Path
import re
import shlex
import ssl
import stat
import subprocess
import sys
from zoneinfo import ZoneInfo

ZONE = ZoneInfo(os.environ.get("MRASSISTANT_PROTOTYPE_TZ", "Etc/UTC"))


def cutoff(today, months):
    if type(months) is not int or not 1 <= months <= 1200:
        raise ValueError("invalid retention period")
    year, month = divmod(today.year * 12 + today.month - 1 - months, 12)
    return dt.date(year, month + 1, min(today.day, calendar.monthrange(year, month + 1)[1]))


def account(path):
    # Fail closed on unfamiliar channel definitions or credential indirection.
    sections = {}
    current = None
    for line in path.read_text().splitlines():
        words = shlex.split(line, comments=True)
        if not words:
            continue
        key = words[0].lower()
        if key in ("channel", "imapaccount", "imapstore", "maildirstore", "group"):
            current = sections.setdefault((key, words[1]), {})
        elif current is not None and len(words) == 2:
            current[key] = words[1]
    channel = sections["channel", "inbox"]
    far = re.fullmatch(r":([^:]+):INBOX", channel["far"])
    near = re.fullmatch(r":([^:]+):INBOX", channel["near"])
    if not far or not near or channel["sync"].lower() != "pullnew" or channel["syncstate"] != "*":
        raise ValueError("unsupported sync channel")
    if sections["maildirstore", near[1]]["inbox"] != "~/maildir/INBOX":
        raise ValueError("unexpected local store")
    cfg = sections["imapaccount", sections["imapstore", far[1]]["account"]]
    if cfg["ssltype"].lower() != "imaps":
        raise ValueError("verified IMAPS required")
    return cfg


def mapping(inbox):
    if any((inbox / (".mbsyncstate" + suffix)).exists() for suffix in (".journal", ".new")):
        raise ValueError("unfinished sync")
    header, pairs = {}, {}
    for line in (inbox / ".mbsyncstate").read_text().splitlines():
        fields = line.split()
        if not fields:
            continue
        if not fields[0].isdigit():
            header[fields[0]] = int(fields[1])
            continue
        remote, local = map(int, fields[:2])
        if remote > 0 and local > 0:
            if local in pairs:
                raise ValueError("duplicate local UID")
            pairs[local] = remote
    if int((inbox / ".uidvalidity").read_text().splitlines()[0]) != header["NearUidValidity"]:
        raise ValueError("local UID validity changed")
    if len(set(pairs.values())) != len(pairs):
        raise ValueError("duplicate remote UID")
    return header, pairs


def eligible_remote(client, validity, uids, date):
    if client.select("INBOX", readonly=True)[0] != "OK":
        raise ValueError("cannot examine inbox")
    if int(client.response("UIDVALIDITY")[1][0]) != validity:
        raise ValueError("remote UID validity changed")
    before = f"{date.day:02}-{'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split()[date.month-1]}-{date.year}"
    verified = set()
    for block in sorted({(uid-1)//30000 for uid in uids}):
        interval = f"{block*30000+1}:{(block+1)*30000}"
        status, rows = client.uid("SEARCH", None, "UID", interval, "UNDELETED", "BEFORE", before)
        if status != "OK":
            raise ValueError("cannot verify remote copies")
        verified.update(map(int, rows[0].split()))
    return verified & uids


def candidates(root, date):
    inbox = root / "maildir/INBOX"
    if inbox.resolve() != inbox:
        raise ValueError("unexpected inbox path")
    header, pairs = mapping(inbox)
    end = int(dt.datetime.combine(date, dt.time.min, ZONE).timestamp()) - 1
    names = subprocess.check_output(["notmuch", "search", "--exclude=false", "--format=text0",
                                     "--output=files", f"1..{end}"])
    files = {}
    for name in names.split(b'\0'):
        if not name:
            continue
        path = Path(os.fsdecode(name))
        match = re.search(r",U=([1-9][0-9]*)(?=[: ,]|$)", path.name)
        if path.parent not in (inbox/"cur", inbox/"new") or not match:
            continue
        uid = pairs.get(int(match[1]))
        if not uid or uid > header["MaxPulledUid"]:
            continue
        if uid in files or path.parent.is_symlink() or not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("ambiguous mail file")
        files[uid] = path
    if not files:
        return [], 0
    cfg = account(Path(os.environ.get("MRASSISTANT_PRIMARY_CONFIG", root/"mbsyncrc")))
    with imaplib.IMAP4_SSL(cfg["host"], int(cfg.get("port",993)), timeout=60,
                           ssl_context=ssl.create_default_context(cafile=cfg.get("certificatefile"))) as client:
        client.login(cfg["user"], cfg["pass"])
        verified = eligible_remote(client, header["FarUidValidity"], set(files), date)
    return [files[key] for key in verified], len(files) - len(verified)


def run(root, months, apply):
    date = cutoff(dt.datetime.now(ZONE).date(), months)
    paths, skipped = candidates(root, date)
    size = sum(p.lstat().st_blocks * 512 for p in paths)
    print(json.dumps(dict(before=str(date), eligible=len(paths), unverified=skipped,
                          allocated_bytes=size, apply=apply)), flush=True)
    if apply and paths:
        for path in paths:
            path.unlink()
        subprocess.run(["notmuch","new","--no-hooks","--quiet"],check=True)


if __name__ == "__main__":
    try:
        run(Path(sys.argv[1]).resolve(), int(sys.argv[2]), sys.argv[3]=="apply")
    except Exception as exc:
        sys.exit("Local mail retention failed: "+type(exc).__name__)
