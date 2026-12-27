#!/usr/bin/env python3
"""Compose the desktop reader and context sessions in a private tmux server."""

import contextlib
import json
import os
import re
import shlex
import shutil
import string
import subprocess
import sys
import tempfile
from pathlib import Path

DB_ENV = "MRASSISTANT_PROTOTYPE_DATABASE_URL"


def workspace_views(cli, env, routes=None, installation=None):
    """Keep pane order identical to the reader's context catalog."""
    catalog = json.loads(
        subprocess.check_output([*cli, "capabilities", "--workspace"], env=env, timeout=10)
    )
    return validated_views(catalog, routes, installation)


def validated_views(catalog, routes, installation=None):
    wrapped = isinstance(catalog, dict)
    if wrapped:
        if catalog.get("requires") != "gdpr-strict":
            raise ValueError("Unsupported workspace policy. Update the client.")
        catalog = catalog.get("policies")
    if not isinstance(catalog, list):
        raise ValueError("Invalid workspace capabilities")
    views = {}
    strict = set()
    dynamic = any("catalog_revision" in policy for policy in catalog)
    if installation is not None:
        installation["dynamic"] = dynamic
    for policy in catalog:
        name, labels = policy["name"], tuple(policy["views"])
        # These labels are used as directory names and literal tmux format fragments.
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name) or not all(
            s.isascii() and s.isalpha() and len(s) <= 16 for s in labels
        ):
            raise ValueError("Invalid workspace label")
        if name in views or policy["default_view"] not in labels or not labels:
            raise ValueError("Invalid workspace capabilities")
        # A legacy server returns a list without policy flags. A catalog
        # requiring strict support must explicitly tag every context.
        flag = policy.get("gdpr-strict", None if wrapped else False)
        if not isinstance(flag, bool) or "gdpr_strict" in policy:
            raise ValueError("Invalid gdpr-strict flag")
        if flag:
            strict.add(name)
        route = policy.get("session_route")
        if dynamic:
            revision = policy.get("catalog_revision")
            space = policy.get("workspace")
            if (
                not isinstance(revision, list)
                or len(revision) != 2
                or not all(type(v) is int and v >= 0 for v in revision)
                or not isinstance(space, dict)
                or route is None
                or "transition_shared" in policy
            ):
                raise ValueError(
                    "Invalid live session catalog. Refresh or upgrade the client."
                )
            if route == "disabled" and space.get("phase") in (
                "preparing",
                "registering",
                "failed",
                "blocked",
                "staged",
            ):
                # The relay can wait for enrollment. Only a fresh server ticket opens a Pod.
                route = "pod"
        if route is not None:
            if route not in ("pod", "disabled") or "Session" in labels:
                raise ValueError("Invalid session route")
            if route == "pod":
                engines = policy.get("session_providers")
                if (
                    not isinstance(engines, list)
                    or not engines
                    or any(p not in ("codex", "vibe") for p in engines)
                    or len(set(engines)) != len(engines)
                    or (flag and engines != ["vibe"])
                ):
                    raise ValueError("Invalid session provider policy")
                if routes is not None:
                    routes[name] = tuple(engines)
                    labels += ("Session",)
        views[name] = labels
    if not views:
        raise ValueError("No workspace contexts available")
    if wrapped and not strict:
        raise ValueError("Missing strict workspace context")
    return views, catalog[0]["default_view"], strict


def navigation(path, reader, monochrome, views, *, live=False,
               pod_panes=None, panel=None, upload_contexts=(), upload_panel=None):
    """Load large formats and bindings from a private file, outside tmux's argv limit."""
    lines = []

    def reader_modes(labels):
        # Like the reader, expose Outbox even on a server whose context
        # policies predate the integrated view. Keep Session at the end.
        if "Outbox" in labels:
            return labels
        i = labels.index("Session") if "Session" in labels else len(labels)
        return (*labels[:i], "Outbox", *labels[i:])

    views = {name: reader_modes(labels) for name, labels in views.items()}

    def control(*args):
        # Quote every literal, including formats beginning with # and empty
        # prefixes. Only the nested bind-key command separator is syntax.
        def quote(arg):
            return arg if arg == r"\;" else "'" + arg.replace("'", r"'\''") + "'"

        lines.append(" ".join(map(quote, args)))

    contexts = tuple(views)
    context = "#{@pilot_context}"
    cursor = "#{@pilot_pick}"
    prefix = "#{@pilot_prefix}"
    combined = "#{@pilot_go}"

    def when(condition, yes, no=""):
        return "#{?" + condition + "," + yes + "," + no + "}"

    def equal(left, right):
        return "#{==:" + left + "," + right + "}"

    def valid(pick):
        return "#{m:*/?*," + pick + "}"

    def by_context(render):
        # Context switches update @pilot_context in the reader, even when
        # Session has focus. Apply the same view list to paint and selection.
        groups = {}
        for name, labels in views.items():
            groups.setdefault(labels, []).append(name)
        result = render(views[contexts[0]])
        for labels, names in list(groups.items())[1:]:
            # One copy of the picker per distinct policy, even for large catalogs.
            member = "#{m:*/" + context + "/*,/" + "/".join(names) + "/}"
            result = when(member, render(labels), result)
        return result

    def saved_format(name, value):
        # Expand at the time of each key press or redraw. Reusing the raw
        # formats keeps the key bindings below tmux 3.2's command size limit.
        control("set-option", "-g", name, value)
        return "#{E:" + name + "}"

    session_available = saved_format(
        "@pilot_session_available",
        by_context(lambda labels: "1" if "Session" in labels else "0"),
    )
    provider = ""
    if pod_panes:
        provider = " · Codex"
        for name in pod_panes:
            engine = when(equal("#{@pilot_engine_" + name + "}", "vibe"), " · Vibe", " · Codex")
            provider = when(equal(context, name), engine, provider)
        provider = saved_format("@pilot_provider", provider)
    # The reader is pane 1. Its inline selectors use the same bars without
    # intercepting text in Session. Ctrl-w g owns both bars while active.
    reader_active = equal("#{pane_index}", "#{pane_active}")
    bar_pick = when(cursor, cursor, when(reader_active, "#{@pilot_reader_pick}"))
    bar_prefix = when(cursor, prefix, "#{@pilot_reader_prefix}")

    # tmux translates RGB to the outer terminal's palette when needed.
    base = "default" if monochrome else "fg=#cccac5,bg=#161616"
    selected = "reverse bold" if monochrome else "fg=#99d5ff bg=#383836 bold underscore"
    focus = "reverse bold underscore" if monochrome else "fg=#f1eee8 bg=#50504f bold underscore"
    accent = "#[bold]" if monochrome else "#[fg=#99d5ff bold]"

    def field(text, size):
        # Typing cannot push the bar to one side. Show the tail of a long
        # query and leave a cell for the no-match indicator.
        query = "#{=-" + str(size) + ":" + text + when(valid(bar_pick), "", "?") + "}"
        return "#{p" + str(size) + ":" + query + "}"

    def row(label, choices, current, width):
        # tmux scrolls the focused list item into view, using the current
        # selection until the user moves the cursor onto another item.
        moving = "#{m:" + label + "/?*," + bar_pick + "}"
        typing = when(combined, "", when("#{m:" + label + "/*," + bar_pick + "}", bar_prefix))
        title = when(
            "#{e|>=:" + width + ",76}",
            " " + when(typing, field(bar_prefix, 8), (label + "s").ljust(8)) + " │ ",
            " " + when(typing, field(bar_prefix, 4), "Ctx " if label == "Context" else "Mode") + " ",
        )
        line = title + "#[list=on align=left]#[list=left-marker]‹#[list=right-marker]›#[list=on]"
        for name in choices:
            active = equal(current, name)
            highlighted = equal(bar_pick, label + "/" + name)
            # Keep the current entry marked while the candidate is moving.
            mark = when(highlighted, "#[list=focus " + focus + "]", when(
                active, "#[" + when(moving, "", "list=focus ") + selected + "]"
            ))
            suffix = ""
            if label == "Context":
                suffix = "#{@count_" + name + "}"
            elif name == "Ledger":
                suffix = " #{@pilot_ledger_attention}"
            elif name == "Session":
                suffix = provider
            line += mark + when(active, "[", " ") + name + suffix + when(active, "]", " ")
            line += "#[list=on default]"
        return line + "#[nolist align=right]"

    header = row("Context", contexts, context, "#{window_width}")
    control("set-option", "-g", "status-position", "top")
    control("set-option", "-g", "status-style", base)
    control("set-option", "-g", "status-format[0]", header)
    # Keep one line of black space under the context bar on taller screens.
    # Owning this gap in tmux keeps it in place across native pager handoffs.
    control("set-option", "-g", "status-format[1]", "" if monochrome else "#[bg=#000000]#{p2048: }")
    for event in ("client-attached", "client-resized"):
        control("set-hook", "-g", event, "set-option -gF status '#{?#{e|>=:#{client_height},30},2,on}'")

    # pane-border-format expands for each pane. The reader has focus when
    # pane 1 is active (or, equivalently, when pane 0 is inactive).
    current = when(reader_active, "#{@pilot_view}", "Session")
    mode_row = saved_format(
        "@pilot_modes",
        by_context(lambda labels: row("Mode", labels, current, "#{pane_width}")),
    )

    def hint(key, name):
        return " " + accent + "Ctrl-w " + key + "#[default] " + name + " "

    # Keep one fixed query slot in the footer. Drop extra hints before
    # truncating the mode list, particularly when Vibe adds its provider tag.
    go = when(combined, " Go " + when(prefix, field(prefix, 13), "type a name  "), hint("g", "Go to…"))
    compact = when(combined, " Go " + field(prefix, 6), " " + accent + "Ctrl-w g#[default] ")
    layout = when(
        session_available,
        hint("z", "#{?window_zoomed_flag,Split,Full}") + hint("o", "Focus"),
    )
    help_key = hint("?", "Help")

    def hints(space):
        # A zoomed pane shares this row with every mode. On an 80-column
        # terminal keep Outbox visible and only show Go while it is in use.
        full_width = space + 18 if space else 22
        compact_width = space + 10 if space else 15
        return (
            when("#{e|>=:#{pane_width}," + str(space + 64) + "}", help_key)
            + when("#{e|>=:#{pane_width}," + str(space + 50) + "}", layout)
            + when("#{e|>=:#{pane_width}," + str(full_width) + "}", go,
                   when("#{e|>=:#{pane_width}," + str(compact_width) + "}", compact,
                        when(combined, compact) if space else ""))
        )
    # Keep one clock on the mode row, including when Session is zoomed.
    # Only the local reader formats the age. No server text enters tmux.
    stamp_color = "" if monochrome else when(
        "#{@pilot_sync_alert}", "#[fg=#ff9c91 bold]", "#[fg=#aba9a4]"
    )
    clock = when(
        "#{@pilot_fetch_short}",
        when("#{e|>=:#{pane_width},64}", "#{p29:#{@pilot_sync}}", "#{p17:#{@pilot_fetch_short}}"),
        "#{p16:#{@pilot_sync}}",
    )
    stamp = when(
        "#{e|>=:#{pane_width},36}",
        when("#{@pilot_sync}", " " + stamp_color + clock + "#[default] "),
    )
    # Show modes once. Prefer the left side in a split, moving to the wider
    # right pane when there would be too little room for the labels.
    footer = when(
        "#{window_zoomed_flag}",
        mode_row + when("#{@pilot_fetch_short}", hints(113), when("#{@pilot_sync}", hints(100), hints(82))) + stamp,
        when(
            "#{==:#{pane_index},#{e|<:#{window_width},165}}",
            mode_row + stamp,
            "#[align=right]" + hints(0),
        ),
    )
    border = "default" if monochrome else "fg=#585856,bg=#161616"
    if not monochrome:
        footer = "#[fg=#cccac5]#[push-default]" + footer
    control("set-option", "-gw", "pane-border-style", border)
    control("set-option", "-gw", "pane-active-border-style", border)
    control("set-option", "-gw", "pane-border-status", "bottom")
    control("set-option", "-gw", "pane-border-format", footer)

    # This server belongs to the workspace. Rebind send-prefix too, so
    # pressing Ctrl-w twice sends a literal Ctrl-w to the active program.
    control("set-option", "-g", "prefix", "C-w")
    control("unbind-key", "-q", "-T", "prefix", "C-b")
    control("bind-key", "-T", "prefix", "C-w", "send-prefix")
    # Detaching destroys this private workspace, even from the session pane.
    control(
        "bind-key", "d", "if-shell", "-F", "#{@pilot_pending}",
        'confirm-before -p "Discard staged triage actions and close? (y/n)" detach-client',
        "detach-client",
    )

    # Bind navigation only while a bar has focus. No movement, Esc or Enter
    # keystroke is typed into the session draft or the reader's command line.
    # Keep rapid j/j/Enter sequences in the key table. By default tmux can
    # mistake closely spaced keystrokes for pasted text and bypass bindings.
    control("set-option", "-g", "assume-paste-time", "0")
    table = "pilot-select"
    stay = ["switch-client", "-T", table]
    sep = r"\;"
    # A placeholder keeps pane IDs stable in contexts without a session.
    # Keep it parked even if the user invokes tmux layout shortcuts directly.
    # Both shortcuts go through the reader so an unfinished edit or pending
    # confirmation gets the same handling as choosing Session in the bar.
    open_session = f"set-option -p -t {reader} @pilot_choice Mode/Session ; send-keys -t {reader} F5"
    for key, command in (
        ("o", "select-pane -Z -t :.+"),
        ("z", "resize-pane -Z"),
        ("M-h", open_session),
        ("M-z", "resize-pane -Z"),
        ("M-s", open_session),
    ):
        table_args = ["-n"] if key.startswith("M-") else []
        control("bind-key", *table_args, key, "if-shell", "-F", session_available, command)
    control("bind-key", "-n", "M-l", "select-pane", "-Z", "-t", reader)
    # Open Outbox through the same local reader handoff as Briefing. It
    # keeps the split and common shortcuts, including context switching.
    for table_name, key, mode in (("root", "M-b", "Briefing"), ("prefix", "O", "Outbox")):
        control(
            "bind-key", "-T", table_name, key,
            "set-option", "-p", "-t", reader, "@pilot_choice", "Mode/" + mode,
            sep, "send-keys", "-t", reader, "F5",
        )
    # F6 and F7 are private reader signals. Session retains its own function keys.
    for key in ("F6", "F7"):
        control("bind-key", "-n", key, "if-shell", "-F", "#{==:#{pane_index},0}", "send-keys " + key)
    control("bind-key", "u", "select-pane", "-Z", "-t", reader, sep, "send-keys", "-t", reader, "F6")
    if live:
        # A project needs human input in the reader, even when invoked from Session.
        control("bind-key", "p", "if-shell", "-F", "#{==:#{pane_index},0}",
                f"select-pane -Z -t {reader} ; send-keys -t {reader} F7")
    # Keep workspace help in the private client, outside both input streams.
    help_rows = []

    def shortcut(key, description, condition=None):
        # A leading '-' keeps the menu row read-only. Cancel the dim style
        # tmux normally uses for disabled commands so the key stays legible.
        label = "-#[nodim]" + accent + key.ljust(8) + "#[default nodim]" + description
        help_rows.extend((when(condition, label) if condition else label, "", ""))

    shortcut("g", "Go to context or mode")
    shortcut("", "Type a name, Tab or j/k to cycle")
    shortcut("", "Enter selects, Esc cancels")
    shortcut("O", "Open Outbox")
    shortcut("u", "Update current context")
    if live and upload_contexts:
        # Compare exact context IDs. No untrusted text enters a shell command.
        available = "".join(when(equal(context, name), "1") for name in upload_contexts)
        shortcut("U", "Upload local files", saved_format("@pilot_upload_available", available))
    if any("Session" in modes for modes in views.values()):
        help_rows.append("")
        shortcut("z", "Split or fill screen")
        shortcut("o", "Focus other pane")
        if live:
            shortcut("p", "Create project from Session")
        if pod_panes:
            shortcut("S", "Session controls and reviews")
            shortcut("P", "Paste staged selection")
            shortcut("R", "Reconnect terminal")
    help_rows.append("")
    shortcut("Ctrl-w", "Send Ctrl-w to active pane")
    shortcut("d", "Close workspace")
    control(
        "bind-key", "?", "display-menu", "-T", "Workspace · Ctrl-w then", "-x", "C", "-y", "C", "--",
        *help_rows,
        "", "Close", "Escape", "display-message -d 1 ''",
    )
    def popup(key, names, argv):
        # tmux 3.2 does not expand formats in popup commands. Bind only
        # validated literal context names and select one at keypress time.
        buttons = []
        for name in names:
            if buttons:
                buttons.append(sep)
            command = shlex.join([*argv, name])
            buttons.extend([
                "if-shell", "-F", equal(context, name),
                "display-popup -E -w 92% -h 84% " + shlex.quote(command),
            ])
        control("bind-key", key, *buttons)

    if pod_panes:
        popup("S", pod_panes, panel)
    if live and upload_contexts:
        popup("U", upload_contexts, upload_panel)
    if pod_panes:
        # tmux 3.2 doesn't expand formats in buffer names. Generate literal
        # bindings keyed by stable pane IDs, outside the argv size limit.
        paste, reconnect = [], []
        for name, pane in pod_panes.items():
            active = equal("#{pane_id}", pane)
            ready = "#{@pilot_attached}"
            if paste:
                paste.append(sep)
                reconnect.append(sep)
            paste.extend([
                "if-shell", "-F", "#{&&:" + active + "," + ready + "}",
                f"paste-buffer -p -d -b pilot-vibe-{name} -t {pane}",
            ])
            reconnect.extend([
                "if-shell", "-F", "#{&&:" + active + ",#{pane_dead}}",
                f"respawn-pane -t {pane} -e MRASSISTANT_RECONNECT=1",
            ])
            restart = "@pilot_restart_" + name
            reconnect.extend([
                sep, "if-shell", "-F", active,
                "set-option -gF " + restart + " '#{?#{==:#{" + restart + "},a},b,a}'",
            ])
        control("bind-key", "P", *paste)
        control("bind-key", "R", *reconnect)

    # Keep completion in tmux, even while the reader is blocked in NeoMutt.
    # Only safe context ID characters enter the pattern.
    catalog = tuple("Context/" + name for name in contexts)

    def mode_items(labels):
        return tuple("Mode/" + name for name in labels)

    def first(items, query=prefix, *, anywhere=False, missing=""):
        result = missing
        pattern = ("*" if anywhere else "") + query + "*"
        for item in reversed(items):
            name = item.split("/")[1]
            test = "#{m:" + pattern + "," + name.lower() + "}"
            result = when(test, item, result)
        return result

    def candidate(query=prefix):
        # A mode may share its name with a user-defined context. Prefer
        # mode prefixes first. Tab can still reach every substring match.
        def jump(labels):
            items = mode_items(labels) + catalog
            preferred = first(items, query)
            anywhere = first(items, query, anywhere=True, missing="Context/")
            return when(valid(preferred), preferred, anywhere)

        return by_context(jump)

    def cycle(delta, items, current):
        # Rotate the candidates so the current choice is considered last.
        result = ""
        selected = when(valid(cursor), cursor, current)
        for i, item in enumerate(items):
            order = [items[(i + n * delta) % len(items)] for n in range(1, len(items) + 1)]
            result += when(equal(selected, item), first(order, anywhere=True, missing=cursor))
        return result

    def moves(bindings):
        for key, query, target in bindings:
            # tmux expands the second format after saving the updated prefix.
            set_query = ["set-option", "-gF", "@pilot_prefix", query]
            set_target = ["set-option", "-gF", "@pilot_pick", target]
            control("bind-key", "-T", table, key, *set_query, sep, *set_target, sep, *stay)

    control("bind-key", "g", "set-option", "-g", "@pilot_go", "1", sep,
            "set-option", "-gu", "@pilot_prefix", sep,
            "set-option", "-gF", "@pilot_pick", "Context/" + context, sep, *stay)
    match = saved_format("@pilot_match", candidate())
    moves(
        (key, "#{=32:" + prefix + key.lower() + "}", match)
        for key in string.ascii_letters + string.digits + "-_"
        if key not in "jkq"
    )
    origin = "Context/" + context
    moves(
        (key, "#{s/.$//:@pilot_prefix}", when(prefix, match, origin))
        for key in ("BSpace", "C-h")
    )
    modes = mode_items(dict.fromkeys(name for labels in views.values() for name in labels))
    full = "".join(
        when(equal(cursor, item), item.split("/")[1].lower()) for item in catalog + modes
    )
    for delta, letter, arrows, tab in [
        (1, "j", ("Right", "Down"), "Tab"),
        (-1, "k", ("Left", "Up"), "BTab"),
    ]:
        target = saved_format(
            "@pilot_step_" + letter,
            by_context(lambda labels: cycle(delta, catalog + mode_items(labels), origin)),
        )
        # A unique match expands to its full name. With an ambiguous prefix
        # preserve the typed text so subsequent Tab presses keep cycling.
        completion = when(valid(cursor), when(equal(cursor, target), full, prefix), prefix)
        # Lowercase k in "task" extends a matching prefix instead of moving.
        extended = prefix + letter
        filtered = when(valid(cursor), prefix)
        # When a letter extends the name, prefer the normal text match. Cycling
        # here would jump away from Task if a context was also called "task".
        control("bind-key", "-T", table, letter,
                "set-option", "-gF", "@pilot_extending", when(prefix, valid(candidate(extended))), sep,
                "set-option", "-gF", "@pilot_prefix", when("#{@pilot_extending}", extended, filtered), sep,
                "set-option", "-gF", "@pilot_pick", when("#{@pilot_extending}", match, target), sep,
                *stay)
        moves(
            [
                (tab, completion, target),
                *((key, filtered, target) for key in arrows),
            ]
        )
    clear = ["set-option", "-gu", "@pilot_prefix", sep, "set-option", "-gu", "@pilot_pick",
             sep, "set-option", "-gu", "@pilot_go"]
    for key in ("Escape", "q", "C-c"):
        control("bind-key", "-T", table, key, *clear)
    control("bind-key", "-T", table, "Any", *stay)
    control(
        "bind-key",
        "-T",
        table,
        "Enter",
        "if-shell",
        "-F",
        valid(cursor),
        f"set-option -pF -t {reader} @pilot_choice '{cursor}' ; "
        "set-option -gu @pilot_prefix ; set-option -gu @pilot_pick ; "
        f"set-option -gu @pilot_go ; send-keys -t {reader} F5",
        "switch-client -T " + table,
    )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def reader_args(neomutt, vim):
    """Keep the same reader options in a standalone terminal and in tmux."""
    args = ["ui"]
    if neomutt:
        args.append("--neomutt")
    if vim:
        args.append("--vim")
    return args


def clipboard_command(env):
    """Fixed local helpers only. The selection always travels on stdin."""
    if sys.platform == "darwin":
        return "/usr/bin/pbcopy"
    path = env.get("PATH")
    if env.get("WAYLAND_DISPLAY") and shutil.which("wl-copy", path=path):
        return "wl-copy"
    if env.get("DISPLAY"):
        if shutil.which("xclip", path=path):
            return "xclip -selection clipboard -in >/dev/null"
        if shutil.which("xsel", path=path):
            return "xsel --clipboard --input"
    return None


def configure_copy(queue, env, mouse):
    # Don't allow a pane to set the clipboard via escape sequences. Only
    # local user bindings can pipe a selection to the clipboard helper.
    queue("set-option", "-s", "set-clipboard", "off")
    command = clipboard_command(env)
    if not command:
        return
    queue("set-option", "-s", "copy-command", command)
    queue("set-option", "-gw", "mode-keys", "vi")
    for key, action in [("v", "begin-selection"), ("y", "copy-pipe-and-cancel")]:
        queue("bind-key", "-T", "copy-mode-vi", key, "send-keys", "-X", action)
    queue(
        "bind-key", "-T", "prefix", "Y", "run-shell",
        "tmux capture-pane -p -t '#{pane_id}' | " + command,
    )
    if mouse:
        queue("set-option", "-g", "mouse", "on")
        # A TUI can request mouse tracking. Reserve left drags for tmux
        # even then, without sending a stray press to the application.
        queue("bind-key", "-n", "MouseDown1Pane", "select-pane", "-Z", "-t", "=")
        queue("bind-key", "-n", "MouseDrag1Pane", "copy-mode", "-M")
        queue("unbind-key", "-q", "-n", "MouseDown2Pane")


def upload_destinations(remote, views, advertised):
    # Match the upload worker's trust boundary, then intersect with this
    # workspace's own validated catalog, including any disabled sessions.
    if not (remote and isinstance(advertised, list) and 1 <= len(advertised) <= 32
            and all(isinstance(name, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name)
                    for name in advertised)):
        return ()
    return tuple(name for name, modes in views.items()
                 if name in advertised and "Session" in modes)


def relay_command(home, name):
    relay = Path(__file__).resolve().parents[1] / "pilot/context_session.py"
    return [sys.executable, "-IBu", str(relay), "terminal", str(home), name]


@contextlib.contextmanager
def workspace(
    root, cli, env=None, *, neomutt=False, vim=False, remote=None, mouse=True, session="codex",
    upload_contexts=None, offline_command=None,
):
    """Keep one reader and an independent composer per context in a private tmux."""
    child_env = dict(os.environ if env is None else env)
    keywords = child_env.pop("MRASSISTANT_KEYWORDS", None)
    term = child_env.get("TERM", "")
    rgb = child_env.get("COLORTERM", "").lower() in ("truecolor", "24bit") or term.endswith("-direct")
    for key in ("TMUX", "TMUX_PANE", DB_ENV, "OPENAI_API_KEY", "CODEX_API_KEY", "MISTRAL_API_KEY"):
        child_env.pop(key, None)
    if session not in ("codex", "vibe"):
        raise ValueError("Choose codex or vibe for Session")
    routes = {}
    installation = {}
    views, initial_view, strict = workspace_views(cli, child_env, routes, installation)
    dynamic = installation.get("dynamic") and remote
    uploads = upload_destinations(remote, views, upload_contexts)
    relay = Path(__file__).resolve().parents[1] / "pilot/context_session.py"
    if routes and (not remote or not relay.is_file()):
        raise ValueError("Context sessions require the live launcher.")
    # The desktop requires a server-issued ticket even on a stale catalog.
    # Only the offline layout tests supply a local terminal stub.
    offline = {name for name, modes in views.items() if "Session" in modes} - routes.keys()
    child_env.pop("MRASSISTANT_RECONNECT", None)
    child_env.pop("MRASSISTANT_PROTOTYPE_POD_CONTEXTS", None)
    if offline:
        if remote:
            raise ValueError("Shared sessions have retired. Update the server or use --standalone.")
        if session == "vibe" or offline & strict:
            raise ValueError("Vibe requires the live launcher. Use the offline reader.")
        if not offline_command:
            raise ValueError("Session requires a context-scoped server connection.")
    initial = next(iter(views))
    worker = root / "home/worker"
    contexts = worker / "contexts"
    for name in views:
        (contexts / name).mkdir(mode=0o700, parents=True, exist_ok=True)
    child_env["MRASSISTANT_DATA_DIR"] = str(worker)
    child_env["MRASSISTANT_PROTOTYPE_DIR"] = str(root / "home")
    with tempfile.TemporaryDirectory(prefix="mra-work-", dir="/tmp") as tmp:
        tmux = ["tmux", "-S", str(Path(tmp) / "tmux"), "-f", "/dev/null"]

        def control(*args):
            if args[0] == "attach-session":
                subprocess.run([*tmux, *args], env=child_env, check=True)
                return
            return subprocess.check_output(
                [*tmux, *args], text=True, timeout=10, env=child_env
            ).strip()

        # No prompt on startup. A user can paste a selection from the reader
        # into the composer and decide when to send it.
        size = shutil.get_terminal_size((150, 35))
        # Avoid a tmux subprocess round trip for every parked context,
        # option and binding. Split before tmux 3.2's command size limit.
        queued = []
        queued_size = 0

        def flush():
            nonlocal queued_size
            if not queued:
                return ""
            result = control(*queued)
            queued.clear()
            queued_size = 0
            return result

        def queue(*args):
            nonlocal queued_size
            size = sum(len(arg.encode()) + 1 for arg in args) + 2
            output = flush() if queued_size + size > 4096 else ""
            if queued:
                queued.append(";")
            queued.extend(args)
            queued_size += size
            return output

        def pane_command(name):
            # Only pilot starts immediately. The reader swaps a parked pane
            # into place and signals its first start on context change.
            command = offline_command
            if "Session" not in views[name]:
                # A sessionless context still needs a stable paired pane.
                command = ["/bin/sh", "-c", "echo 'Session unavailable for this context. Ctrl-w o returns to the reader.'; exec sleep 2147483647"]
            elif name in routes:
                command = relay_command(root / "home", name)
            # A quick connection failure must leave the reader usable.
            if name != initial or name in routes:
                # Respawns skip the one-time channel even after several swaps.
                wait = '[ "$MRASSISTANT_RECONNECT" = 1 ] || tmux wait-for "$0"'
                command = [
                    "/bin/sh",
                    "-c",
                    wait + ' && exec "$@"',
                    "start-" + name,
                    *command,
                ]
            return (
                "new-session",
                "-dP",
                "-F",
                "#{pane_id}",
                "-s",
                "pilot" if name == initial else "parked-" + name,
                "-x",
                str(size.columns),
                "-y",
                str(size.lines),
                "-c",
                str(contexts / name),
                "--",
                *command,
            )

        try:
            # Start pilot last so commands without a target default to the
            # visible session, even before a terminal attaches.
            names = list(reversed(views))
            created = []
            for name in names:
                created.extend(queue(*pane_command(name)).splitlines())
            created.extend(flush().splitlines())
            if len(created) != len(names) or not all(re.fullmatch(r"%\d+", item) for item in created):
                raise RuntimeError("Cannot initialize the private workspace")
            panes = dict(zip(names, created))
            work = panes[initial]
            # The pane IDs stay stable even if a session process exits.
            for pane in panes.values():
                queue("set-option", "-p", "-t", pane, "remain-on-exit", "on")
            for name, engines in routes.items():
                engine = session if session in engines else engines[0]
                queue("set-option", "-g", "@pilot_engine_" + name, engine)
            if initial in routes:
                queue("wait-for", "-S", "start-" + initial)
            # Keep Esc responsive while allowing Alt and function-key sequences.
            queue("set-option", "-s", "escape-time", "10")
            queue("set-option", "-g", "@pilot_view", initial_view)
            # Give the reader's ncurses programs a widely available colour
            # terminfo entry. tmux maps RGB to indexed colours for older clients.
            queue("set-option", "-s", "default-terminal", "screen-256color")
            if rgb and re.fullmatch(r"[a-zA-Z0-9._+-]{1,64}", term):
                queue("set-option", "-as", "terminal-features", term + ":RGB")
            # tmux 3.2 can deliver the zoom resize after the first frame.
            # Give the split PTY to a placeholder and start the reader on a
            # fresh, full-width PTY once the layout is ready.
            flush()
            reader = control(
                "split-window",
                "-t",
                work,
                "-h",
                # Ubuntu tmux 3.4 rejects the legacy -p option on detached panes.
                "-l",
                "58%",
                "-P",
                "-F",
                "#{pane_id}",
                "--",
                "tmux",
                "wait-for",
                "reader-placeholder",
            )
            queue("resize-pane", "-Z", "-t", reader)
            queue("set-option", "-g", "@pilot_context", initial)
            # Only the local reader should receive these literals. A tmux
            # -e argument could exceed its size limit or end in a command
            # separator. Read the private file as data, never shell code.
            local_reader = []
            if keywords:
                terms = Path(tmp) / "keywords"
                terms.write_bytes(os.fsencode(keywords))
                local_reader = [
                    "/bin/sh", "-c",
                    'MRASSISTANT_KEYWORDS="$(cat "$0")" || exit 1; '
                    'export MRASSISTANT_KEYWORDS; exec "$@"',
                    str(terms),
                ]
            config = Path(tmp) / "navigation.conf"
            # Keep the user's profile and local paths out of tmux format
            # expansion. The popup passes only a literal context argument.
            upload = Path(tmp) / "upload"
            if uploads or dynamic:
                cmd = shlex.join([
                    sys.executable, "-IB", str(relay.with_name("upload_browser.py")),
                    "--host", remote, "--context",
                ])
                upload.write_text('exec ' + cmd + ' "$1"\n')
            navigation(
                config, reader, bool(child_env.get("NO_COLOR")), views,
                live=bool(remote),
                pod_panes={name: panes[name] for name in routes},
                panel=[sys.executable, "-IB", str(relay), "controls", str(root / "home")],
                upload_contexts=uploads, upload_panel=["/bin/sh", str(upload)],
            )
            queue("source-file", str(config))
            configure_copy(queue, child_env, mouse)
            if strict or routes:
                # tmux's generic paste and chooser can pull a named session
                # buffer into another context, including a Codex session.
                for key in ("]", "="):
                    queue("unbind-key", "-q", key)
                queue("unbind-key", "-q", "-n", "MouseDown2Pane")
            flush()
            layout = Path(tmp) / "panes.json"
            reload_args = []
            if dynamic:
                layout.write_text(json.dumps({
                    "panes": panes, "engines": routes, "reader": reader, "session": session,
                    "home": str(root / "home"), "strict": sorted(strict),
                    "monochrome": bool(child_env.get("NO_COLOR")),
                }))
                reload_args = ["-e", "MRASSISTANT_FLEET_LAYOUT=" + str(layout), "-e",
                               "MRASSISTANT_FLEET_SCRIPT=" + str(Path(__file__).resolve()),
                               "-e", "MRASSISTANT_FLEET_PYTHON=" + sys.executable]
            reader_cmd = [*local_reader, *cli, *reader_args(neomutt, vim)]
            control(
                "respawn-pane",
                "-k",
                "-t",
                reader,
                "-c",
                str(contexts / initial),
                "-e",
                "MRASSISTANT_PROTOTYPE_WORK_PANE=" + work,
                "-e",
                "MRASSISTANT_PROTOTYPE_WORK_PANES=" + ",".join(panes[name] for name in views),
                "-e",
                "MRASSISTANT_PROTOTYPE_WORK_CONTEXTS=" +
                ",".join(("!" if name in strict else "") + name for name in views),
                "-e",
                "MRASSISTANT_PROTOTYPE_SESSION=" + session,
                "-e",
                "MRASSISTANT_PROTOTYPE_POD_CONTEXTS=" + ",".join(routes),
                "-e",
                "MRASSISTANT_PROTOTYPE_UPLOAD_CONTEXTS=" + ",".join(uploads),
                *reload_args,
                *(["-e", "COLORTERM=truecolor"] if rgb else []),
                "--",
                *reader_cmd,
            )
            yield control, work, reader
        finally:
            # Only the private server created for this invocation.
            subprocess.run(
                [*tmux, "kill-server"],
                check=False,
                env=child_env,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )


def update_layout(layout, payload):
    """Update only validated private pane bindings. Never respawn an existing terminal."""
    state = json.loads(layout.read_text())
    panes = state["panes"]
    routes = {}
    views, _, strict = validated_views(payload["catalog"], routes)
    uploads = upload_destinations(True, views, payload["uploads"])
    reader = state["reader"]
    if reader != os.environ.get("TMUX_PANE") or not set(panes) <= views.keys():
        raise ValueError("The pane layout changed. Reopen when ready.")
    before = state["engines"]
    if any(
        (n in before) != (n in routes) or (n in strict) != (n in state["strict"])
        for n in panes
    ):
        raise ValueError("Session policy changed. Reopen after saving work.")
    home = Path(state["home"])
    relay = Path(__file__).resolve().parents[1] / "pilot/context_session.py"

    def run(*args):
        return subprocess.check_output(
            ["tmux", *args], text=True, timeout=6, stdin=subprocess.DEVNULL
        ).strip()

    for name in views:
        if name in panes:
            continue
        if name not in routes:
            raise ValueError("New contexts require a private session route.")
        folder = home / "worker/contexts" / name
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        parked = "parked-" + name
        # A previous refresh may have stopped between creating and recording the pane.
        if run("list-sessions", "-F", "#{session_name}").splitlines().count(parked):
            target = run(
                "display-message", "-p", "-t", "=" + parked + ":0.0", "#{pane_id}"
            )
        else:
            target = run(
                "new-session",
                "-dP",
                "-F",
                "#{pane_id}",
                "-s",
                parked,
                "-c",
                str(folder),
                "--",
                "/bin/sh",
                "-c",
                '[ "$MRASSISTANT_RECONNECT" = 1 ] || tmux wait-for "$0"; exec "$@"',
                "start-" + name,
                *relay_command(home, name),
            )
        if not re.fullmatch(r"%[0-9]+", target) or target in panes.values():
            raise ValueError("Invalid private session pane.")
        engine = (
            state["session"] if state["session"] in routes[name] else routes[name][0]
        )
        run(
            "set-option",
            "-p",
            "-t",
            target,
            "remain-on-exit",
            "on",
            ";",
            "set-option",
            "-g",
            "@pilot_engine_" + name,
            engine,
        )
        panes[name] = target
    config = layout.with_name("navigation.conf")
    navigation(
        config,
        reader,
        state["monochrome"],
        views,
        live=True,
        pod_panes={name: panes[name] for name in routes},
        panel=[sys.executable, "-IB", str(relay), "controls", str(home)],
        upload_contexts=uploads,
        upload_panel=["/bin/sh", str(layout.with_name("upload"))],
    )
    run("source-file", str(config))
    updated = layout.with_suffix(".new")
    updated.write_text(json.dumps(dict(state, engines=routes, strict=sorted(strict))))
    updated.replace(layout)
    return panes


if __name__ == "__main__":
    if sys.argv[1:] != ["--reload-layout"]:
        sys.exit("Open the reader with mrassistant app")
    print(json.dumps(update_layout(Path(os.environ["MRASSISTANT_FLEET_LAYOUT"]),json.load(sys.stdin))))
