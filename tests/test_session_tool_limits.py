"""MCP tool discovery and validation without a mailbox or a model."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples/pilot"))
import session_mcp as mcp

UPLOAD = "a" * 64
MESSAGE = {"message_id": "private@example.test"}


class SessionToolLimits(unittest.TestCase):
    def setUp(self):
        self.session = mcp.Session("offline")
        wire = patch.object(mcp, "exchange", return_value={"result": {}})
        self.wire = wire.start()
        self.addCleanup(wire.stop)

    def rpc(self, method, **params):
        request = dict(jsonrpc="2.0", id=1, method=method, params=params)
        return mcp.handle(request, self.session)["result"]

    def call(self, name, args, *errors):
        before = self.wire.call_count
        reply = self.rpc("tools/call", name=name, arguments=args)
        self.assertEqual(reply["isError"], bool(errors), name)
        if not errors:
            self.assertGreater(self.wire.call_count, before)
            return
        self.assertEqual(self.wire.call_count, before)
        text = reply["content"][0]["text"]
        self.assertNotIn("private", text)
        for hint in errors:
            self.assertIn(hint, text)

    def test_pagination_is_visible_even_without_json_schema(self):
        catalog = {t["name"]: t for t in self.rpc("tools/list")["tools"]}
        for name in ("task_list", "mail_search", "mail_thread", "upload_list"):
            spec = catalog[name]
            fields = spec["inputSchema"]["properties"]
            for field, low, high, default in (("limit", 1, 30, 12), ("offset", 0, 100_000_000, 0)):
                self.assertEqual(
                    [fields[field][k] for k in ("minimum", "maximum", "default")],
                    [low, high, default],
                )
                self.assertIn(f"{field} {low}–{high} (default {default})", spec["description"])
            self.assertIn("next_offset", spec["description"])
            args = MESSAGE if name == "mail_thread" else {}
            for page in ({}, {"limit": 1}, {"limit": 30, "offset": 100_000_000}):
                self.call(name, {**args, **page})
                self.wire.assert_called_with("offline", name, {**args, **page})
            for limit in (0, 31, 100):
                self.call(name, dict(args, limit=limit), "limit", "1 to 30", str(limit), "12")
            for offset in (-1, 100_000_001):
                self.call(name, dict(args, offset=offset), "offset", "0 to 100000000")

    def test_non_integer_and_unknown_fields_do_not_echo_inputs(self):
        for limit in (True, False, 2.5, None, "private", ["private"], {"private": 3}):
            self.call("task_list", dict(limit=limit), "limit", "integer", "30")
        self.call("task_list", {"private": "private"}, "Allowed fields", "limit")
        self.call("mail_search", dict(unread=1), "unread", "boolean")
        self.call("mail_thread", {}, "message_id")
        self.call("task_update", dict(key="private", revision=0, action="done"), "revision", "1")

    def test_character_and_byte_offsets_have_their_own_bounds(self):
        with patch.dict(mcp.TOOLS):
            mcp.codex_upload_tools()
            catalog = {t["name"]: t["description"] for t in self.rpc("tools/list")["tools"]}
            attachment = dict(MESSAGE, attachment_id=UPLOAD)
            for name, args, maximum, unit in (
                ("mail_read", MESSAGE, 2**32 - 1, "characters"),
                ("mail_attachment_read", attachment, 2**20 - 1, "characters"),
                ("upload_read", dict(upload_id=UPLOAD), 2**20 - 1, "characters"),
                ("upload_bytes", dict(upload_id=UPLOAD, byte_count=4096), 2**53 - 1, "bytes"),
            ):
                self.assertIn(unit, catalog[name])
                self.assertIn(f"offset 0–{maximum} (default 0)", catalog[name])
                self.call(name, dict(args, offset=maximum))
                self.wire.assert_called_with("offline", name, dict(args, offset=maximum))
                self.call(name, dict(args, offset=maximum + 1), "offset", str(maximum))
            self.call("upload_bytes", dict(upload_id=UPLOAD, byte_count=4097), "byte_count", "4096")
            code = dict(upload_id=UPLOAD, code="private" + "ü" * 4000)
            self.call("upload_python", code, "8000", "UTF-8")

    def test_byte_limits_are_distinct_from_character_limits(self):
        self.call("task_create", dict(title="ü" * 350))
        self.call("task_create", dict(title="ü" * 351), "title", "350 characters")
        for name in ("task_list", "mail_search"):
            self.call(name, dict(query="ü" * 512))
            self.call(name, dict(query="private" + "ü" * 512), "query", "1024 UTF-8 bytes")

    def test_invalid_write_consumes_reply_lookup_without_saving(self):
        copies = [f"private{i}@example.test" for i in range(20)]
        draft = dict(MESSAGE, body="Reply", cc=copies)
        for fields, hint in (
            (dict(cc=copies + ["extra@example.test"]), "20 items"),
            (dict(cc=[copies[0]] * 2), "distinct"),
            (dict(cc=["private" + "ü" * 127]), "254 UTF-8 bytes"),
            (dict(body="private" + "ü" * 16384), "32768 UTF-8 bytes"),
        ):
            self.wire.return_value = {"result": dict(recipient="r@example.test", sender=None)}
            self.call("reply_context", MESSAGE)
            self.call("draft_create", dict(draft, **fields), hint, "reply_context")
            self.call("draft_create", draft, "reply_context")
        self.call("reply_context", MESSAGE)
        self.call("draft_create", draft)
        self.wire.assert_called_with("offline", "draft_create", dict(draft, expected_sender=""))
        self.call("draft_create", draft, "reply_context")

    def test_sandbox_contract_depends_on_negotiated_capabilities(self):
        self.session = mcp.Session("offline", codex=True)
        args = dict(script="echo hello", upload_ids=[UPLOAD])
        for reusable, maximum, default in ((True, 120, 30), (False, 12, 10)):
            hello = dict(lease=str(uuid4()), reusable=reusable, exports=reusable)
            self.wire.return_value = {"result": hello}
            self.rpc("initialize")
            tools = {t["name"]: t for t in self.rpc("tools/list")["tools"]}
            text = tools["sandbox_run"]["description"]
            self.assertIn(f"timeout_seconds 1–{maximum} (default {default})", text)
            self.assertIn("upload_ids 1–4 items", text)
            over = dict(args, timeout_seconds=maximum + 1)
            self.call("sandbox_run", over, "timeout_seconds", str(maximum))
            self.call("sandbox_run", dict(args, script="private" + "ü" * 8192), "16384 UTF-8 bytes")
            self.call("sandbox_run", dict(args, upload_ids=[UPLOAD] * 2), "distinct")
            self.call("sandbox_run", dict(args, upload_ids=[UPLOAD] * 5), "1–4 items")
            self.wire.reset_mock()
            self.wire.return_value = {"result": {"status": "completed"}}
            valid = dict(args, timeout_seconds=maximum)
            self.call("sandbox_run", valid)
            self.assertEqual(self.wire.call_args_list[0].args, ("offline", "sandbox_run", valid))


if __name__ == "__main__":
    unittest.main()
