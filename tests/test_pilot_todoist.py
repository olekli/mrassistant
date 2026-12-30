"""Offline checks for the Todoist credential holder and its write boundary."""

import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples/pilot"))
from todoist import NoRedirect, Transport, due_date, local_date, private, retry_delay


def project(**values):
    return {
        "id": "p",
        "creator_uid": "owner",
        "role": "CREATOR",
        "is_shared": False,
        "public_access": False,
        "access": {"visibility": "restricted"},
        "is_archived": False,
        "is_deleted": False,
        "name": "home",
        **values,
    }


def command(op, **args):
    key = str(uuid4())
    row = {"type": op, "args": args, "uuid": key}
    if op.endswith("_add"):
        row["temp_id"] = key
    return row


class Boundary(unittest.TestCase):
    def setUp(self):
        self.payload = {
            "full_sync": True,
            "sync_token": "cursor",
            "user": {"id": "owner"},
            "projects": [
                project(),
                project(id="team", workspace_id="workspace", name="Other workspace"),
                project(id="inbox", inbox_project=True, name="Inbox"),
                project(id="elsewhere", name="Private outside"),
            ],
            "sections": [{"id": "s", "project_id": "p", "name": "Folder"}],
            "items": [
                {
                    "id": "t",
                    "project_id": "p",
                    "content": "PILOT-1 · Test",
                    "checked": False,
                    "priority": 4,
                    "description": "Unrelated description",
                    "labels": ["Label"],
                },
                {"id": "foreign", "project_id": "team", "content": "Foreign content"},
                {
                    "id": "unmanaged",
                    "parent_id": "t",
                    "project_id": "p",
                    "content": "Another task",
                    "checked": False,
                },
                {
                    "id": "other",
                    "project_id": "elsewhere",
                    "content": "Private item elsewhere",
                },
            ],
        }
        self.request = Mock(return_value=self.payload)
        self.transport = Transport("opaque", "owner", self.request)
        self.scope = {
            "op": "pull",
            "account": self.transport.account,
            "cursor": "*",
            "projects": ["p", "team", "inbox"],
            "sections": {"s": "p"},
            "items": {"t": "p", "foreign": "team"},
            "tracked": {"items": [], "sections": []},
            "descriptions": False,
            "contexts": ["home"],
        }

    def push(self, *commands):
        reply = self.transport.handle(self.scope)
        req = {
            "op": "push",
            "ticket": reply["ticket"],
            "account": self.transport.account,
            "commands": list(commands),
        }
        return req, self.transport.handle(req)

    def test_exact_private_scope(self):
        self.assertTrue(private(project(), "owner"))
        for key, value in (
            ("role", "MEMBER"),
            ("creator_uid", "someone"),
            ("is_shared", True),
            ("is_deleted", True),
            ("public_access", True),
            ("is_archived", True),
            ("workspace_id", "workspace"),
            ("parent_id", "parent"),
            ("inbox_project", True),
            ("access", {}),
            ("is_link_sharing_enabled", True),
        ):
            self.assertFalse(private(project(**{key: value}), "owner"), key)
        result = self.transport.handle(self.scope)
        self.assertEqual(result["blocked"], ["inbox", "team"])
        self.assertEqual(result["items"]["foreign"], {"unavailable": True})
        self.assertEqual(
            result["items"]["unmanaged"],
            {"project_id": "p", "parent_id": "t", "completed": False},
        )
        self.assertEqual(result["items"]["t"]["priority"], 1)
        for hidden in (
            "opaque",
            "Label",
            "Unrelated description",
            "Private outside",
            "Another task",
            "Foreign content",
            "Private item elsewhere",
            "Other workspace",
        ):
            self.assertNotIn(hidden, json.dumps(result))

    def test_no_blind_writes_or_deletes(self):
        unsafe = [
            command("project_delete", id="p"),
            command("item_delete", id="t"),
            command("project_add", name="outsider"),
            command("project_update", id="team", name="home"),
            command("section_add", project_id="inbox", name="Section"),
            command("item_update", id="foreign", priority=1),
            command("item_update", id="unmanaged", priority=1),
            command("item_update", id="t", description="[mrassistant] Details"),
            command(
                "item_add",
                project_id="p",
                content="PILOT-2 · Test",
                priority=2,
                parent_id="unmanaged",
            ),
            command("item_add", project_id="p", content="Full message", priority=1),
            command("item_complete", id="t", extra="x"),
            command("item_move", id="t", project_id="team"),
            command("item_move", id="t", parent_id="foreign"),
        ]
        for c in unsafe:
            before = self.request.call_count
            req, result = self.push(command("item_complete", id="t"), c)
            self.assertIn("error", result, c)
            self.assertIn("error", self.transport.handle(req))
            self.assertEqual(self.request.call_count, before + 1)
        self.assertIn(
            "error",
            self.push(*[command("item_complete", id="t") for _ in range(101)])[1],
        )

    def test_single_use_and_expiry(self):
        req, result = self.push(command("item_update", id="t", priority=2))
        self.assertNotIn("error", result)
        self.assertIn("error", self.transport.handle(req))
        self.assertEqual(self.request.call_count, 2)
        req["ticket"] = self.transport.handle(self.scope)["ticket"]
        self.transport.expires = 0
        self.assertIn("error", self.transport.handle(req))
        self.assertEqual(self.request.call_count, 3)
        self.assertIsNone(NoRedirect().redirect_request(None))

    def test_changed_account_and_malformed_payload(self):
        self.assertNotIn("error", self.transport.handle(self.scope))
        self.payload["user"]["id"] = "other"
        self.assertEqual(
            self.transport.handle(self.scope), {"error": "account changed"}
        )
        self.assertFalse(self.transport.verified)
        self.assertIn("error", self.transport.handle({**self.scope, "cursor": "new"}))
        self.assertIn(
            "error", self.transport.handle({**self.scope, "account": "other"})
        )
        self.assertEqual(self.request.call_count, 2)
        self.request.side_effect = ValueError("opaque")
        self.assertNotIn("opaque", str(self.transport.handle(self.scope)))

    def test_cooldown_without_leaks(self):
        for headers, body, expected in [
            ({"Retry-After": "1278"}, b"", 1278),
            ({}, b'{"error_extra":{"retry_after":1620}}', 1620),
            ({}, b"broken", 900),
        ]:
            self.request.side_effect = HTTPError(
                "https://example.test", 429, "opaque", headers, io.BytesIO(body)
            )
            self.assertEqual(
                self.transport.handle(self.scope),
                {"error": "rate limited", "retry_after": expected},
            )
        with patch("todoist.time.time", return_value=1):
            self.assertEqual(retry_delay("Thu, 01 Jan 1970 00:01:00 GMT"), 60)
        self.assertEqual(retry_delay(None), 900)

    def test_day_floating_fixed_and_nonexistent_wall_time(self):
        for when in (
            None,
            "2027-01-21",
            "2027-01-21T18:15:00",
            "2027-01-21T18:15:00 Europe/Berlin",
            "2027-08-03T00:15:00 Asia/Tokyo",
        ):
            self.assertEqual(local_date(due_date(when)), when)
        with self.assertRaises(ValueError):
            due_date("2027-03-28T02:30:00 Europe/Berlin")


if __name__ == "__main__":
    unittest.main()
