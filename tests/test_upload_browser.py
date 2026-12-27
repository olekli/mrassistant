"""Client-only navigation, confirmation, and receipt tests. No network or provider."""

import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "examples/pilot"))
import upload_browser as ui
import uploads


class UploadBrowser(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        home = self.home = Path(folder.name).resolve()
        env = patch.dict(os.environ, HOME=str(home))
        env.start()
        self.addCleanup(env.stop)
        (home / "Reports").mkdir()
        (home / "Reports" / "Ångström.pdf").write_bytes(b"first")
        (home / "Another").mkdir()
        (home / "Another" / "summary.txt").write_bytes(b"second")
        (home / "note.txt").write_text("ordinary")
        (home / ".hidden").touch()
        (home / "partial.tmp").touch()
        (home / "link.pdf").symlink_to(home / "Reports" / "Ångström.pdf")
        (home / "linked").symlink_to(home / "Reports")
        os.mkfifo(home / "not-regular")
        self.ui = ui.Browser("fixture", "demo")

    def keys(self, keys):
        for key in keys:
            result = self.ui.key(key)
        return result

    def test_filter_and_keyboard_navigation(self):
        self.assertEqual([r.path.name for r in self.ui.rows], ["Another", "Reports", "note.txt"])
        self.assertEqual(self.keys("/x\n"), [])
        self.assertEqual(self.ui.visible[0].path.name, "note.txt")
        self.keys("/\x08report\n\n")
        self.assertEqual(self.ui.folder, self.home / "Reports")
        self.assertEqual(self.keys("/ång\n\n")[0].path.name, "Ångström.pdf")
        self.keys("h")
        self.assertEqual(self.ui.rows[self.ui.index].path.name, "Reports")
        self.keys("l~G")
        self.assertEqual(self.keys("\n")[0].path.name, "note.txt")
        self.keys("g/zz")
        self.assertFalse(self.ui.visible)
        self.assertEqual(self.keys("\x1b"), [])
        self.assertIsNone(self.keys("\x1b"))
        self.assertFalse((self.home / "mrassistant-artifacts").exists())

    def test_confirmation_only_for_selected_files_and_current_context(self):
        selection = self.keys("l hjl u")
        self.assertEqual([r.path.name for r in selection], ["summary.txt", "Ångström.pdf"])
        screen = Mock()
        screen.getmaxyx.return_value = (30, 120)
        with patch.object(ui, "draw"), patch.object(ui, "current_context", return_value=False):
            screen.get_wch.return_value = "y"
            self.assertFalse(ui.review(screen, self.ui, selection))
            self.assertIn("Context changed", self.ui.notice)
            screen.get_wch.return_value = "\x1b"
            self.assertFalse(ui.review(screen, self.ui, selection))
        self.assertFalse((self.home / "mrassistant-artifacts").exists())

    def test_receipt_requires_verified_transfer(self):
        selection = self.keys("l hjl u")
        screen = Mock()
        screen.getmaxyx.return_value = (30, 120)
        screen.get_wch.return_value = "y"
        with patch.object(ui, "draw"), patch.object(ui, "current_context", return_value=True):
            self.assertTrue(ui.review(screen, self.ui, selection))
        selection[1].path.write_bytes(b"changed after review")
        frames = []

        def capture(screen, title, heading, rows, *_):
            if heading == "Server receipts":
                frames.append(list(rows))

        def transfer():
            if not frames or len(frames) > 1:
                return "q"
            seen = {}
            for _ in range(2):
                seen = uploads._scan("fixture", "demo", seen, threading.Event(), Mock())
            return "j"

        screen.get_wch.side_effect = transfer
        with patch.object(ui, "draw", side_effect=capture), patch.object(
            uploads, "_transfer", return_value={"filename": "summary (2).txt", "sha256": "a" * 64}
        ) as send:
            ui.transfers(screen, self.ui, selection)
        send.assert_called_once()
        self.assertIn("Waiting", frames[0][0])
        self.assertIn("Skipped", frames[0][1])
        self.assertIn("Uploaded    summary (2).txt", frames[1][0])
        folder = self.home / "mrassistant-artifacts/fixture/demo/files/uploads"
        self.assertEqual([f.name for f in folder.iterdir()], ["summary.txt"])
        self.assertEqual((folder / "summary.txt").read_bytes(), b"second")

    def test_no_upload_on_cancel_and_no_terminal_control_text(self):
        screen = Mock()
        screen.getmaxyx.return_value = (30, 120)
        screen.get_wch.side_effect = ["G", "\n", "\x1b", "q"]
        with patch.object(ui.curses, "curs_set"), patch.object(ui.curses, "set_escdelay"), \
                patch.object(ui.curses, "has_colors", return_value=False), \
                patch.object(ui, "draw"), patch.object(uploads, "stage_upload") as stage:
            ui.panel(screen, "fixture", "demo")
        stage.assert_not_called()
        self.assertNotIn("\x1b", ui.clip("file\x1b[2J", 20))
        self.assertTrue(ui.clip("寿司abc", 5).endswith("…"))

    def test_long_paths_and_destination_remain_visible_on_review(self):
        screen = Mock()
        screen.getmaxyx.return_value = (12, 40)
        screen.get_wch.return_value = "q"
        self.ui.context = "a" * 32
        row = self.keys("G\n")[0]
        row.path = self.home / ("子" * 60) / row.path.name
        with patch.object(ui, "draw") as draw:
            self.assertFalse(ui.review(screen, self.ui, [row]))
        _, title, _, rows, *_ = draw.call_args.args
        self.assertIn(self.ui.context, title)
        self.assertIn(self.ui.host, "".join(rows))
        self.assertIn(ui.local_path(row.path), "".join(rows))
        for line in [title, *rows]:
            self.assertEqual(line, ui.clip(line, 37))

    def test_filter_matches_decomposed_filenames(self):
        (self.home / "A\u030angstro\u0308m.txt").touch()
        self.keys("r/ångström\n")
        self.assertEqual(len(self.ui.visible), 1)
        self.keys("\x15")
        self.assertEqual(len(self.ui.visible), 4)

    def test_complete_folder_then_filename_without_staging(self):
        self.assertEqual(self.keys("an\t"), [])
        self.assertEqual(self.ui.folder, self.home / "Another")
        self.assertEqual(self.keys("SUM\t"), [])
        self.assertEqual(self.ui.query, "summary.txt")
        self.assertEqual(self.keys("\x08t\n")[0].path, self.home / "Another" / "summary.txt")
        self.assertFalse((self.home / "mrassistant-artifacts").exists())

    def test_explicit_path_accepts_shortcut_letters_spaces_and_unicode(self):
        folder = self.home / "Reports" / "July 2026"
        folder.mkdir()
        document = folder / "Held A\u030angstro\u0308m.pdf"
        document.touch()
        self.keys("\trep\tjuly 2026/hELd ång\t")
        self.assertEqual(self.ui.query, "Held Ångström.pdf")
        self.assertEqual(self.keys("\n")[0].path, document)

    def test_absolute_home_and_relative_paths(self):
        self.keys("\t" + str(self.home) + "/Ano\t/")
        self.assertEqual(self.ui.folder, self.home / "Another")
        self.keys("../reports/")
        self.assertEqual(self.ui.folder, self.home / "Reports")
        self.keys("~/rep\t\x7f")
        self.assertEqual((self.ui.folder, self.ui.query), (self.home, "Reports"))
        self.assertEqual(self.keys("\x15not\t\n")[0].path, self.home / "note.txt")

    def test_shared_prefix_cycles_both_ways_and_can_be_refined(self):
        for name in ("Plan A.pdf", "PLAN B.pdf"):
            (self.home / name).touch()
        self.keys("rpl\t")
        self.assertEqual(self.ui.query, "Plan ")
        self.assertEqual(self.ui.index, 0)
        self.keys("\t")
        self.assertEqual(self.ui.index, 1)
        self.ui.key(ui.curses.KEY_BTAB)
        self.assertEqual(self.ui.index, 0)
        self.ui.key(ui.curses.KEY_UP)
        self.assertEqual(self.ui.index, 1)
        self.ui.key(ui.curses.KEY_DOWN)
        self.assertEqual(self.ui.index, 0)
        self.assertEqual(self.keys("b\t\n")[0].path.name, "PLAN B.pdf")

    def test_missing_or_ineligible_input_never_selects_another_file(self):
        for text in (".hidden", "link.pdf", "linked/Ångström.pdf", "partial.tmp", "missing/note.txt"):
            with self.subTest(text=text):
                self.assertEqual(self.keys("\t" + text + "\t\n"), [])
                self.assertEqual(self.ui.folder, self.home)
                self.assertFalse(self.ui.visible)
                self.assertEqual(self.keys("\x1b"), [])
        with patch.object(ui, "entries", side_effect=PermissionError):
            self.assertEqual(self.keys("an\t"), [])
            self.assertIn("Cannot open", self.ui.notice)
            self.assertEqual(self.ui.folder, self.home)
        self.assertEqual(self.keys("\x15note\n")[0].path.name, "note.txt")

    def test_completion_from_filter_and_marking_across_folders(self):
        self.keys("/other\t\x1b/mmary\t")
        self.assertEqual(self.ui.query, "summary.txt")
        self.keys("\x1b h\trep\tång\t\x1b ")
        self.assertEqual([r.path.name for r in self.keys("u")], ["summary.txt", "Ångström.pdf"])

    def test_exact_name_takes_precedence_over_longer_directory(self):
        (self.home / "note.txt archive").mkdir()
        for name in ("note.txt", "NOTE.TXT", "not\t"):
            self.assertEqual(self.keys("r" + name + "\n")[0].path, self.home / "note.txt")

    def test_typing_keeps_the_end_in_view_and_never_treats_y_as_confirmation(self):
        (self.home / ("子" * 25 + " copy.txt")).touch()
        self.keys("r子\t")
        info, keys = ui.prompts(self.ui, 37)
        self.assertEqual(ui.clip(info, 37), info)
        self.assertTrue(info.endswith(" copy.txt▏"))
        self.assertIn("Tab", keys)
        for key in ("\x1b", " ", "/", "\x1b", "\t"):
            self.ui.key(key)
            for width in (37, 60, 75, 120):
                info, keys = ui.prompts(self.ui, width)
                self.assertEqual(ui.clip(info, width), info)
                self.assertEqual(ui.clip(keys, width), keys)
        screen = Mock()
        screen.getmaxyx.return_value = (12, 40)
        screen.get_wch.side_effect = list("\tq y\t\x1bq")
        with patch.object(ui.curses, "curs_set"), patch.object(ui.curses, "set_escdelay"), \
                patch.object(ui.curses, "has_colors", return_value=False), \
                patch.object(ui, "draw"), patch.object(uploads, "stage_upload") as stage:
            ui.panel(screen, "fixture", "demo")
        stage.assert_not_called()


if __name__ == "__main__":
    unittest.main()
