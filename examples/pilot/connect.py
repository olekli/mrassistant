#!/usr/bin/env python3
"""Open the mrassistant reader and isolated Codex or Vibe sessions over HTTPS."""

import argparse
import contextlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "examples/prototype"))
sys.path.insert(0, str(ROOT / "examples/pilot"))
import gateway  # noqa: E402
from attachment_downloads import background_downloads  # noqa: E402
from uploads import background_uploads, upload_status  # noqa: E402
from pilot import DB_ENV, reader_args, workspace  # noqa: E402


def _wait_for_exit(process):
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


@contextlib.contextmanager
def artifact_mirror(host, transport):
    # The installed client unpacks the same receiver beside this launcher.
    receiver = Path(__file__).with_name("artifact_mirror.py")
    if not receiver.is_file():
        receiver = ROOT / "src/session/artifact_mirror.py"
    try:
        mirror = subprocess.Popen(
            [
                sys.executable,
                "-IB",
                receiver,
                host,
                "--socket",
                str(transport),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        print("Artifact mirror unavailable.", file=sys.stderr)
        yield
        return
    try:
        yield
    finally:
        # EOF also works on launcher crashes. The receiver discards partial
        # files and closes its socket before exiting.
        mirror.stdin.close()
        _wait_for_exit(mirror)


@contextlib.contextmanager
def open_reader(binary, args):
    interactive = args.cli is None
    with gateway.transport(
        binary,
        args.profile or "default",
        memory=args.memory_only,
        no_browser=args.no_browser,
        interactive=interactive and sys.stdin.isatty() and sys.stdout.isatty(),
    ) as (root, cli, live, host, _identity):
        uploads = live.get("upload_contexts")
        with contextlib.ExitStack() as session:
            if interactive:
                home = root / "home"
                session.enter_context(gateway.file_lock(host))
                session.enter_context(artifact_mirror(host, home / "artifacts.sock"))
                session.enter_context(background_downloads(home / "state.sock", host))

                def registry():
                    status = json.loads(
                        subprocess.check_output(
                            [*cli, "status"],
                            timeout=10,
                            stdin=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                    )
                    if status["live"]["installation"] != live["installation"]:
                        raise ValueError("Transfer registration changed")
                    return status["live"]["upload_contexts"]

                session.enter_context(
                    background_uploads(
                        host, uploads, registry, transport=home / "upload.sock"
                    )
                )
            yield root, cli, uploads, host


def main():
    parser = argparse.ArgumentParser(
        prog="mrassistant app", description=__doc__, allow_abbrev=False
    )
    transport = parser.add_mutually_exclusive_group()
    transport.add_argument("--profile", help="Stored HTTPS profile (default: default)")
    transport.add_argument(
        "--memory-only",
        metavar="ORIGIN",
        help="Sign in for this app run without a keychain",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Print the login URL with --memory-only",
    )
    parser.add_argument("--binary", type=Path)
    launcher = parser.add_mutually_exclusive_group()
    launcher.add_argument(
        "--install-terminal-launcher",
        action="store_true",
        help="Install a macOS Terminal.app shortcut in ~/Applications and exit",
    )
    launcher.add_argument(
        "--install-launcher",
        action="store_true",
        help="Install the macOS Dock launcher in ~/Applications and exit without connecting",
    )
    local = parser.add_mutually_exclusive_group()
    local.add_argument(
        "--flatten-attachments",
        metavar="CONTEXT",
        help="Move existing local downloads out of hash folders for one context, then exit",
    )
    local.add_argument(
        "--upload-status",
        metavar="CONTEXT",
        help="Show local upload receipts for one context without connecting",
    )
    parser.add_argument(
        "--session",
        choices=("codex", "vibe"),
        help="Interactive sessions (default: MRASSISTANT_SESSION or codex). Strict contexts always use Vibe.",
    )
    reader = parser.add_mutually_exclusive_group()
    reader.add_argument(
        "--builtin",
        dest="neomutt",
        action="store_false",
        help="Use the built-in mail reader (default)",
    )
    reader.add_argument(
        "--neomutt",
        action="store_true",
        help="Start Triage and Mail in NeoMutt (F4 to compare)",
    )
    parser.set_defaults(neomutt=False)
    parser.add_argument(
        "--standalone", action="store_true", help="Open the reader without sessions"
    )
    parser.add_argument(
        "--no-mouse", action="store_true", help="Leave mouse selection to the terminal"
    )
    parser.add_argument(
        "--classic", action="store_true", help="Use the original navigation keys"
    )
    parser.add_argument(
        "--cli", nargs=argparse.REMAINDER, help="Run a single reader command"
    )
    args = parser.parse_args()
    if args.no_browser and not args.memory_only:
        parser.error("--no-browser requires --memory-only")
    if args.install_launcher or args.install_terminal_launcher:
        if (
            args.flatten_attachments is not None
            or args.upload_status is not None
            or args.cli is not None
            or args.session
            or args.neomutt
            or args.standalone
            or args.classic
            or args.no_mouse
            or args.memory_only
        ):
            parser.error("Choose one launcher and optional --profile only")
        from macos_launcher import install

        try:
            install(
                (args.binary or ROOT / "target/release/mrassistant").absolute(),
                profile=args.profile,
                terminal=args.install_terminal_launcher,
            )
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            sys.exit(f"Could not install launcher. {error}")
        return 0
    if args.upload_status is not None or args.flatten_attachments is not None:
        if args.memory_only:
            parser.error("Local file commands need a stored profile")
        executable = args.binary or ROOT / "target/release/mrassistant"
        host = gateway.destination(
            gateway.profile_root(executable, args.profile or "default")
        )
    if args.upload_status is not None:
        if args.cli is not None:
            parser.error("Use --upload-status on its own or with --profile")
        return upload_status(host, args.upload_status)
    if args.flatten_attachments is not None:
        if args.cli is not None:
            parser.error("Use --flatten-attachments on its own or with --profile")
        from flatten_attachments import flatten

        return flatten(host, args.flatten_attachments)
    session = args.session or os.environ.get("MRASSISTANT_SESSION", "codex")
    if not args.standalone and args.cli is None and session not in ("codex", "vibe"):
        parser.error("MRASSISTANT_SESSION must be codex or vibe")
    os.environ.pop(DB_ENV, None)
    binary = args.binary or ROOT / "target/release/mrassistant"
    if not os.access(binary, os.X_OK):
        parser.error("Build with cargo build --release --locked --bin mrassistant")
    if args.neomutt and args.cli is None and not shutil.which("neomutt"):
        parser.error(
            "NeoMutt is unavailable. Omit --neomutt to use the built-in reader."
        )
    with open_reader(binary.resolve(), args) as opened:
        root, cli, uploads, host = opened
        vim = not args.classic
        if args.cli is not None:
            if not args.cli or args.cli[0] not in (
                "status",
                "usage",
                "capabilities",
                "ignored-senders",
                "allow-sender",
                "outbox",
                "list",
                "archive",
                "update",
                "review",
                "edit",
                "session-project",
                "session-control",
            ):
                parser.error("Choose a live client command, e.g. --cli status")
            return subprocess.call([*cli, *args.cli])
        if args.standalone:
            return subprocess.call([*cli, *reader_args(args.neomutt, vim)])
        # Header changes need a new set of private panes and selector bindings.
        marker = root / "home/reopen-workspace"
        while True:
            with workspace(
                root,
                cli,
                neomutt=args.neomutt,
                vim=vim,
                remote=host,
                mouse=not args.no_mouse,
                session=session,
                upload_contexts=uploads,
            ) as (control, _, _):
                control("attach-session", "-t", "pilot")
            if not marker.exists():
                break
            marker.unlink()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f"Could not open mrassistant. {error}")
