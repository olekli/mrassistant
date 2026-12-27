"""Local file picker for the interactive client. Only the upload watcher talks to the gateway."""

from __future__ import annotations

import argparse
import contextlib
import curses
import os
import subprocess
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path

# Launched with -I in a local tmux popup, outside the provider terminal.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import uploads

CANCEL = ("\x1b", "\x03", "\x07")
ENTER = ("\n", "\r", curses.KEY_ENTER)
BACK = ("\x08", "\x7f", curses.KEY_BACKSPACE)
TAB = ("\t", curses.KEY_BTAB)


@dataclass
class Entry:
    path: Path
    version: list | None  # None marks a directory.


def normalized(value):
    # macOS can list a name in a different Unicode form than the one typed.
    # Match either spelling, but always use the original Entry for file access.
    return unicodedata.normalize("NFC", value).casefold()


def entries(folder):
    rows = []
    with os.scandir(folder) as listing:
        for item in listing:
            if item.name.startswith(".") or not item.name.isprintable():
                continue
            try:
                if item.is_dir(follow_symlinks=False):
                    rows.append(Entry(Path(item.path), None))
                elif uploads.eligible_name(item.name):
                    version = uploads._signature(item.stat(follow_symlinks=False))
                    if version:
                        rows.append(Entry(Path(item.path), version))
            except OSError:
                continue  # An unreadable or disappearing entry cannot be selected.
    return sorted(rows, key=lambda row: (row.version is not None, normalized(row.path.name)))


def size(n):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:g} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def local_path(path):
    try:
        return str(Path("~") / path.relative_to(Path.home()))
    except ValueError:
        return str(path)


def wrap(text, width):
    """Split even long filenames at terminal columns, keeping combining marks."""
    line = []
    used = 0
    for ch in text:
        if not ch.isprintable():
            ch = "�"
        cells = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in "WF" else 1)
        if used + cells > width and line:
            yield "".join(line)
            line = []
            used = 0
        line.append(ch)
        used += cells
    yield "".join(line)


def clip(text, width):
    first = next(wrap(text, width))
    if len(first) == len(text):
        return first
    return next(wrap(first, width - 1)) + "…"


def tail(text, width):
    """Keep the part being edited on screen even in a narrow popup."""
    return clip(text[::-1], max(2, width))[::-1]


def current_context(context):
    return subprocess.check_output(
        ["tmux", "show-options", "-gqv", "@pilot_context"],
        text=True, timeout=3, stderr=subprocess.DEVNULL,
    ).strip() == context


class Browser:
    def __init__(self, host, context):
        self.host = host
        self.context = context
        self.folder = Path.home()
        self.rows = self.visible = []
        self.marked = {}
        self.query = self.notice = ""
        self.editing = None
        self.path_start = False
        self.index = 0
        self.open(self.folder)

    def open(self, folder, *, typing=False):
        try:
            rows = entries(folder)
        except OSError:
            self.notice = "Cannot open this folder. Check local permissions."
            return False
        self.index = next((i for i, row in enumerate(rows) if row.path == self.folder), 0)
        self.folder = folder
        self.query = self.notice = ""
        self.editing = "path" if typing else None
        self.path_start = False
        self.rows = rows
        self.visible = rows
        return True

    def filter(self):
        pattern = normalized(self.query)
        self.index = 0
        if self.editing != "path":
            self.visible = [r for r in self.rows if pattern in normalized(r.path.name)]
            return
        # A folder with a longer name may sort ahead of the exact file.
        self.visible = []
        exact = None
        for row in self.rows:
            name = normalized(row.path.name)
            if name.startswith(pattern):
                if name == pattern and (exact is None or row.path.name == self.query):
                    exact = len(self.visible)
                self.visible.append(row)
        self.index = exact or 0

    def browse(self):
        selected = self.visible[self.index] if self.visible else None
        self.editing = None
        self.query = ""
        self.visible = self.rows
        self.index = self.rows.index(selected) if selected else 0

    def complete(self, reverse):
        if reverse:
            if self.visible:
                self.index = (self.index - 1) % len(self.visible)
            return
        if self.editing == "path" and self.query in (".", "..", "~"):
            self.open(self.typed_folder(), typing=True)
            return
        if not self.visible:
            return
        if len(self.visible) == 1:
            row = self.visible[0]
            if row.version is None:
                self.open(row.path, typing=True)
            else:
                self.editing = "path"
                self.query = unicodedata.normalize("NFC", row.path.name)
            return
        # Keep the prefix intact while cycling, so typing can narrow it further.
        if self.query:
            names = [unicodedata.normalize("NFC", r.path.name) for r in self.visible]
            prefix = os.path.commonprefix([name.casefold() for name in names])
            typed = normalized(self.query)
            if prefix.startswith(typed) and prefix != typed:
                self.editing = "path"
                # Preserve the displayed spelling when case folding is one-to-one.
                spelling = names[0][:len(prefix)]
                self.query = spelling if spelling.casefold() == prefix else prefix
                self.filter()
                return
        self.index = (self.index + 1) % len(self.visible)

    def typed_folder(self):
        # Resolve one component at a time through the same visible directories
        # as keyboard navigation. Never open a path assembled from raw input.
        if self.query == "~":
            return Path.home()
        if self.query == ".":
            return self.folder
        if self.query == "..":
            return self.folder.parent
        name = normalized(self.query)
        matches = [r.path for r in self.visible if r.version is None and normalized(r.path.name) == name]
        if len(matches) == 1:
            return matches[0]
        return next((path for path in matches if path.name == self.query), None)

    def choose(self):
        if not self.visible:
            return []
        row = self.visible[self.index]
        if row.version is None:
            self.open(row.path, typing=self.editing == "path")
            return []
        if self.editing:
            self.browse()
        return list(self.marked.values()) or [row]

    def edit(self, key):
        if key in CANCEL:
            self.browse()
        elif key in TAB:
            self.complete(key == curses.KEY_BTAB)
        elif key in (curses.KEY_UP, curses.KEY_DOWN) and self.visible:
            self.index = (self.index + (1 if key == curses.KEY_DOWN else -1)) % len(self.visible)
        elif key in ENTER:
            if self.editing == "filter":
                self.editing = None
            else:
                return self.choose()
        elif key == "\x15":
            self.query = ""
            self.path_start = True
            self.filter()
        elif key in BACK:
            if not self.query and self.editing == "path":
                folder = self.folder
                if folder != folder.parent and self.open(folder.parent, typing=True):
                    self.query = unicodedata.normalize("NFC", folder.name)
            else:
                self.query = self.query[:-1]
            self.filter()
        elif isinstance(key, str) and key.isprintable():
            if key == "/":
                if not self.query:
                    # A leading slash starts an absolute path. A slash after
                    # completing a directory is already present in the prompt.
                    if self.path_start:
                        self.open(Path("/"), typing=True)
                    return []
                folder = self.typed_folder()
                if folder is not None and self.open(folder, typing=True):
                    return []
            # Keep an invalid component, including its slash, until corrected.
            self.query += key
            self.filter()
        return []

    def key(self, key):
        """Return None to close, a selection to review, or an empty list to continue."""
        self.notice = ""
        if self.editing:
            return self.edit(key)
        if key in CANCEL or key == "q":
            return None
        last = max(0, len(self.visible) - 1)
        if key == "/":
            self.editing = "filter"
            self.path_start = True
        elif key in TAB:
            self.browse()
            self.editing = "path"
            self.path_start = True
        elif key == "~":
            self.open(Path.home())
        elif key == "\x15":
            self.query = ""
            self.filter()
        elif key in ("h", curses.KEY_LEFT, *BACK):
            self.open(self.folder.parent)
        elif key == "r":
            self.open(self.folder)
        elif key == "u" and self.marked:
            return list(self.marked.values())
        elif key in (*ENTER, "l", curses.KEY_RIGHT):
            return self.choose()
        elif key in ("j", curses.KEY_DOWN):
            self.index = min(last, self.index + 1)
        elif key in ("k", curses.KEY_UP):
            self.index = max(0, self.index - 1)
        elif key in ("g", curses.KEY_HOME):
            self.index = 0
        elif key in ("G", curses.KEY_END):
            self.index = last
        elif key == " ":
            if self.visible and (row := self.visible[self.index]).version:
                if self.marked.pop(row.path, None) is None:
                    self.marked[row.path] = row
                self.index = min(last, self.index + 1)
        elif isinstance(key, str) and key.isprintable():
            self.editing = "path"
            self.path_start = True
            self.query = key
            self.filter()
        return []


def draw(screen, title, heading, rows, index, info, keys):
    height, width = screen.getmaxyx()
    screen.erase()

    def put(y, text, style=0):
        if 0 <= y < height and width > 4:
            with contextlib.suppress(curses.error):
                screen.addstr(y, 1, clip(text, width - 3), style)

    color = curses.has_colors() and not os.getenv("NO_COLOR")
    accent = curses.color_pair(1) if color else curses.A_BOLD
    focus = curses.color_pair(2) if color else curses.A_REVERSE
    if height < 9 or width < 40:
        put(0, "Enlarge window or press Esc", accent)
        screen.refresh()
        return
    put(0, title, accent | curses.A_BOLD)
    put(2, heading, curses.A_BOLD)
    count = max(1, height - 8)
    start = min(max(0, index - count // 2), max(0, len(rows) - count))
    for pos in range(start, min(start + count, len(rows))):
        y = 4 + pos - start
        put(y, rows[pos])
        if pos == index:
            screen.chgat(y, 1, width - 2, focus)
    if not rows:
        put(4, "No matching files or folders.", curses.A_DIM)
    put(height - 3, info, accent)
    put(height - 1, keys, curses.A_BOLD)
    screen.refresh()


def review(screen, browser, selection):
    total = sum(row.version[2] for row in selection)
    paths = [f"{size(row.version[2]):>10}   {local_path(row.path)}" for row in selection]
    title = f"Upload to {browser.context}   ·   {browser.host}"
    hint = "Upload copies. Keep originals here."
    if any(row.version[2] > 10 * 1024 * 1024 for row in selection):
        hint = "Over 10 MiB exceeds the /input limit. Uploads still work."
    index = 0
    while True:
        height, width = screen.getmaxyx()
        columns = max(37, width - 3)
        # Never truncate a destination or hide the end of a path on review.
        destination = title
        rows = []
        if clip(title, columns) != title:
            destination = "To   " + browser.context
            rows.extend(wrap("Host   " + browser.host, columns))
        rows.extend(line for path in paths for line in wrap(path, columns))
        index = min(index, len(rows) - 1)
        draw(screen, destination,
             f"Review {len(paths)} {'file' if len(paths) == 1 else 'files'}   ·   {size(total)}", rows, index,
             hint, "y Upload    j/k Move    Esc Back")
        key = screen.get_wch()
        if key in (*CANCEL, "q", "n"):
            return False
        if key in ("j", curses.KEY_DOWN):
            index = min(index + 1, len(rows) - 1)
        elif key in ("k", curses.KEY_UP):
            index = max(index - 1, 0)
        elif key == "y" and height >= 9 and width >= 40:
            try:
                if current_context(browser.context):
                    return True
            except (OSError, subprocess.SubprocessError):
                pass
            browser.notice = "Context changed or unavailable. Reopen the picker."
            return False


def transfers(screen, browser, selection):
    host, context = browser.host, browser.context
    rows = []
    pending = {}
    title = f"Upload to {context}   ·   {host}"
    for i, entry in enumerate(selection):
        draw(screen, title, f"Copying {i + 1} of {len(selection)}", [entry.path.name], 0, "", "")
        try:
            name = uploads.stage_upload(host, context, entry.path, entry.version)
            pending[i] = name
            rows.append("Waiting     " + name)
        except ValueError:
            rows.append("Skipped     " + entry.path.name + "   ·   File changed or ineligible")
        except OSError:
            rows.append("Skipped     " + entry.path.name + "   ·   Check file or permissions")
    index = 0
    skipped = len(rows) - len(pending)
    try:
        while True:
            for i, name in list(pending.items()):
                try:
                    receipt = uploads.upload_receipt(host, context, name)
                except (OSError, ValueError):
                    continue
                if receipt.get("status") == "uploaded":
                    rows[i] = "Uploaded    " + receipt["filename"]
                    del pending[i]
            if pending:
                info = "Keep mrassistant open. Transfers continue after you close this panel."
            elif skipped:
                info = f"{skipped} skipped. Check the files and select them again."
            else:
                info = "Ask the session to list your uploads."
            draw(screen, title, "Server receipts", rows, index, info, "j/k Move    q Close")
            screen.timeout(600 if pending else -1)
            try:
                key = screen.get_wch()
            except curses.error:
                continue
            if key in (*CANCEL, *ENTER, "q"):
                return
            if key in ("j", curses.KEY_DOWN):
                index = min(index + 1, len(rows) - 1)
            elif key in ("k", curses.KEY_UP):
                index = max(index - 1, 0)
    finally:
        screen.timeout(-1)


def prompts(browser, width):
    marked = f"{len(browser.marked)} marked"
    if browser.editing:
        filtering = browser.editing == "filter"
        label = "Filter" if filtering else "Path"
        text = browser.query
        if not filtering:
            text = local_path(browser.folder).rstrip("/") + "/" + text
        if browser.marked:
            label = marked + "   ·   " + label
        info = label + "  " + tail(text + "▏", width - len(label) - 2)
        action = "Use filter" if filtering else "Choose"
        if not filtering and browser.marked and browser.visible and browser.visible[browser.index].version:
            action = "Review marked"
        keys = f"Tab Complete   Shift-Tab Prev   Enter {action}   Ctrl-u Clear   Esc Browse"
        if len(keys) > width:
            keys = f"Tab Complete  Enter {action}  Esc Back"
        if len(keys) > width:
            keys = "Tab Complete  Enter  Esc Browse"
    else:
        info = marked + "   ·   ~ Home    r Refresh"
        if browser.query:
            info = f"{marked}   ·   /{browser.query}   ·   Ctrl-u Clear"
        action = "u Review marked" if browser.marked else "Enter Open/review"
        keys = f"Tab Type path   / Filter   j/k Move   h/l Folder   Space Mark   {action}   Esc Cancel"
        if len(keys) > width:
            keys = f"Tab Type path   / Filter   Space Mark   {action}   Esc"
        if len(keys) > width:
            keys = "Tab Path  / Filter  u Review  Esc" if browser.marked else "Tab Path  / Filter  Enter  Esc"
    return browser.notice or info, keys


def panel(screen, host, context):
    with contextlib.suppress(curses.error):
        curses.curs_set(0)
    curses.set_escdelay(40)
    screen.keypad(True)
    if curses.has_colors() and not os.getenv("NO_COLOR"):
        curses.start_color()
        rich = curses.COLORS >= 256
        curses.init_pair(1, 110 if rich else 6, 0)
        curses.init_pair(2, 231 if rich else 7, 60 if rich else 4)
    browser = Browser(host, context)
    while True:
        rows = []
        for row in browser.visible:
            if row.version is None:
                rows.append("           /   " + row.path.name + "/")
            else:
                mark = "*" if row.path in browser.marked else " "
                rows.append(f"{size(row.version[2]):>10} {mark}   {row.path.name}")
        width = screen.getmaxyx()[1] - 3
        info, keys = prompts(browser, width)
        folder = tail(local_path(browser.folder), width - len("Local files   "))
        draw(screen, f"Upload to {context}   ·   {host}", "Local files   " + folder,
             rows, browser.index, info, keys)
        selection = browser.key(screen.get_wch())
        if selection is None:
            return
        if selection and review(screen, browser, selection):
            transfers(screen, browser, selection)
            return


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", required=True)
    parser.add_argument("--context", required=True)
    args = parser.parse_args()
    if not uploads.CONTEXT.fullmatch(args.context):
        parser.error("Invalid upload context")
    curses.wrapper(panel, args.host, args.context)
