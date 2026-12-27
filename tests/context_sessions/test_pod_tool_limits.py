"""Provider-facing pod tool contracts, with no cluster, model or real files."""

import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / folder)
    for folder in ("context-services", "examples/context-runtime", "examples/pilot")
]
import workspace
from mra_sessions import coordinator


class PodToolLimits(unittest.TestCase):
    def setUp(self):
        self.tools = coordinator.catalog({"git": True, "read_only": False})

    def test_pod_bridge_preserves_pagination_guidance_and_precise_errors(self):
        remote = Mock()
        remote.post.side_effect = lambda path, msg, headers: coordinator.mcp({}, msg, headers)
        bridge = workspace.Bridge(remote)

        def rpc(method, **params):
            msg = dict(jsonrpc="2.0", method=method, id=1, params=params)
            return bridge.handle(msg)["result"]

        scope = {"git": False, "read_only": False}
        with (
            patch.object(coordinator, "checked", return_value=scope),
            patch.object(coordinator, "state", return_value={"result": {}}) as dispatch,
        ):
            tools = {t["name"]: t["description"] for t in rpc("tools/list")["tools"]}
            self.assertNotIn("upload_bytes", tools)
            self.assertIn("limit 1–30 (default 12)", tools["task_list"])
            for args, hint in (
                ({"limit": 100}, "received 100"),
                ({"limit": 31}, "1 to 30"),
                ({"offset": -1}, "offset"),
                ({"limit": True}, "integer"),
                ({"private": 3}, "Allowed fields"),
            ):
                reply = rpc("tools/call", name="task_list", arguments=args)
                self.assertTrue(reply["isError"])
                self.assertIn(hint, reply["content"][0]["text"])
                self.assertNotIn("private", reply["content"][0]["text"])
            dispatch.assert_not_called()
            reply = rpc("tools/call", name="task_list", arguments={"limit": 30})
            self.assertFalse(reply["isError"])
            dispatch.assert_called_once()
            self.assertEqual(dispatch.call_args.args[0]["args"], {"limit": 30})
            # The local bridge consumes the lookup even when the coordinator
            # rejects the draft before sending it to the state service.
            bridge.proof = str(uuid4())
            reply = rpc("tools/call", name="draft_create", arguments={"body": "ü" * 16385})
            self.assertTrue(reply["isError"])
            self.assertIn("reply_context", reply["content"][0]["text"])
            self.assertIsNone(bridge.proof)
            dispatch.assert_called_once()

    def test_receipt_polling_follows_the_advertised_defaults(self):
        status = "mail_download_status"
        download = "mail_download_attachment"
        queued = {"status": "queued", "download_id": str(uuid4())}
        saved = dict(queued, status="saved")
        for name, default in ((status, False), (download, True)):
            desc = self.tools[name]["description"]
            self.assertIn(f"wait defaults to {str(default).lower()}", desc)
            self.assertIs(self.tools[name]["inputSchema"]["properties"]["wait"]["default"], default)
        with (
            patch.object(coordinator, "state") as dispatch,
            patch.object(coordinator, "checked", return_value={"items": [saved]}) as poll,
            patch.object(coordinator.time, "sleep"),
        ):
            dispatch.return_value = {"result": {"items": [queued]}}
            reply = coordinator.call({}, self.tools, {"name": status})
            self.assertFalse(reply["isError"])
            poll.assert_not_called()
            dispatch.return_value = {"result": queued}
            args = dict(message_id="a@example.test", attachment_id="a" * 64)
            reply = coordinator.call({}, self.tools, dict(name=download, arguments=args))
            self.assertFalse(reply["isError"])
            poll.assert_called_once()
            self.assertEqual(poll.call_args.args[0]["action"], status)

    def test_limit_text_survives_clients_that_show_only_the_description(self):
        for name, hints in (
            ("ledger_list", ("30 entries", "next_offset", "default 0")),
            ("ledger_propose", ("index", "0–15")),
            ("calendar_propose", ("window.minutes", "1–1440", "event.title", "350")),
            ("calendar_events", ("1–31", "500")),
            ("git_checkpoint", ("160 UTF-8 bytes", "256 KiB", "4 MiB")),
            ("workspace_propose_export", ("160 UTF-8 bytes", "10 MiB")),
        ):
            for hint in hints:
                self.assertIn(hint, self.tools[name]["description"])

    def test_bad_arguments_are_correctable_before_dispatch(self):
        change = dict(key="PILOT-1", revision=1, action="window")
        window = {"mode": "once", "from": "2026-03-01", "until": "2026-03-01"}
        payment = dict(message_id="private", revision=1, action="payment", value="due")
        with patch.object(coordinator, "state", return_value={"result": {}}) as dispatch:
            for name, args, expected in (
                (
                    "calendar_propose",
                    dict(change, window=dict(window, minutes=1441)),
                    ("window.minutes", "1440"),
                ),
                ("ledger_propose", dict(payment, index=16), ("index", "15")),
                ("ledger_list", dict(offset=-1), ("offset", "0")),
            ):
                reply = coordinator.call({}, self.tools, dict(name=name, arguments=args))
                self.assertTrue(reply["isError"])
                text = reply["content"][0]["text"]
                self.assertNotIn("private", text)
                for part in expected:
                    self.assertIn(part, text)
            dispatch.assert_not_called()
            for minutes in (1, 1440):
                args = dict(change, window=dict(window, minutes=minutes))
                reply = coordinator.call(
                    {}, self.tools, dict(name="calendar_propose", arguments=args)
                )
                self.assertFalse(reply["isError"])
            self.assertEqual(dispatch.call_count, 2)

    def test_local_snapshot_errors_hide_contents_and_explain_limits(self):
        remote = Mock()
        bridge = workspace.Bridge(remote)
        with (
            patch.object(bridge, "invoke", return_value={"base": None}),
            patch.object(workspace, "collect", return_value=[]),
        ):
            for name, args, expected in (
                (
                    "workspace_propose_export",
                    dict(filename="private" + "ü" * 80 + ".txt"),
                    "160 UTF-8 bytes",
                ),
                ("git_checkpoint", dict(summary="private" + "ü" * 80), "160 UTF-8 bytes"),
                ("git_checkpoint", dict(summary="private", deleted=["file.txt"] * 257), "256"),
            ):
                msg = dict(
                    jsonrpc="2.0", method="tools/call", id=1, params=dict(name=name, arguments=args)
                )
                reply = bridge.handle(msg)["result"]
                self.assertTrue(reply["isError"])
                text = reply["content"][0]["text"]
                self.assertIn(expected, text)
                self.assertNotIn("private", text)
            remote.post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
