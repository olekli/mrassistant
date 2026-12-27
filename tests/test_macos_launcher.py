"""Verify the Dock installer without opening kitty, SSH or a real workspace."""

import os
import plistlib
import runpy
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

PILOT = Path(__file__).resolve().parents[1] / "examples/pilot"
sys.path.insert(0, str(PILOT))
import connect  # noqa: E402
import macos_launcher as launcher  # noqa: E402


class LauncherTests(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.home = Path(private.name).resolve()
        self.target = self.home / "Applications/mrassistant.app"
        self.binary = self.home / "Sam's Mac $HOME" / "mrassistant"
        self.binary.parent.mkdir()
        self.binary.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        self.binary.chmod(0o700)
        for mock in (
            patch.object(Path, "home", return_value=self.home),
            patch.dict(os.environ, SHELL="/bin/sh", KITTY_CONFIG_DIRECTORY="",
                       XDG_CONFIG_HOME="", XDG_CONFIG_DIRS=""),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def test_terminal_profile_and_ownership(self):
        with patch.object(sys, "platform", "darwin"):
            launcher.install(self.binary, profile="studio", terminal=True)
            file = self.target.parent / "mrassistant.command"
            self.assertEqual(file.stat().st_mode & 0o777, 0o700)
            self.assertEqual(subprocess.check_output([file], text=True), "app\n--profile\nstudio\n")
            with self.assertRaises(ValueError):
                launcher.install(self.binary, profile="invalid;profile", terminal=True)
            file.write_text("owner script")
            with self.assertRaises(ValueError):
                launcher.install(self.binary, terminal=True)
            self.assertEqual(file.read_text(), "owner script")

    def test_passes_unmodified_keys_and_keeps_paths_quoted(self):
        with patch.object(subprocess, "check_output", return_value="11.0\n") as probe:
            args = launcher.launcher_args(self.binary, "/bin/sh", "kitty")
        self.assertEqual(probe.call_args.args[0][:2], ["kitty", "+runpy"])
        self.assertEqual(len(probe.call_args.args[0]), 3)
        self.assertIn("--single-instance=no", args)
        self.assertIn("--session=none", args)
        self.assertNotIn("--start-as=fullscreen", args)
        self.assertNotIn("--config", args)
        overrides = [args[i + 1] for i, v in enumerate(args) if v == "--override"]
        self.assertEqual(
            overrides,
            [
                "env=KITTY_CONFIG_DIRECTORY",
                "font_size=13.0",
                "macos_window_resizable=yes",
                "macos_traditional_fullscreen=no",
                "watcher=mrassistant-fullscreen.py",
                "map=ctrl+cmd+f toggle_fullscreen",
                "macos_hide_from_tasks=no",
                "macos_quit_when_last_window_closed=yes",
                "map=ctrl+space",
                "map=ctrl+t",
            ],
        )
        example = (PILOT / "kitty-mrassistant.conf").read_text().splitlines()
        self.assertEqual(
            [x.replace(" ", "=", 1) for x in example if x and not x.startswith("#")], overrides
        )
        self.assertEqual(args[-3:-1], ["/bin/sh", "-lic"])
        self.assertEqual(subprocess.check_output(["/bin/sh", "-c", args[-1]], text=True), "app\n")

    def test_native_fullscreen_runs_once_after_layout_and_only_while_focused(self):
        watcher = self.home / "mrassistant-fullscreen.py"
        watcher.write_text(launcher.FULLSCREEN_WATCHER)
        for focused in (41, 0, 42):
            with self.subTest(focused=focused):
                kitty = SimpleNamespace(
                    WINDOW_FULLSCREEN=1, add_timer=Mock(), change_os_window_state=Mock(),
                    current_focused_os_window_id=Mock(return_value=focused),
                )
                with patch.dict(sys.modules, {"kitty.fast_data_types": kitty}):
                    resize = runpy.run_path(str(watcher))["on_resize"]
                first = SimpleNamespace(os_window_id=41)
                resize(None, first, {})
                resize(None, first, {})
                kitty.change_os_window_state.assert_not_called()
                callback, delay, repeat = kitty.add_timer.call_args.args
                self.assertGreater(delay, 0)
                self.assertFalse(repeat)
                callback(1)
                if focused == first.os_window_id:
                    kitty.change_os_window_state.assert_called_once_with(kitty.WINDOW_FULLSCREEN, 41)
                else:
                    kitty.change_os_window_state.assert_not_called()
                # Exiting fullscreen, resizing and opening another window must
                # never force a second fullscreen transition.
                resize(None, first, {})
                resize(None, SimpleNamespace(os_window_id=42), {})
                kitty.add_timer.assert_called_once()

    def test_client_exits_before_connecting_and_rejects_mixed_actions(self):
        argv = ["app", "--binary", str(self.binary), "--install-launcher"]
        with (
            patch.object(sys, "argv", argv),
            patch.object(launcher, "install") as install,
            patch.object(connect, "open_reader") as reader,
        ):
            self.assertEqual(connect.main(), 0)
            install.assert_called_once_with(self.binary, profile=None, terminal=False)
            argv.extend(["--cli", "status"])
            with self.assertRaises(SystemExit) as error, patch("sys.stderr"):
                connect.main()
            self.assertEqual(error.exception.code, 2)
            reader.assert_not_called()

    def fake_kitty(self):
        app = self.home / "Applications/kitty.app"
        contents = app / "Contents"
        (contents / "MacOS").mkdir(parents=True)
        (contents / "MacOS/kitty").write_bytes(b"kitty")
        (contents / "MacOS/kitty").chmod(0o755)
        (contents / "Resources").mkdir()
        (contents / "Resources/Assets.car").write_bytes(b"original")
        (contents / "kitty-quick-access.app").mkdir()
        (contents / "Frameworks").mkdir()
        (contents / "Frameworks/Current").symlink_to("A")
        (contents / "Info.plist").write_bytes(plistlib.dumps({
            "CFBundleExecutable": "kitty", "CFBundleIdentifier": launcher.KITTY_ID,
            "CFBundleIconName": "kitty", "CFBundleIconFile": "kitty.icns",
            "CFBundleDocumentTypes": ["text"], "CFBundleURLTypes": ["http"], "NSServices": ["kitty"],
        }))
        return app

    @patch.object(sys, "platform", "darwin")
    @patch.object(launcher.shutil, "which", return_value=None)
    def test_upgrades_applet_to_a_self_contained_kitty_without_changing_original(self, _which):
        source = self.fake_kitty()
        config = self.home / "Sam's settings" / "kitty.conf"
        config.parent.mkdir()
        config.write_text("include text.conf")
        (config.parent / "text.conf").write_text("font_size 13.5")
        (self.target / "Contents").mkdir(parents=True)
        (self.target / "Contents/Info.plist").write_bytes(plistlib.dumps({
            "CFBundleIdentifier": launcher.IDENTIFIER, "CFBundleExecutable": "applet",
        }))
        with (
            patch.dict(os.environ, KITTY_CONFIG_DIRECTORY=str(config.parent)),
            patch.object(subprocess, "check_output", return_value="13.5\n") as probe,
            patch.object(subprocess, "run") as run,
        ):
            launcher.install(self.binary)
            self.assertEqual(
                [c.args[0][:2] for c in run.call_args_list],
                [["/usr/bin/codesign", "--force"], ["/usr/bin/codesign", "--verify"]],
            )
            launcher.install(self.binary)
            self.assertEqual(probe.call_count, 2)
            for call in probe.call_args_list:
                self.assertEqual(call.args[0][0], source / "Contents/MacOS/kitty")
                self.assertEqual(call.args[0][3:], [str(config)])

        contents = self.target / "Contents"
        info = plistlib.loads((contents / "Info.plist").read_bytes())
        self.assertEqual(info["CFBundleExecutable"], "kitty")
        self.assertEqual(info["CFBundleIdentifier"], launcher.IDENTIFIER)
        self.assertFalse((contents / "MacOS/kitty").samefile(source / "Contents/MacOS/kitty"))
        self.assertTrue((contents / "Frameworks/Current").is_symlink())
        for key in ("CFBundleIconName", "CFBundleDocumentTypes", "CFBundleURLTypes", "NSServices"):
            self.assertNotIn(key, info)
        self.assertFalse((contents / "Resources/Assets.car").exists())
        self.assertFalse((contents / "kitty-quick-access.app").exists())
        self.assertEqual((source / "Contents/Resources/Assets.car").read_bytes(), b"original")
        self.assertEqual(launcher.kitty_bundle(), source.resolve())
        icon = contents / "Resources" / info["CFBundleIconFile"]
        self.assertEqual(icon.read_bytes(), (PILOT / "mrassistant.icns").read_bytes())
        env = info["LSEnvironment"]
        self.assertEqual(env["KITTY_LAUNCHED_BY_LAUNCH_SERVICES"], "1")
        launch = Path(env["KITTY_CONFIG_DIRECTORY"]) / "macos-launch-services-cmdline"
        self.assertTrue(launch.is_relative_to(contents))
        args = shlex.split(launch.read_text())
        self.assertEqual(args[args.index("--config") + 1], str(config))
        self.assertNotIn("--start-as=fullscreen", args)
        self.assertIn("macos_traditional_fullscreen=no", args)
        self.assertIn("watcher=mrassistant-fullscreen.py", args)
        self.assertEqual((launch.parent / "mrassistant-fullscreen.py").read_text(), launcher.FULLSCREEN_WATCHER)
        self.assertIn("font_size=15.5", args)
        self.assertEqual(subprocess.check_output([args[-3], "-c", args[-1]], text=True), "app\n")
        self.assertCountEqual(config.parent.iterdir(), [config, config.parent / "text.conf"])
        self.assertEqual(config.read_text(), "include text.conf")
        self.assertEqual((config.parent / "text.conf").read_text(), "font_size 13.5")

        with (
            patch.object(subprocess, "check_output", return_value="11.0\n"),
            patch.object(subprocess, "run", side_effect=subprocess.CalledProcessError(1, "codesign")),
        ):
            with self.assertRaises(subprocess.CalledProcessError):
                launcher.install(self.binary)
        self.assertTrue(icon.exists())
        self.assertTrue(launch.exists())

    @patch.object(sys, "platform", "darwin")
    def test_never_writes_through_source_resource_link(self):
        source = self.fake_kitty()
        resources = source / "Contents/Resources"
        resources.rename(source / "data")
        resources.symlink_to(source / "data")
        with patch.object(launcher, "kitty_bundle", return_value=source):
            with self.assertRaisesRegex(ValueError, "Unsupported kitty"):
                launcher.install(self.binary)
        self.assertFalse((resources / "mrassistant.icns").exists())
        self.assertFalse(self.target.exists())

    @patch.object(sys, "platform", "darwin")
    def test_refuses_unrelated_app_or_symlink(self):
        self.target.parent.mkdir()
        self.target.symlink_to(self.binary)
        with self.assertRaisesRegex(ValueError, "symlink"):
            launcher.install(self.binary)
        self.target.unlink()
        self.target.mkdir()
        with self.assertRaisesRegex(ValueError, "Another application"):
            launcher.install(self.binary)

    @unittest.skipUnless(sys.platform == "darwin", "Requires macOS with kitty installed")
    def test_native_build(self):
        (self.home / "kitty.conf").write_text("include text.conf\n")
        (self.home / "text.conf").write_text("font_size 13.5\n")
        with patch.dict(os.environ, KITTY_CONFIG_DIRECTORY=str(self.home)):
            launcher.install(self.binary)
        launch = self.target / "Contents/Resources/mrassistant-launch/macos-launch-services-cmdline"
        args = shlex.split(launch.read_text())
        self.assertIn("font_size=15.5", args)
        self.assertNotIn("--start-as=fullscreen", args)
        self.assertTrue((launch.parent / "mrassistant-fullscreen.py").is_file())
        self.assertTrue((self.target / "Contents/MacOS/kitty").is_file())


if __name__ == "__main__":
    unittest.main()
