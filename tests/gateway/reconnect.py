#!/usr/bin/env python3
"""Check reconnect decisions while a terminal pane is visible or retained."""

import contextlib
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "examples/pilot"))
import context_session as ui


class Reconnect(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.marker = self.home / "gateway-reader"
        self.marker.touch()
        self.version = True, "codex", "A"
        self.reader = ui.Reader(self.home, "demo")
        self.request = self.reader.request = Mock()
        self.info = dict(
            provider="codex",
            lease=str(uuid4()),
            state="running",
            providers=["codex", "vibe"],
            connected=False,
            ticket=str(uuid4()),
        )
        self.fresh = dict(self.info, ticket=str(uuid4()))
        stack.enter_context(patch.object(ui, "show"))
        stack.enter_context(patch.object(ui.time, "sleep"))
        self.visible = stack.enter_context(
            patch.object(ui, "visibility", return_value=self.version)
        )

    def resume(self):
        return ui.reconnect(self.reader, self.info, self.version)

    def test_only_inspect_can_be_repeated(self):
        self.request.side_effect = [
            OSError(),
            EOFError(),
            dict(self.info, connected=True),
            self.info,
            self.fresh,
        ]
        self.assertEqual(self.resume(), self.fresh)
        self.assertEqual(
            self.request.call_args_list,
            [call("inspect")] * 4 + [call("open", provider="codex", resume=self.info["lease"])],
        )
        self.request.reset_mock()
        self.request.side_effect = [self.info, TimeoutError()]
        with self.assertRaises(TimeoutError):
            self.resume()
        self.assertEqual(self.request.call_count, 2)

    def test_wrong_lease_provider_or_attachment(self):
        for overrides in (
            dict(lease=str(uuid4())),
            dict(provider="vibe"),
            dict(providers=["vibe"]),
            dict(connected=True),
            dict(connection=str(uuid4())),
            dict(state="draining"),
            dict(state="closed"),
        ):
            with self.subTest(**overrides):
                self.request.reset_mock()
                self.request.return_value = dict(self.info, **overrides)
                self.assertIsInstance(self.resume(), str)
                self.assertTrue(self.request.called)
                self.assertEqual(set(c.args for c in self.request.call_args_list), {("inspect",)})

    def test_changed_during_open(self):
        for field in (dict(provider="vibe"), dict(lease=str(uuid4())), dict(ticket=None)):
            self.request.side_effect = [self.info, dict(self.fresh, **field)]
            with self.assertRaises(RuntimeError):
                self.resume()

    def test_legacy_and_login_required(self):
        self.marker.unlink()
        self.assertIn("disconnected", self.resume())
        self.marker.touch()
        (self.home / "login-required").touch()
        self.assertNotIn(":login", self.resume())
        self.marker.write_text('{"profile":"default"}')
        self.assertIn("Alt-l", self.resume())
        self.assertIn(":login", self.resume())
        self.request.assert_not_called()

    def test_no_attach_on_pane_change(self):
        self.request.return_value = self.info
        self.visible.side_effect = [self.version, (True, "codex", "B")]
        self.assertIsNone(self.resume())
        self.request.assert_called_once_with("inspect")

    def test_limit_short_lived_reconnections(self):
        self.request.side_effect = [self.info, self.fresh]
        with patch.object(ui, "relay", return_value=True) as relay:
            self.assertIn("disconnected", ui.attached(self.reader, self.info, self.version))
        self.assertEqual(relay.call_count, 2)
        self.assertEqual(relay.call_args, call(self.reader, self.fresh, self.version, resume=True))

    def test_hidden_terminal_flushes_pending_input_on_every_attach(self):
        # If both the PTY and the socket become readable on disconnect, prefer
        # EOF. Discard input queued during the outage before reading the PTY.
        def visible(_context, connected=False):
            return connected, "codex", "A"

        self.visible.side_effect = visible
        with (
            patch.object(socket, "socket") as sock,
            patch.object(ui, "mark") as mark,
            patch.object(ui, "write"),
            patch.object(ui, "dimensions", return_value=b"\x00\x18\x00\x50"),
            patch.object(ui.termios, "tcflush") as flush,
            patch.object(ui.os, "read") as read,
            patch.object(ui.select, "select") as select,
        ):
            stream = sock.return_value.__enter__.return_value
            stream.recv.side_effect = [b"OK\n", b"OK\n", b""]
            select.return_value = ([0, stream], [], [])
            self.assertFalse(ui.relay(self.reader, self.info, self.version))
            flush.assert_not_called()
            self.assertTrue(ui.relay(self.reader, self.fresh, self.version, resume=True))
            flush.assert_called_once_with(0, ui.termios.TCIFLUSH)
            self.assertEqual(mark.call_args_list, [call(True), call(False)])
            read.assert_not_called()
            self.assertFalse(any(c.args[0].startswith(b"I") for c in stream.sendall.call_args_list))


if __name__ == "__main__":
    unittest.main()
