#!/usr/bin/env python3
"""Build a dedicated macOS kitty app for the installed mrassistant client."""

import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

IDENTIFIER = "org.codeberg.okl.mrassistant.launcher"
KITTY_ID = "net.kovidgoyal.kitty"

# Requesting native fullscreen during Launch Services startup can leave kitty
# stuck in a transition, ignoring even the green button (kitty issue 7448).
# This watcher runs inside the dedicated kitty process, before the HTTPS session
# is needed. The first resize is the initial layout of the new window.
FULLSCREEN_WATCHER = """\
from kitty.fast_data_types import (
    WINDOW_FULLSCREEN, add_timer, change_os_window_state, current_focused_os_window_id,
)

started = False


def on_resize(boss, window, data):
    global started
    if started:
        return
    started = True
    target = window.os_window_id

    def enter_fullscreen(timer_id):
        if current_focused_os_window_id() == target:
            change_os_window_state(WINDOW_FULLSCREEN, target)

    # Let macOS finish switching Spaces. Set the state once, never toggle it.
    add_timer(enter_fullscreen, 0.8, False)
"""


def kitty_bundle():
    # A CLI installed by Homebrew can be a symlink into the application.
    candidates = [Path.home() / "Applications/kitty.app", Path("/Applications/kitty.app")]
    if executable := shutil.which("kitty"):
        path = Path(executable).resolve()
        if path.parts[-3:] == ("Contents", "MacOS", "kitty"):
            candidates.insert(0, path.parents[2])
    for app in candidates:
        plist = app / "Contents/Info.plist"
        if plist.is_file() and plistlib.loads(plist.read_bytes()).get("CFBundleIdentifier") == KITTY_ID:
            return app.resolve()
    raise ValueError("Install kitty.app in Applications or put its kitty executable on PATH.")


def kitty_config():
    # Reuse the normal config by reference, including its relative includes.
    # Launch arguments and the startup watcher live in our private directory.
    if custom := os.environ.get("KITTY_CONFIG_DIRECTORY"):
        locations = [Path(custom)]
    else:
        roots = [
            os.environ.get("XDG_CONFIG_HOME"),
            Path.home() / ".config",
            Path.home() / "Library/Preferences",
            *os.environ.get("XDG_CONFIG_DIRS", "").split(os.pathsep),
        ]
        locations = [Path(root) / "kitty" for root in roots if root]
    for location in locations:
        config = location.expanduser().absolute() / "kitty.conf"
        if config.is_file():
            return config


def launcher_font_size(kitty, config):
    # font_size is absolute. Ask the original kitty to resolve includes and
    # defaults so reinstalling the launcher never compounds the increase.
    size = subprocess.check_output(
        [
            kitty, "+runpy",
            "import sys; from kitty.config import load_config; "
            "print(load_config(*sys.argv[1:], accumulate_bad_lines=[]).font_size)",
            *([str(config)] if config else []),
        ],
        text=True,
        timeout=10,
    )
    return float(size) + 2.0  # One default Ctrl-Shift-Plus step in kitty.


def launcher_args(binary, shell, kitty, profile=None):
    # Finder's PATH may lack Cargo, Homebrew, tmux and the user's editor.
    # Keep the installed client path, and use the login shell for its tools.
    config = kitty_config()
    return [
        "--single-instance=no",
        "--session=none",
        "--title",
        "mrassistant",
        *(["--config", str(config)] if config else []),
        "--override",
        "env=KITTY_CONFIG_DIRECTORY",
        "--override",
        f"font_size={launcher_font_size(kitty, config)}",
        "--override",
        "macos_window_resizable=yes",
        "--override",
        "macos_traditional_fullscreen=no",
        "--override",
        "watcher=mrassistant-fullscreen.py",
        "--override",
        "map=ctrl+cmd+f toggle_fullscreen",
        "--override",
        "macos_hide_from_tasks=no",
        "--override",
        "macos_quit_when_last_window_closed=yes",
        "--override",
        "map=ctrl+space",
        "--override",
        "map=ctrl+t",
        str(shell),
        "-lic",
        "exec " + shlex.join(command(binary, profile)),
    ]


def build_app(source, app, target, binary, shell, profile=None):
    # The running process must be this bundle's executable. A symlink into
    # kitty.app resolves back to the original bundle, as does 'open -a kitty'.
    # Copy only locally. Preserve framework symlinks, never use hard links.
    contents = source / "Contents"
    resources = contents / "Resources"
    for path in (contents, contents / "MacOS", resources, contents / "Info.plist", contents / "MacOS/kitty"):
        if path.is_symlink() or not path.exists():
            raise ValueError(f"Unsupported kitty bundle at {path}")
    info = plistlib.loads((contents / "Info.plist").read_bytes())
    if (info.get("CFBundleIdentifier"), info.get("CFBundleExecutable")) != (KITTY_ID, "kitty"):
        raise ValueError(f"Expected a kitty application at {source}")

    def exclude(path, _names):
        # No duplicate Quick Access app, cached custom icon or kitty asset catalog.
        return {
            source: {"Icon\r"},
            contents: {"kitty-quick-access.app", "_CodeSignature", "Info.plist"},
            resources: {"Assets.car", "mrassistant.icns", "mrassistant-launch"},
        }.get(Path(path), set())

    shutil.copytree(source, app, symlinks=True, copy_function=shutil.copy, ignore=exclude)
    dest = app / "Contents/Resources"
    # Packages installed system-wide can have read-only modes. Adjust
    # only our copy's directories and main executable before signing.
    for path in (app, app / "Contents", dest, app / "Contents/MacOS", app / "Contents/MacOS/kitty"):
        path.chmod(path.stat().st_mode | 0o200)
    config = dest / "mrassistant-launch"
    config.mkdir()
    (config / "mrassistant-fullscreen.py").write_text(FULLSCREEN_WATCHER, encoding="utf-8")
    (config / "macos-launch-services-cmdline").write_text(
        shlex.join(launcher_args(binary, shell, contents / "MacOS/kitty", profile)) + "\n", encoding="utf-8"
    )
    shutil.copyfile(Path(__file__).with_name("mrassistant.icns"), dest / "mrassistant.icns")
    # Keep the original application as the handler for files, URLs and Services.
    for key in ("CFBundleIconName", "CFBundleIcons", "CFBundleDocumentTypes", "CFBundleURLTypes", "NSServices"):
        info.pop(key, None)
    info.update(
        CFBundleIdentifier=IDENTIFIER,
        CFBundleName="mrassistant",
        CFBundleDisplayName="mrassistant",
        CFBundleIconFile="mrassistant.icns",
        LSEnvironment={
            "KITTY_LAUNCHED_BY_LAUNCH_SERVICES": "1",
            "KITTY_CONFIG_DIRECTORY": str(target / "Contents/Resources" / config.name),
        },
    )
    (app / "Contents/Info.plist").write_bytes(plistlib.dumps(info))
    subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", app], check=True)
    subprocess.run(["/usr/bin/codesign", "--verify", "--strict", app], check=True)


def command(binary, profile=None):
    if profile is not None and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}", profile):
        raise ValueError("Invalid launcher profile")
    return [str(binary), "app", *(["--profile", profile] if profile else [])]


def terminal_shortcut(folder, binary, profile=None):
    target = folder / "mrassistant.command"
    marker = "#!/bin/sh\n# Generated by mrassistant app --install-terminal-launcher\n"
    if target.is_symlink() or (target.exists() and not (
        target.is_file() and target.stat().st_uid == os.getuid() and target.stat().st_size <= 8192
        and target.read_text().startswith(marker)
    )):
        raise ValueError("A different file already exists at " + str(target))
    script = marker + 'PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"\nexport PATH\n'
    script += "exec " + shlex.join(command(binary, profile)) + "\n"
    with tempfile.NamedTemporaryFile(mode="w", dir=folder, delete=False) as out:
        out.write(script)
        os.fchmod(out.fileno(), 0o700)
    os.replace(out.name, target)
    print(f"Installed {target}. Open it in Terminal.app.")


def install(binary, *, profile=None, terminal=False):
    if sys.platform != "darwin":
        raise ValueError("Install the Dock launcher on your Mac.")
    shell = Path(os.environ.get("SHELL") or "/bin/zsh")
    for path in (binary, shell):
        if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
            raise ValueError(f"Expected an executable at {path}")
    folder = Path.home() / "Applications"
    folder.mkdir(exist_ok=True)
    if terminal:
        return terminal_shortcut(folder, binary, profile)
    target = folder / "mrassistant.app"
    if target.is_symlink():
        raise ValueError(f"Refusing to replace a symlink at {target}")
    if target.exists():
        try:
            info = plistlib.loads((target / "Contents/Info.plist").read_bytes())
            owned = isinstance(info, dict) and info.get("CFBundleIdentifier") == IDENTIFIER
        except (OSError, plistlib.InvalidFileException):
            owned = False
        if not owned:
            raise ValueError(f"Another application already exists at {target}")

    source = kitty_bundle()
    if source == target.resolve() or folder.resolve().is_relative_to(source):
        raise ValueError("Install from a separate kitty.app.")
    # Verify the complete replacement before retiring the old AppleScript
    # launcher or a previous version of this private app.
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        app = Path(temp) / target.name
        build_app(source, app, target, binary, shell, profile)
        old = Path(temp) / "previous.app"
        if target.exists():
            target.rename(old)
        try:
            app.rename(target)
        except OSError:
            if old.exists():
                old.rename(target)
            raise
    print(f"Installed {target}. Remove any old launcher shortcut and drag this app to the Dock.")


if __name__ == "__main__":
    client = shutil.which("mrassistant")
    if not client:
        sys.exit("Install the mrassistant client before its Dock launcher.")
    try:
        install(Path(client).absolute())
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"Could not install launcher. {error}")
