#!/usr/bin/env python3
"""Read only Fetchmail's local verbose IMAP log. Never connect to a mail server."""

import argparse
import datetime as dt
import json
import os
import re
import stat
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

MAX_WINDOW = 4 * 1024 * 1024
MAX_LINE = 4096
MAX_ACCOUNTS = 32
HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")
BOUNDARY = re.compile(
    r"fetchmail: [0-9.]+ querying (\S+) \(protocol IMAP\) at "
    r"([A-Z][a-z]{2} [A-Z][a-z]{2} +\d{1,2} \d\d:\d\d:\d\d \d{4}): poll (started|completed)"
)
COUNT = re.compile(
    # Fetchmail builds non-empty mailbox counts in parts. In verbose daemon
    # logs those lines can omit the program prefix used for "No mail".
    r"(?:fetchmail: No mail|(?:fetchmail: )?\d+ messages?(?: \(\d+ seen\))?) for \S+ at "
    r"(\S+?)(?: \(folder .+\))?(?: \(-?\d+ octets\))?\.?"
)
STATUS = re.compile(r"fetchmail: Query status=(\d{1,5})(?: \([A-Z_]+\))?")
ERRORS = {
    2: "connection", 3: "authentication", 4: "protocol", 5: "configuration",
    6: "io", 9: "busy", 10: "delivery", 11: "dns", 12: "delivery", 13: "limit", 14: "busy",
}
DELIVERY = (
    "fetchmail: MDA returned nonzero status", "fetchmail: MDA died of signal",
    "fetchmail: MDA open failed", "fetchmail: Error writing to MDA",
    "fetchmail: Strange: MDA pclose", "fetchmail: couldn't fetch headers",
)


def inventory(lines):
    # This installation has one poll per DNS name. Pin the expected set
    # independently of the current log so a missing account stays visible.
    names = [name.strip().lower() for name in lines if name.strip()]
    if (
        not 1 <= len(names) <= MAX_ACCOUNTS
        or len(names) != len(set(names))
        or any(len(name) > 253 or not HOST.fullmatch(name) for name in names)
    ):
        raise ValueError("Check the Fetchmail monitor's list of unique poll hosts")
    return sorted(names)


class Polls:
    def __init__(self, names):
        self.accounts = {
            name: dict(host=name, checked_at=None, last_success=None, failure=None)
            for name in inventory(names)
        }
        self.current = None
        self.unexpected = False
        self.round_mismatch = False
        self.round_hosts = set()

    def finish(self, status=None):
        poll, self.current = self.current, None
        if not poll:
            return
        row = self.accounts.get(poll["host"])
        if row is None:
            return
        completed = poll["completed"]
        when = completed or poll["started"]
        if when < (row["checked_at"] or 0):
            return  # A rotated file can contain older rounds.
        failure = poll["failure"]
        if status is not None and status > 1:
            failure = failure or ERRORS.get(status, "query")
        elif not completed or not (poll["count"] or status in (0, 1)):
            failure = failure or "incomplete"
        row.update(checked_at=when, failure=failure)
        if not failure:
            row["last_success"] = when

    def feed(self, line):
        if line.startswith("fetchmail: sleeping at "):
            self.finish()
            # A change in the roster needs attention. Clear the warning
            # after an entire clean round, even if the old log is retained.
            if self.round_mismatch or len(self.round_hosts) == len(self.accounts):
                self.unexpected = self.round_mismatch
            self.round_mismatch = False
            self.round_hosts.clear()
            return
        boundary = BOUNDARY.fullmatch(line)
        if boundary:
            host, stamp, stage = boundary.groups()
            host = host.lower()
            try:
                instant = dt.datetime.strptime(stamp, "%a %b %d %H:%M:%S %Y")
                when = int(instant.replace(tzinfo=dt.timezone.utc).timestamp())
                if when <= 0:
                    return
            except (ValueError, OverflowError):
                return
            if stage == "started":
                self.finish()
                if host not in self.accounts or host in self.round_hosts:
                    self.unexpected = self.round_mismatch = True
                if host in self.accounts:
                    self.round_hosts.add(host)
                self.current = dict(
                    host=host, started=when, completed=None, count=False, failure=None
                )
            elif self.current and self.current["host"] == host:
                # Fetchmail emits "poll completed" even for errors. Its query
                # status follows this line. Never publish an interim success.
                self.current["completed"] = when
            return
        poll = self.current
        if not poll:
            return
        if match := STATUS.fullmatch(line):
            self.finish(int(match.group(1)))
        elif line.startswith(DELIVERY):
            poll["failure"] = "delivery"
        elif match := COUNT.fullmatch(line):
            if not poll["completed"] and match.group(1).lower() == poll["host"]:
                poll["count"] = True


class Monitor:
    """Follow append, replacement and copy-truncation with bounded memory."""

    def __init__(self, path, names, interval):
        self.path = path
        self.polls = Polls(names)
        self.interval = interval
        self.identity = None
        self.offset = 0
        self.anchor = b""

    def read(self):
        fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Not a regular log")
            identity = info.st_dev, info.st_ino
            start = self.offset
            if (
                identity != self.identity
                or info.st_size < start
                or info.st_size - start > MAX_WINDOW
                or os.pread(fd, len(self.anchor), start - len(self.anchor)) != self.anchor
            ):
                self.polls.current = None
                self.polls.round_hosts.clear()
                self.polls.round_mismatch = False
                start = max(0, info.st_size - MAX_WINDOW)
                if start:
                    stream.seek(start - 1)
                    if stream.read(1) != b"\n":
                        # The window may start inside a very long IMAP reply.
                        # Never interpret a suffix of that reply as a poll.
                        while stream.tell() < info.st_size:
                            fragment = stream.readline(min(MAX_LINE, info.st_size - stream.tell()))
                            if not fragment or fragment.endswith(b"\n"):
                                break
                        if not fragment.endswith(b"\n"):
                            return
                    start = stream.tell()
            stream.seek(start)
            end = start
            while stream.tell() < info.st_size:
                line = stream.readline(min(MAX_LINE, info.st_size - stream.tell()))
                if not line:
                    break
                if not line.endswith(b"\n"):
                    if len(line) < MAX_LINE:
                        break  # Writer hasn't finished this line.
                    # Discard overlong protocol lines as a whole.
                    while stream.tell() < info.st_size and not line.endswith(b"\n"):
                        line = stream.readline(min(MAX_LINE, info.st_size - stream.tell()))
                        if not line:
                            break
                    if not line.endswith(b"\n"):
                        break
                elif line.startswith(b"fetchmail: ") or line[:1].isdigit():
                    self.polls.feed(line[:-1].rstrip(b"\r").decode("ascii", "replace"))
                end = stream.tell()
            self.identity, self.offset = identity, end
            self.anchor = os.pread(fd, min(end, 64), max(0, end - 64))

    def report(self):
        try:
            self.read()
            problem = "accounts" if self.polls.unexpected else None
        except (OSError, ValueError):
            problem = "log"
        return dict(
            interval_seconds=self.interval,
            problem=problem,
            accounts=[row.copy() for row in self.polls.accounts.values()],
        )


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(3)
        super().setup()

    def log_message(self, *args):
        pass  # Never log requests, identities or provider output.

    def do_GET(self):
        if self.path != "/v1/polls":
            self.send_error(404)
            return
        body = json.dumps(self.server.monitor.report(), separators=(",", ":")).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", required=True, type=Path)
    parser.add_argument("--hosts", required=True, type=Path)
    parser.add_argument("--interval", required=True, type=int)
    args = parser.parse_args()
    if not 1 <= args.interval <= 86400:
        parser.error("Expected a positive polling interval up to one day")
    monitor = Monitor(args.log, args.hosts.read_text().splitlines(), args.interval)
    with HTTPServer(("0.0.0.0", 8080), Handler) as server:
        server.monitor = monitor
        server.serve_forever()


if __name__ == "__main__":
    main()
