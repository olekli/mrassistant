"""Exercise MCP receipt polling without a server or real waiting."""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples/pilot"))
import session_mcp as mcp

DOWNLOAD = "mail_download_attachment"
STATUS = "mail_download_status"
IDS = [str(uuid4()), str(uuid4())]
SELECTION = {"message_id": "doc@example.test", "attachment_id": "a" * 64}
QUEUED = {"download_id": IDS[0], "status": "queued"}
SAVED = {
    "download_id": IDS[0],
    "status": "saved",
    "destination": "~/mrassistant-artifacts/test/work/files/attachments/Plan (2).pdf",
}


def request():
    return {"result": {**QUEUED, "attachment": {"filename": "Plan.pdf"}}}


def receipts(*items):
    return {"result": {"items": list(items)}}


class DownloadReceipts(unittest.TestCase):
    def setUp(self):
        self.session = mcp.Session("offline")
        self.now = 0
        clock = patch.object(mcp, "time")
        wire = patch.object(mcp, "exchange")
        timer = clock.start()
        self.addCleanup(clock.stop)
        timer.monotonic.side_effect = lambda: self.now
        timer.sleep.side_effect = self.advance
        self.wire = wire.start()
        self.addCleanup(wire.stop)

    def advance(self, seconds):
        self.now += seconds
        self.assertLessEqual(self.now, 4)

    def call(self, name=DOWNLOAD, *, error=False, **args):
        if name == DOWNLOAD:
            args = {**SELECTION, **args}
        failed, text = self.session.call(name, args)
        self.assertEqual(failed, error, text)
        return text if failed else json.loads(text)

    def test_wait_only_polls_for_this_download(self):
        self.wire.side_effect = [request(), receipts(QUEUED), receipts(SAVED)]
        result = self.call()
        self.assertEqual(result["destination"], SAVED["destination"])
        self.assertEqual(result["status"], "saved")
        calls = self.wire.call_args_list
        self.assertEqual(calls[0].args, ("offline", DOWNLOAD, SELECTION))
        self.assertEqual(len(calls), 3)
        for poll in calls[1:]:
            self.assertEqual(poll.args, ("offline", STATUS, {"download_ids": [IDS[0]]}))
            self.assertLessEqual(poll.kwargs["timeout"], 4)
        self.assertGreater(self.now, 0)

    def test_batch_wait_returns_individual_outcomes(self):
        failure = {
            "download_id": IDS[1],
            "status": "failed",
            "reason": "Insufficient disk space on the client",
            "retrying": True,
        }
        self.wire.side_effect = [
            request(),
            receipts(QUEUED, failure),
            receipts(SAVED, failure),
        ]
        self.assertEqual(self.call(wait=False)["status"], "queued")
        result = self.call(STATUS, download_ids=IDS, wait=True)
        self.assertEqual(result["items"], [SAVED, failure])
        for call in self.wire.call_args_list:
            self.assertNotIn("wait", call.args[2])

    def test_reader_offline_returns_pending_after_bounded_wait(self):
        self.wire.return_value = receipts(QUEUED)
        self.assertEqual(self.call(STATUS)["items"], [QUEUED])
        self.assertEqual(self.now, 0)
        self.assertEqual(self.call(STATUS, wait=True)["items"], [QUEUED])
        self.assertGreater(self.now, 3)

    def test_lost_write_reply_never_requeues(self):
        self.wire.side_effect = [TimeoutError(), receipts(SAVED)]
        self.assertIn(STATUS, self.call(error=True))
        self.assertEqual(self.call(STATUS)["items"], [SAVED])
        self.assertEqual([c.args[1] for c in self.wire.call_args_list], [DOWNLOAD, STATUS])

    def test_unconfirmed_save_does_not_invent_a_destination(self):
        for response in (
            TimeoutError(),
            {"error": "Unsupported session operation"},
            receipts(dict(SAVED, download_id=IDS[1])),
            receipts(dict(SAVED, data="unexpected")),
        ):
            self.wire.side_effect = [request(), response]
            result = self.call()
            self.assertEqual(result["status"], "queued")
            self.assertNotIn("destination", result)
            self.assertNotIn("data", result)

    def test_missing_receipt_and_revoked_visibility(self):
        self.wire.side_effect = [
            {"result": {"status": "queued"}},
            request(),
            receipts({"download_id": IDS[0], "status": "unavailable"}),
        ]
        self.assertIn("unconfirmed", self.call()["reason"])
        self.assertEqual(self.call(), {"download_id": IDS[0], "status": "unavailable"})

    def test_older_reader_can_confirm_without_reporting_a_path(self):
        self.wire.side_effect = [request(), receipts(dict(SAVED, destination=None))]
        result = self.call()
        self.assertEqual(result["status"], "saved")
        self.assertIsNone(result["destination"])

    def test_invalid_wait_rejected_before_writing(self):
        for value in (1, "false", None):
            self.assertIn("boolean", self.call(wait=value, error=True))
        self.wire.assert_not_called()


if __name__ == "__main__":
    unittest.main()
