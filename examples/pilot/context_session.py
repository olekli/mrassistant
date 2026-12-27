#!/usr/bin/env python3
"""Local terminal relay and reader-only session review panel.

Only the reader can issue a ticket or make a review decision. Terminal output
is never a control channel. The login and model live remotely.
"""

from __future__ import annotations

import codecs
import contextlib
import curses
import fcntl
import json
import os
import re
import select
import socket
import struct
import subprocess
import sys
import termios
import textwrap
import time
import tty
import unicodedata
import uuid
from datetime import datetime
from pathlib import Path

FRAME = 16 * 1024 * 1024
PANE = os.environ.get("TMUX_PANE", "")
PROVIDERS = {"codex": "Codex", "vibe": "Vibe"}
REASONS = {
    "sign_in_required": "The operator needs to sign in again.",
    "renewal_uncertain": "Login renewal needs operator review.",
    "version_unsupported": "Update the session integration on the server.",
    "expired": "Session lost its heartbeat.",
    "idle_capacity": "Stopped to free a slot after 30 minutes idle and detached.",
    "idle_pressure": "Stopped under node pressure after 30 minutes idle and detached.",
    "conflict": "Check the managed instruction header and workspace mapping.",
    "quarantine": "The operator must check workspace ownership.",
    "storage_limit": "Workspace storage limit reached. Ask the operator to review the retained files.",
    "policy_changed": "Session policy changed. Refresh the reader.",
    "requested": "Session stopped.",
    "stopped": "The remote terminal closed.",
}
ERRORS = (
    ValueError,
    KeyError,
    TypeError,
    OSError,
    TimeoutError,
    subprocess.SubprocessError,
    RuntimeError,
    EOFError,
)


def checked(test, message="Session unavailable"):
    if not test:
        raise RuntimeError(message)


def clean(text):
    return "".join(
        ch
        if ch == "\n" or unicodedata.category(ch) not in ("Cc", "Cs", "Cf")
        else " "
        if ch == "\t"
        else "�"
        for ch in str(text)
    )


def tmux(*args):
    return subprocess.check_output(
        ["tmux", *args], stderr=subprocess.DEVNULL, text=True, timeout=3
    ).rstrip("\n")


def timestamp(value):
    """PostgreSQL may omit trailing fractional digits. Keep the UTC offset."""
    if not isinstance(value, str):
        return None
    with contextlib.suppress(ValueError, OverflowError, OSError):
        stamp = re.sub(r"\.\d+(?=[+-])", "", value.replace("Z", "+00:00"))
        parsed = datetime.fromisoformat(stamp)
        if parsed.tzinfo:
            return parsed.timestamp()
    return None


def workspace_status(info):
    space = info.get("workspace") or {}
    phase = space.get("phase")
    if not phase:
        return ""
    status = {
        "preparing": "Preparing workspace",
        "registering": "Checking storage and permissions",
        "failed": "Setup failed",
        "ready": "Workspace ready",
        "blocked": "Blocked · operator review needed",
        "staged": "Waiting for activation",
        "archived": "Archived",
        "disabled": "Sessions disabled",
    }.get(phase, "Workspace unavailable")
    if phase == "failed":
        problem = {"unavailable": "service unavailable", "timeout": "request timed out",
                   "storage": "storage unavailable", "permission": "check permissions"}.get(space.get("problem"))
        if problem:
            status += " · " + problem
        due = timestamp(space.get("retry_at"))
        if due:
            status += " · retry " + datetime.fromtimestamp(due).strftime("%H:%M:%S")
    if phase == "ready":
        status += {"pending":" · Git setup pending", "blocked":" · Git blocked",
                   "ready":" · Git ready"}.get(space.get("git"), "")
        if space.get("git") == "ready" and space.get("push_policy") == "automatic":
            status += " · Auto-push"
        if space.get("git") == "ready" and space.get("repository"):
            status += " · " + str(space["repository"])
    return status


def slot_status(slot, now):
    connection = "connected" if slot.get("connected") else "detached"
    model = slot.get("model", "unknown")
    if model not in ("waiting", "idle", "working"):
        model = "unknown"
    if slot["state"] != "running":
        connection = slot["state"]
    text = f'{slot["context"]}  {PROVIDERS[slot["provider"]]}  ·  {connection}  ·  model {model}'
    since = timestamp(slot.get("idle_since"))
    if connection == "detached" and model == "idle" and since:
        text += f" {max(0, int((now - since) / 60))}m"
        if slot.get("eligible"):
            text += " · eligible if needed"
    if slot.get("pending"):
        text += f' · {slot["pending"]} pending'
    return text


def prepare(reader, current, version):
    """Wait for provisioning only while this terminal is actually wanted."""
    previous = None
    while current.get("route") != "pod":
        status = workspace_status(current)
        phase = (current.get("workspace") or {}).get("phase")
        checked(phase in ("preparing", "registering", "staged"), status or "Session unavailable")
        if status != previous:
            show(f"{reader.context}   ·   {status}\n\n  Alt-l   Reader     Ctrl-w S   Session controls")
            previous = status
        time.sleep(0.7)
        if visibility(reader.context) != version:
            return None
        current = reader.request("inspect")
    return current


class Reader:
    def __init__(self, home, context):
        self.home = Path(home)
        self.context = context
        self.takeover = self.home / ("takeover-" + context)
        checked(re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", context))

    def request(self, op, **args):
        operation = {"op": op, "context": self.context, **args}
        data = json.dumps(
            {"version": 7, "request": {"op": "session_control", "operation": operation}}
        ).encode()
        with socket.socket(socket.AF_UNIX) as stream:
            stream.settimeout(8)
            stream.connect(str(self.home / "state.sock"))
            stream.sendall(data + b"\n")
            with stream.makefile("rb") as fp:
                raw = fp.readline(FRAME)
        checked(raw.endswith(b"\n"), "Lost connection to the reader")
        reply = json.loads(raw)
        checked("error" not in reply, clean(reply.get("error"))[:240])
        return reply["result"]

    def current(self):
        return tmux("show-options", "-gqv", "@pilot_context") == self.context

    def choose(self, provider, takeover=None, switch_from=None):
        checked(self.current() and provider in PROVIDERS)
        self.discard()
        serial = str(uuid.uuid4())
        if takeover or switch_from:
            self.takeover.write_text(json.dumps([serial, takeover, switch_from, time.time()]))
        tmux(
            "set-option",
            "-g",
            "@pilot_engine_" + self.context,
            provider,
            ";",
            "set-option",
            "-g",
            "@pilot_restart_" + self.context,
            serial,
        )

    def discard(self):
        self.takeover.unlink(missing_ok=True)
        with contextlib.suppress(*ERRORS):
            tmux("delete-buffer", "-b", "pilot-vibe-" + self.context)


class ScreenFilter:
    """Parse UTF-8 and escapes across chunks. Drop terminal queries, title,
    clipboard, file and hyperlink strings through their terminators."""

    def __init__(self):
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.state = "text"
        self.buffer = ""

    def feed(self, data):
        output = []
        for ch in self.decoder.decode(data):
            mode = self.state
            if mode in ("string", "end"):
                if ch in "\x07\x9c" or (mode == "end" and ch == "\\"):
                    self.state = "text"
                else:
                    self.state = "end" if ch == "\x1b" else "string"
            elif ch == "\x1b":
                self.state = "escape"
            elif ch in "\x90\x98\x9d\x9e\x9f" or (mode == "escape" and ch in "PX]^_"):
                self.state = "string"
            elif ch == "\x9b" or (mode == "escape" and ch == "["):
                self.state = "csi"
                self.buffer = ""
            elif mode == "escape":
                if ch in "78DEMH=>c":
                    output.append("\x1b" + ch)
                self.state = "charset" if ch in "()#%" else "text"
            elif mode == "charset":
                self.state = "text"
            elif mode in ("csi", "skip"):
                if "@" <= ch <= "~":
                    value = self.buffer + ch
                    if mode == "csi" and (
                        re.fullmatch(r"[0-9;:]*[ABCDEFGHJKLMPSTXZ\x60abdefghlmrsu@]", value)
                        or re.fullmatch(r"\?(?:1|7|12|25|47|1047|1048|1049|2004|2026)[hl]", value)
                        or re.fullmatch(r"[0-6]? q", value)
                    ):
                        output.append("\x1b[" + value)
                    self.state = "text"
                elif len(self.buffer) < 160:
                    self.buffer += ch
                else:
                    self.state = "skip"
            elif ch in "\r\n\t\b" or (ord(ch) >= 32 and not 127 <= ord(ch) <= 159):
                output.append(ch)
        return "".join(output).encode()


def write(data):
    while data:
        data = data[os.write(1, data) :]


def frame(kind, data):
    return struct.pack("!cI", kind, len(data)) + data


def dimensions():
    rows, cols = struct.unpack("HHHH", fcntl.ioctl(0, termios.TIOCGWINSZ, b"\0" * 8))[:2]
    return struct.pack("!HH", max(1, min(1024, rows)), max(1, min(4096, cols)))


def show(text):
    message = "\r\n".join(clean(text).split("\n"))
    write(("\x1b[0m\x1b[?25l\x1b[2J\x1b[H\r\n  " + message).encode())


def visibility(context, *, connected=False):
    """Require a visible pane to start. An open terminal can stay behind the reader."""
    fmt = (
        "#{session_name}|#{@pilot_context}|#{window_zoomed_flag}|#{pane_active}|#{@pilot_engine_"
        + context
        + "}|#{@pilot_restart_"
        + context
        + "}|#{session_attached}"
    )
    name, active, zoom, focus, engine, serial, attached = tmux(
        "display-message", "-p", "-t", PANE, fmt
    ).split("|")
    return (
        name == "pilot"
        and active == context
        and (connected or zoom == "0" or focus == "1")
        and attached not in ("0", ""),
        engine,
        serial,
    )


def mark(attached):
    tmux("set-option", "-p", "-t", PANE, "@pilot_attached", "1" if attached else "0")


def relay(reader, info, version, *, resume=False):
    ticket = info["ticket"]
    checked(str(uuid.UUID(ticket)) == ticket)
    with socket.socket(socket.AF_UNIX) as stream:
        stream.settimeout(14)
        stream.connect(str(reader.home / "session.sock"))
        stream.sendall(b"MRA1 " + ticket.encode())
        checked(
            stream.recv(3, socket.MSG_WAITALL) == b"OK\n", "Attach ticket expired or already used."
        )
        if visibility(reader.context, connected=resume) != version:
            return False
        termios.tcflush(0, termios.TCIFLUSH)
        mark(True)
        filter_ = ScreenFilter()
        size = None
        poll = 0
        try:
            while True:
                if time.monotonic() >= poll:
                    poll = time.monotonic() + 0.35
                    if visibility(reader.context, connected=True) != version:
                        return False
                current = dimensions()
                if current != size:
                    size = current
                    stream.sendall(frame(b"R", size))
                ready, _, _ = select.select([0, stream], [], [], 0.12)
                if stream in ready:
                    raw = stream.recv(32768)
                    if not raw:
                        return True
                    write(filter_.feed(raw))
                if 0 in ready:
                    data = os.read(0, 16384)
                    if not data:
                        return False
                    stream.sendall(frame(b"I", data))
        except (ConnectionError, TimeoutError):
            return True
        finally:
            write(b"\x1b[?2026l\x1b[?1049l\x1b[?2004l\x1b[?1l\x1b>\x1b[0m\x1b[?25h")
            mark(False)


def reconnect(reader, info, version):
    """Reattach only to the same disconnected lease. Never replay a keystroke."""
    provider, lease = info["provider"], info["lease"]
    gateway = reader.home / "gateway-reader"
    if not gateway.is_file():
        return "Session disconnected."
    show(f"{reader.context}   ·   Reconnecting to {PROVIDERS[provider]}…")
    for delay in (0.25, 0.5, 1, 2, 3):
        time.sleep(delay)
        if visibility(reader.context, connected=True) != version:
            return None
        if (reader.home / "login-required").exists():
            if gateway.stat().st_size:
                return "Sign in again. Press Alt-l for the reader, then use :login."
            return "Sign in again before reconnecting."
        try:
            current = reader.request("inspect")
        except (OSError, EOFError, RuntimeError):
            # Only inspect is safe to repeat across a network outage.
            continue
        if (current.get("state") != "running" or current.get("lease") != lease
                or current.get("provider") != provider or provider not in current["providers"]):
            return "The session changed. Check Session controls with Ctrl-w S."
        if current["connected"] or current.get("connection"):
            continue
        if visibility(reader.context, connected=True) != version:
            return None
        result = reader.request("open", provider=provider, resume=lease)
        checked(result.get("lease") == lease and result.get("provider") == provider
                and result.get("ticket"), "Session changed. Check Session controls with Ctrl-w S.")
        return result
    return "Session disconnected or attached elsewhere. Check Session controls with Ctrl-w S."


def attached(reader, result, version):
    resumed = False
    while True:
        since = time.monotonic()
        if not relay(reader, result, version, resume=resumed):
            return None
        if resumed and time.monotonic() - since < 30:
            return "Session disconnected."
        attempt = reconnect(reader, result, version)
        if not isinstance(attempt, dict):
            return attempt
        result, resumed = attempt, True


def start(reader, version):
    name = reader.context
    _, provider, serial = version
    checked(provider in PROVIDERS)
    current = prepare(reader, reader.request("inspect"), version)
    if current is None or visibility(name) != version:
        return None
    checked(provider in current["providers"], "Provider unavailable. Choose a provider with Ctrl-w S.")
    if current.get("sign_in", {}).get(provider) == "sign_in_required":
        return PROVIDERS[provider] + " needs sign-in. Use Ctrl-w S to choose a provider."
    takeover = switch_from = None
    if reader.takeover.is_file():
        saved, handle, lease, at = json.loads(reader.takeover.read_text())
        reader.takeover.unlink(missing_ok=True)
        if saved == serial and 0 <= time.time() - at < 20:
            if handle and current.get("connection") == handle:
                takeover = handle
            if lease and current.get("lease") == lease:
                switch_from = lease
    if current.get("provider", provider) != provider and not switch_from:
        return (
            "This workspace last used "
            + PROVIDERS[current["provider"]]
            + ". Use Ctrl-w S to choose a provider."
        )
    show(
        f"{name}   ·   Starting {PROVIDERS[provider]}\n\n  Ctrl-w S   Session controls     Alt-l   Reader"
    )
    started = time.monotonic()
    prior = None
    while time.monotonic() - started < 124:
        if visibility(name) != version:
            return None
        if prior:
            current = reader.request("inspect")
            if current.get("lease") != prior or current["state"] in ("closed", "draining"):
                return REASONS.get(current.get("reason"), "Session could not start.")
        if current["state"] == "draining":
            time.sleep(0.6)
            current = reader.request("inspect")
            if current["state"] == "closed":
                return "Session stopped."
            continue
        if current["state"] == "starting":
            prior = current["lease"]
            time.sleep(0.6)
            continue
        if current["state"] == "running" and current["connected"] and not takeover:
            if time.monotonic() - started > 2.5:
                return "Already attached on another device. Use Ctrl-w S for takeover."
            time.sleep(0.3)
            current = reader.request("inspect")
            continue
        result = reader.request(
            "open", provider=provider, takeover=takeover, switch_from=switch_from
        )
        if result["state"] == "capacity":
            return f'All {result["capacity"]} session slots are in use. Ctrl-w S shows running sessions.'
        if result["state"] == "reclaiming":
            show(f"{name}   ·   Saving and stopping an idle session…\n\n  Alt-l   Reader")
            time.sleep(1)
            current = reader.request("inspect")
            continue
        takeover = switch_from = None
        if result.get("provider") != provider:
            return "The active provider changed. Use Ctrl-w S to choose a provider."
        prior = result["lease"]
        if result.get("ticket"):
            return attached(reader, result, version)
        current = result
        time.sleep(0.5)
    return "Session startup timed out."


def terminal(reader):
    previous = termios.tcgetattr(0)
    tty.setraw(0)
    blocked = None
    try:
        mark(False)
        while True:
            version = visibility(reader.context)
            if not version[0]:
                blocked = None
                time.sleep(0.32)
                continue
            if version == blocked:
                # The reader clears the pane flag on an explicit Session
                # request. Keep retries local, even when the model is live.
                if not tmux("show-options", "-pqv", "-t", PANE, "@pilot_blocked"):
                    blocked = None
                    continue
                pending, _, _ = select.select([0], [], [], 0.3)
                if pending:
                    data = os.read(0, 4096)
                    if data in (b"r", b"\r"):
                        blocked = None
                continue
            time.sleep(0.18)
            if visibility(reader.context) != version:
                continue
            try:
                error = start(reader, version)
            except ERRORS as exc:
                error = (
                    str(exc)
                    if isinstance(exc, RuntimeError)
                    else "Cannot reach the session service."
                )
            if error:
                blocked = version
                tmux("set-option", "-p", "-t", PANE, "@pilot_blocked", "1")
                show(
                    error + "\n\n  r   Reconnect     Ctrl-w S   Session controls     Alt-l   Reader"
                )
    finally:
        termios.tcsetattr(0, termios.TCSADRAIN, previous)


def automatic_push(row):
    return row["kind"] == "git" and row["details"].get("authorization") == "automatic"


def request_name(row):
    if automatic_push(row):
        return "Git auto-push"
    return {
        "git": "Git push",
        "export": "File export",
        "archive": "Mail history",
        "ledger": "Ledger edit",
        "calendar": "Calendar",
    }.get(row["kind"], row["kind"].title())


def review_hint(row):
    state, kind = row["state"], row["kind"]
    if automatic_push(row):
        hints = {
            "approved": "Queued for automatic push after repository verification.",
            "claimed": "Pushing the checkpoint to the private repository.",
            "complete": "Automatic push confirmed by the private repository.",
            "conflict": "The remote changed. Reconcile the histories before pushing again.",
            "expired": "Automatic push expired. Check the remote before retrying.",
        }
        if state in hints:
            return hints[state]
    if state == "pending":
        return {
            "git": "Approval pushes the saved /work checkpoint to the private Git repository.",
            "export": "Approval publishes this file for download by all clients in this context.",
            "archive": "Approval reclassifies historical mail back to the requested date.",
        }.get(kind, "Approval applies this change to the selected context.")
    if state == "complete" and kind == "export":
        return "Published on the server. Check files/exports/ on this computer."
    return {
        "expired": "Expired. No action needed. You can ask the session for a new request.",
        "rejected": "Rejected. No action needed.",
        "approved": "Approved. Waiting for the server to process the request.",
        "claimed": "In progress. Refresh to check the outcome.",
        "complete": "Completed. The server recorded the result.",
        "uncertain": "Outcome unknown. Verify the change before trying again.",
        "failed": "Failed. Check the details before trying again.",
    }.get(state, "")


def display_state(row):
    if automatic_push(row):
        return {"approved": "queued", "claimed": "pushing"}.get(row["state"], row["state"])
    return row["state"]


def details(row):
    yield f"{request_name(row)}   {display_state(row)}   {row['provider']}"
    yield str(row["created"])
    yield review_hint(row)
    yield ""
    for key, value in row["details"].items():
        if key in ("diff", "preview"):
            continue
        if value is not None and value != "":
            yield (
                key.replace("_", " ").title()
                + "   "
                + (
                    json.dumps(value, ensure_ascii=False)
                    if type(value) in (list, dict)
                    else str(value)
                )
            )
    yield "Review SHA-256   " + row["sha256"]
    yield ""
    if row["kind"] == "export" and row["details"].get("partial"):
        yield "Partial preview. Check the original file before approving."
    if row.get("result"):
        yield "Result   " + str(row["result"])
    for field in ("preview", "diff"):
        if field in row["details"]:
            yield ""
            yield "Untrusted " + field
            yield from row["details"][field].splitlines()


def wrap(row, width):
    lines = []
    for text in details(row):
        for raw in clean(text).split("\n"):
            lines.extend(
                textwrap.wrap(
                    raw, width=max(8, width), replace_whitespace=False, drop_whitespace=False
                )
                or [""]
            )
    return lines


def label(row):
    d = row["details"]
    return str(
        d.get("filename")
        or d.get("summary")
        or d.get("since")
        or d.get("key")
        or d.get("action")
        or ""
    )


def panel(screen, reader):
    """This process is started by a local tmux binding, outside the terminal PTY."""
    with contextlib.suppress(curses.error):
        curses.curs_set(0)
    curses.set_escdelay(40)
    screen.keypad(True)
    palette = [curses.A_NORMAL, curses.A_BOLD, curses.A_REVERSE, curses.A_DIM, curses.A_BOLD]
    if curses.has_colors() and not os.getenv("NO_COLOR"):
        curses.start_color()
        rich = curses.COLORS >= 256
        for n, (fg, bg) in enumerate(
            [(252, 0), (110, 0), (231, 60), (246, 0), (180, 0)]
            if rich
            else [(7, 0), (6, 0), (7, 4), (7, 0), (3, 0)],
            1,
        ):
            curses.init_pair(n, fg, bg)
        palette = [curses.color_pair(i) for i in range(1, 6)]
    screen.bkgd(" ", palette[0])

    def put(y, text, style=0):
        height, width = screen.getmaxyx()
        if 0 <= y < height and width > 6:
            with contextlib.suppress(curses.error):
                screen.addnstr(y, 2, clean(text).replace("\n", " "), width - 4, palette[style])

    def confirm(text):
        pending = ""
        while True:
            h, w = screen.getmaxyx()
            screen.move(max(h - 4, 0), 0)
            screen.clrtobot()
            for n, line in enumerate(textwrap.wrap(text, max(10, w - 6))[:3]):
                put(h - 4 + n, line, 4)
            put(h - 1, "Type YES to confirm    " + pending + "     Esc cancels", 1)
            key = screen.getch()
            if key in (27, 3, 7):
                return False
            if key in (10, 13, curses.KEY_ENTER):
                return pending == "YES" and reader.current()
            if key in (8, 127, curses.KEY_BACKSPACE):
                pending = pending[:-1]
            elif 32 <= key < 127:
                pending = (pending + chr(key))[:12]

    index = scroll = 0
    slot_index = None
    selected = None
    message = ""
    refresh = 0
    info = {}
    items = []
    while True:
        height, width = screen.getmaxyx()
        size = max(1, height - 9)
        screen.erase()
        put(0, "mrassistant     /     Session controls     /     " + reader.context, 1)
        if time.monotonic() >= refresh:
            try:
                info = reader.request("inspect")
                items = reader.request("reviews")["items"]
                if not reader.current():
                    return
            except ERRORS:
                put(3, "Session controls unavailable. Reconnect and try again.", 4)
                screen.refresh()
                screen.timeout(3000)
                screen.getch()
                return
            refresh = time.monotonic() + 4
        state = info["state"]
        engine = PROVIDERS.get(info.get("provider"), "")
        active = state in ("starting", "running", "draining")
        put(
            2,
            "   ·   ".join(
                filter(
                    None,
                    [
                        engine,
                        state,
                        "connected" if info.get("connected") else "",
                        REASONS.get(info.get("reason"), ""),
                        ("Git " + str(info["git"])) if info.get("git") else "",
                    ],
                )
            ),
        )
        workspace = workspace_status(info)
        missing = [PROVIDERS[p] for p in info.get("providers", [])
                   if info.get("sign_in", {}).get(p) == "sign_in_required"]
        if missing:
            workspace += "   ·   Sign in to " + " / ".join(missing)
        put(3, workspace, 4 if missing or info.get("route") != "pod" else 3)
        slots = info.get("slots", [])
        if not slots:
            slot_index = None
        if slot_index is not None:
            slot_index = min(slot_index, len(slots) - 1)
        limit = max(0, height - 12) if slot_index is None else max(1, height - 10)
        visible = min(len(slots), limit)
        base = 4
        if slots and not selected and visible:
            start_row = max(0, (slot_index or 0) - visible + 1)
            put(4, f'Running sessions   ·   {len(slots)} / {info.get("capacity", "?")} slots', 1)
            for n, slot in enumerate(slots[start_row:start_row+visible], start_row):
                put(5+n-start_row, slot_status(slot, time.time()).ljust(max(0, width-4)),
                    2 if slot_index == n else 0)
            base = 6 + visible
            size = max(1, height - base - 5)
        lines = wrap(selected, width - 6) if selected else []
        if slot_index is not None:
            put(height-4, "Stop loses unsent input and running commands. Pending reviews expire.", 4)
            commands = "s stop selected    j/k select    Esc reviews    q close"
        elif selected:
            scroll = min(scroll, max(0, len(lines) - size))
            for n, line in enumerate(lines[scroll : scroll + size]):
                put(n + 4, line, 1 if line.startswith("+") else 4 if line.startswith("-") else 0)
            put(
                height - 4,
                f"{min(scroll+size,len(lines))} / {len(lines)}     j/k scroll     Space page     Esc list",
                3,
            )
            commands = "A approve    X reject    " if selected["state"] == "pending" else ""
            commands += "q close"
        else:
            index = max(0, min(index, len(items) - 1))
            pending = sum(item["state"] == "pending" for item in items)
            put(base, f"Approvals and history   ·   {pending} pending", 1)
            if not items:
                put(base+1, "No requests yet.", 3)
            top = max(0, index - size + 2)
            for n, item in enumerate(items[top : top + max(1, size - 1)]):
                line = f"{request_name(item):<13}  {display_state(item):<10}  {label(item)}"
                put(base + n + 1, line.ljust(max(0, width - 4)), 2 if top + n == index else 0)
            if items:
                put(height - 3, review_hint(items[index]), 0)
            put(height - 4, "Enter details     j/k select     r refresh     q close", 3)
            commands = "    ".join([p[0] + " " + PROVIDERS[p] for p in info.get("providers", [])])
            if (info.get("workspace") or {}).get("phase") == "failed":
                commands += "    R retry setup"
            if slots:
                commands += "    g slots"
            if active:
                commands += "    s stop"
            if info.get("route") == "pod" and not info.get("connected"):
                commands += "    o open"
            if info.get("connected"):
                commands += "    t take over"
        put(height - 2, message, 4)
        put(height - 1, commands, 1)
        screen.timeout(800)
        key = screen.getch()
        if key in (-1, curses.KEY_RESIZE):
            continue
        message = ""
        if key in (ord("q"), 3):
            return
        if key == 27:
            if slot_index is not None:
                slot_index = None
                continue
            if not selected:
                return
            selected = None
            scroll = 0
            continue
        if key in (
            ord("j"),
            ord("k"),
            curses.KEY_UP,
            curses.KEY_DOWN,
            ord(" "),
            curses.KEY_NPAGE,
            curses.KEY_PPAGE,
        ):
            step = size if key in (ord(" "), curses.KEY_NPAGE, curses.KEY_PPAGE) else 1
            if key in (ord("k"), curses.KEY_UP, curses.KEY_PPAGE):
                step = -step
            if slot_index is not None:
                slot_index = max(0, min(slot_index + step, len(slots) - 1))
            elif selected:
                scroll = max(0, scroll + step)
            else:
                index = max(0, min(index + step, len(items) - 1))
            continue
        try:
            refresh = 0
            if slot_index is not None:
                slot = slots[slot_index]
                if key == ord("s") and slot["state"] in ("starting", "running"):
                    if confirm("Stop " + PROVIDERS[slot["provider"]] + " in " + slot["context"]
                               + "? Unsent input, running commands and pending reviews will be lost."):
                        reader.request("stop", context=slot["context"], lease=slot["lease"])
                        message = "Stopping " + slot["context"] + "."
                        slot_index = None
            elif selected:
                if key in (ord("A"), ord("X")) and selected["state"] == "pending":
                    approve = key == ord("A")
                    if approve and scroll + size < len(lines):
                        message = "Read to the end of the request before approving."
                        continue
                    prompt = (
                        ("Approve " if approve else "Reject ")
                        + request_name(selected)
                        + " for "
                        + reader.context
                        + "?"
                    )
                    if confirm(prompt):
                        result = reader.request(
                            "review", id=selected["id"], sha256=selected["sha256"], approve=approve
                        )
                        message = "Decision recorded   ·   " + result["state"]
                        selected = None
                        scroll = 0
            elif key == ord("g") and slots:
                slot_index = 0
            elif key == ord("R") and (info.get("workspace") or {}).get("phase") == "failed":
                reader.request("retry")
                message = "Setup requested."
            elif key == ord("o") and info.get("route") == "pod" and not info.get("connected"):
                provider = info.get("provider") or tmux("show-options", "-gqv", "@pilot_engine_" + reader.context)
                checked(provider in info["providers"], "Choose a provider first.")
                reader.choose(provider)
                tmux("select-pane", "-Z", "-t", "pilot:0.0")
                return
            elif items and key in (10, 13, curses.KEY_ENTER):
                selected = reader.request("detail", id=items[index]["id"])
                scroll = 0
            elif key == ord("s") and active:
                if confirm(
                    "Stop this session? Unsent input, running commands and pending reviews will be lost. Files and history stay."
                ):
                    reader.request("stop", lease=info["lease"])
                    reader.discard()
                    message = "Stopping the session."
            elif key == ord("t") and info.get("connected"):
                if confirm("Disconnect the previous terminal and take over this session?"):
                    reader.choose(info["provider"], takeover=info["connection"])
                    return
            elif key in (ord("c"), ord("v")):
                provider = "codex" if key == ord("c") else "vibe"
                checked(provider in info["providers"], "Unavailable for this context.")
                switch = bool(info.get("provider") and provider != info["provider"])
                if switch and not confirm(
                    "Switch to " + PROVIDERS[provider] + "? It will see all files in /work. "
                    "Any running commands will stop and unapproved requests will expire."
                ):
                    continue
                if active and switch:
                    reader.request("stop", lease=info["lease"])
                    deadline = time.monotonic() + 35
                    screen.erase()
                    put(2, "Waiting for the previous workspace to stop…", 1)
                    screen.refresh()
                    while reader.request("inspect")["state"] != "closed":
                        checked(time.monotonic() < deadline, "Still stopping. Check status again.")
                        time.sleep(0.5)
                reader.choose(provider, switch_from=info["lease"] if switch else None)
                return
        except ERRORS as exc:
            message = (
                clean(exc)[:160]
                if isinstance(exc, RuntimeError)
                else "Lost connection. Check state before retrying."
            )
            selected = None
            scroll = 0


def main():
    mode, home, context = sys.argv[1:]
    reader = Reader(home, context)
    if mode == "terminal":
        terminal(reader)
    elif mode == "controls":
        curses.wrapper(panel, reader)
    else:
        raise ValueError()


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, *ERRORS):
        print("Session unavailable. Use Ctrl-w S to inspect or Alt-l for the reader.")
        sys.exit(1)
