"""Check app mirror lifetime and a local artifact stream over a local transport socket."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager, nullcontext
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote
from socket_fixture import BINDING, profile_binary, endpoint

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "examples/pilot"))
import connect


class AppMirrorTests(unittest.TestCase):
    def test_explicit_local_flatten(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            parent = (
                root / "mrassistant-artifacts" / BINDING / "prints/files/attachments"
            )
            original = parent / ("a" * 64)
            duplicate = parent / ("b" * 64)
            original.mkdir(parents=True)
            duplicate.mkdir()
            (original / "Plan.pdf").write_bytes(b"one")
            (duplicate / "Plan.pdf").write_bytes(b"two")
            (parent / "Plan.pdf").write_bytes(b"edited")
            (parent / "ordinary").mkdir()
            (parent / ("c" * 64)).symlink_to(parent / "ordinary")
            (parent / "ordinary" / "Other.pdf").write_bytes(b"other")
            unsafe = parent / ("d" * 64)
            unsafe.mkdir()
            (unsafe / "link.pdf").symlink_to(parent / "Plan.pdf")
            (unsafe / "manual").mkdir()
            (unsafe / "manual" / "local").touch()
            (unsafe / ".DS_Store").touch()
            launcher = [
                sys.executable,
                "-IB",
                str(ROOT / "examples/pilot/connect.py"),
                "--binary",
                profile_binary(root),
                "--profile",
                "fixture",
                "--flatten-attachments",
            ]
            env = dict(os.environ, HOME=name, PATH="")

            def invoke(ctx):
                return subprocess.run(
                    [*launcher, ctx], env=env, text=True, capture_output=True
                )

            self.assertNotEqual(invoke("../prints").returncode, 0)
            self.assertEqual((original / "Plan.pdf").read_bytes(), b"one")
            first = invoke("prints")
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertIn("Moved 2", first.stdout)
            self.assertFalse(original.exists() or duplicate.exists())
            self.assertEqual((parent / "Plan.pdf").read_bytes(), b"edited")
            self.assertEqual((parent / "Plan (2).pdf").read_bytes(), b"one")
            self.assertEqual((parent / "Plan (3).pdf").read_bytes(), b"two")
            self.assertTrue((unsafe / "link.pdf").is_symlink())
            self.assertTrue((unsafe / "manual" / "local").is_file())
            self.assertTrue((unsafe / ".DS_Store").is_file())
            self.assertTrue((parent / "ordinary" / "Other.pdf").is_file())
            self.assertIn("Moved 0", invoke("prints").stdout)

    def run_app(self, *options, live=True, dynamic=False):
        events = []

        def check_status(*args, **kwargs):
            events.append("status")
            if dynamic:
                if events.count("status") > 1:
                    return b'{"live":{"installation":"test","catalog_revision":[4,2],"upload_contexts":["work","added"]}}'
                return b'{"live":{"installation":"test","catalog_revision":[1,1],"upload_contexts":["work"]}}'
            return b'{"live":{"upload_contexts":["work"]}}' if live else b"{}"

        def run_command(cmd):
            events.append(cmd[4])
            return 0

        @contextmanager
        def mirror(host, transport):
            self.assertEqual(transport.name, "artifacts.sock")
            self.assertEqual(host, "fixture")
            events.append("start")
            try:
                yield
            finally:
                events.append("stop")

        @contextmanager
        def workspace(root, cli, **kwargs):
            self.assertEqual(kwargs["upload_contexts"], ["work"])
            provider = kwargs["session"]

            def control(*args):
                if provider not in events:
                    (root / "home/reopen-workspace").touch()
                events.append(provider)

            yield control, None, None

        @contextmanager
        def transport(*args, **kwargs):
            with tempfile.TemporaryDirectory() as name:
                root = Path(name)
                (root / "home").mkdir()
                try:
                    status = json.loads(check_status())
                    if not status.get("live"):
                        raise RuntimeError("Not a live installation")
                    yield (
                        root,
                        ["cli", "prototype", "--dir", name],
                        status["live"],
                        "fixture",
                        BINDING,
                    )
                finally:
                    events.append("closed")

        argv = ["app", "--binary", sys.executable, "--profile", "fixture", *options]
        with (
            patch.dict(os.environ),
            patch.object(connect.gateway, "transport", transport),
            patch.object(connect.gateway, "file_lock", return_value=nullcontext()),
            patch.object(sys, "argv", argv),
            patch.object(Path, "is_socket", return_value=True),
            patch.object(subprocess, "check_output", check_status),
            patch.object(subprocess, "call", run_command),
            patch.object(connect, "workspace", workspace),
            patch.object(connect, "artifact_mirror", mirror),
            patch.object(
                connect, "background_uploads", return_value=nullcontext()
            ) as uploads,
            patch.object(
                connect, "background_downloads", return_value=nullcontext()
            ) as downloads,
        ):
            if live:
                self.assertEqual(connect.main(), 0)
            else:
                with self.assertRaisesRegex(RuntimeError, "Not a live installation"):
                    connect.main()
            if live and "--cli" not in options:
                uploads.assert_called_once()
                self.assertEqual(
                    uploads.call_args.kwargs["transport"].name, "upload.sock"
                )
                host, contexts, refresh = uploads.call_args.args
                self.assertEqual((host, contexts), ("fixture", ["work"]))
                if dynamic:
                    self.assertEqual(refresh(), ["work", "added"])
                else:
                    self.assertTrue(callable(refresh))
                downloads.assert_called_once()
                sock, host = downloads.call_args.args
                self.assertEqual((sock.name, host), ("state.sock", "fixture"))
            else:
                downloads.assert_not_called()
                uploads.assert_not_called()
        return events

    def test_dynamic_uploads_receive_the_current_catalog(self):
        self.assertEqual(self.run_app(dynamic=True).count("status"), 2)

    def test_skip_cli_and_unverified_destinations(self):
        self.assertEqual(self.run_app(live=False), ["status", "closed"])
        self.assertEqual(self.run_app("--cli", "list"), ["status", "list", "closed"])

    def test_one_receiver_survives_workspace_reopens(self):
        for provider in ("codex", "vibe"):
            self.assertEqual(
                self.run_app("--session", provider),
                ["status", "start", provider, provider, "stop", "closed"],
            )
        self.assertEqual(
            self.run_app("--standalone"), ["status", "start", "ui", "stop", "closed"]
        )

    def test_real_receiver_and_stream_in_checkout_and_package(self):
        for location in ("src/session/artifact_mirror.py", "artifact_mirror.py"):
            with self.subTest(location=location), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                receiver = home / location
                receiver.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / "src/session/artifact_mirror.py", receiver)
                server = home / "contexts/work"
                files = server / "files"
                (files / "artifacts").mkdir(parents=True)
                (server / "AGENTS.md").touch()
                (files / "private.txt").write_text("private")
                (files / "artifacts/report.bin").write_bytes(b"\0\xffsample")
                (files / "artifacts/exports").mkdir()
                (files / "artifacts/exports/records.csv").write_text("New export")
                (files / "artifacts/exports/records (2).csv").write_text("Grüße\n")
                (files / "artifacts/UpLoads").mkdir()
                (files / "artifacts/UpLoads/from-server.txt").write_text(
                    "only published"
                )
                calls = []

                def stream(conn):
                    with subprocess.Popen(
                        [sys.executable, "-IB", ROOT / "src/artifact_stream.py", home],
                        stdin=conn,
                        stdout=conn,
                    ) as child:
                        calls.append(child)
                        child.wait(timeout=10)

                host = "sample@fixture;alias"
                target = (
                    home
                    / "mrassistant-artifacts"
                    / quote(host, safe="@-_.")
                    / "work/files"
                )
                (target / "exports").mkdir(parents=True)
                edited = target / "exports/records.csv"
                edited.write_text("Personal changes")
                with (
                    patch.object(connect, "__file__", str(home / "connect.py")),
                    patch.object(connect, "ROOT", home),
                    patch.dict(
                        os.environ,
                        HOME=tmp,
                        PATH=tmp,
                        STREAM=str(ROOT / "src/artifact_stream.py"),
                    ),
                    endpoint(stream) as transport,
                    connect.artifact_mirror(host, transport),
                ):
                    report = target / "report.bin"
                    export = target / "exports/records (2).csv"
                    version = target.parent / "versions"
                    deadline = time.monotonic() + 5
                    nested = target.parent / "published/UpLoads/from-server.txt"
                    while time.monotonic() < deadline:
                        if all(p.exists() for p in (report, nested, export)) and list(
                            version.glob("*/exports/records.csv")
                        ):
                            break
                        time.sleep(0.02)
                    self.assertEqual(report.read_bytes(), b"\0\xffsample")
                    self.assertEqual(nested.read_text(), "only published")
                    self.assertEqual(export.read_text(), "Grüße\n")
                    self.assertEqual(edited.read_text(), "Personal changes")
                    (alternative,) = version.glob("*/exports/records.csv")
                    self.assertEqual(alternative.read_text(), "New export")
                    self.assertFalse((target / "UpLoads").exists())
                    self.assertFalse((target / "private.txt").exists())
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0].poll(), 0)


if __name__ == "__main__":
    unittest.main()
