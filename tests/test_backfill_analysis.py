"""Archive classification with synthetic mail, local policy and a fake broker."""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "examples/pilot"), str(ROOT / "src")]

from analysis import Analysis
from broker import Broker, Failure
from test_pilot_broker import USAGE, caps, response
from worker import Worker, arguments


def message(index):
    return {
        "id": f"private-id-{index}",
        "key": f"private-key-{index}",
        "fingerprint": str(index) * 64,
        "revision": 8,
        "lease": str(uuid4()),
        "gdpr-strict": True,
        "from": "Pat <pat@example.test>",
        "to": "receiver@example.test",
        "cc": "other@example.test",
        "subject": f"Exam {index} https://example.test/private",
        "summary": "private generated text",
        "contexts": ["private-label"],
        "note": "private action",
    }


class BackfillTests(unittest.TestCase):
    def setUp(self):
        self.rows = [message(i) for i in range(3)]
        self.job = {
            "context": "private-target",
            "description": "Exams and coursework",
            "rows": self.rows,
            "prompt": "private instruction",
        }
        self.mailbox = Mock()
        self.mailbox.body.return_value = "When is the exam?"
        self.call = Mock(side_effect=self.state)
        self.broker = Broker(self.call, "https://broker", None, None, batch_size=3)
        with patch("broker.exchange", return_value=(200, caps())):
            self.broker.refresh()
        self.analysis = Analysis(
            self.mailbox, self.call, {"other": "private"}, broker=self.broker
        )
        self.call.reset_mock()
        codex = patch("analysis.codex", side_effect=AssertionError())
        self.addCleanup(codex.stop)
        self.addCleanup(codex.start().assert_not_called)

    def state(self, op, **args):
        if op == "inference_state":
            return {"revision": None, "blocked": {}}
        if op == "next_backfill":
            return self.job
        return True

    def ops(self, name):
        return [r.kwargs for r in self.call.call_args_list if r.args[0] == name]

    def check_results(self, *expected, deferred=()):
        rows = self.ops("backfill_results")[-1]["rows"]
        self.assertEqual(len(rows), len(expected))
        for i, (result, source, value) in enumerate(zip(rows, self.rows, expected)):
            decision = {"id": source["id"], "lease": source["lease"], "matched": value}
            if i in deferred:
                decision["deferred"] = True
            self.assertEqual(
                result, decision
            )
            self.assertIs(result["matched"], value)
        self.assertFalse(self.ops("analysis"))
        self.assertFalse(self.ops("delay"))

    def test_strict_minimal_originals_and_exact_usage_binding(self):
        self.mailbox.body.side_effect = [
            "Original https://example.test/private\n> private quote\n-- \nprivate signature",
            ValueError("Fingerprint changed"),
            "ä" * 8000,
        ]

        def fake(*args):
            reply = response(args[-1])
            reply["result"]["results"] = [
                {"index": 1, "matched": False},
                {"index": 0, "matched": True},
            ]
            return 200, reply

        with patch("broker.exchange", side_effect=fake) as send:
            self.assertTrue(self.analysis.backfill())
        send.assert_called_once()
        self.assertEqual(self.ops("next_backfill"), [{"limit": 3}])
        payload = json.loads(send.call_args.args[-1])
        self.assertEqual(payload["activity"], "mail_classify")
        self.assertIs(payload["gdpr-strict"], True)
        self.assertNotIn("private", str(payload))
        inputs = json.loads(payload["input"])
        self.assertEqual(set(inputs), {"description", "records"})
        self.assertEqual(inputs["description"], self.job["description"])
        first, last = inputs["records"]
        self.assertEqual(set(first), {"from", "to", "cc", "subject", "body", "index"})
        self.assertEqual(first["subject"], "Exam 0 [link]")
        self.assertEqual(first["body"], "Original [link]")
        self.assertEqual(last["index"], 1)
        self.assertEqual(last["body"], "ä" * 4000)
        (start,) = self.ops("usage_start")
        self.assertIs(start["gdpr-strict"], True)
        self.assertEqual(start["activity"], "mail_classify")
        self.assertEqual(start["context"], self.job["context"])
        self.assertEqual(start["items"], 2)
        self.assertEqual(
            start["targets"],
            [
                {
                    "identity": row["id"],
                    "revision": row["revision"],
                    "digest": row["lease"],
                }
                for row in self.rows[::2]
            ],
        )
        for row in self.rows:
            self.mailbox.body.assert_any_call(row["key"], row["fingerprint"])
            self.assertNotIn(row["lease"], str(payload))
        (finish,) = self.ops("usage_finish")
        self.assertTrue(finish["ok"])
        self.assertEqual(finish["usage"], USAGE)
        self.check_results(True, None, False)

    def test_no_claim_without_an_approved_route_or_strict_fixture(self):
        for fixture in (None, Mock(gdpr_strict=False), Mock(gdpr_strict=1)):
            self.assertFalse(Analysis(self.mailbox, self.call, {}, fixture).backfill())
        self.broker.checked -= 61
        self.assertFalse(self.analysis.backfill())
        self.call.assert_not_called()
        self.mailbox.body.assert_not_called()

    def test_no_dispatch_for_idle_missing_or_unapproved_rows(self):
        job = self.job
        self.job = None
        self.assertFalse(self.analysis.backfill())
        self.job = job
        del self.rows[0]["gdpr-strict"]
        self.rows[1]["gdpr-strict"] = 1
        self.mailbox.body.side_effect = FileNotFoundError()
        with patch("broker.exchange") as send:
            self.assertTrue(self.analysis.backfill())
            send.assert_not_called()
        self.mailbox.body.assert_called_once()
        self.assertFalse(self.ops("usage_start"))
        self.check_results(None, None, None)

    def test_reduced_broker_prefix_has_no_implied_negative_decision(self):
        self.broker.limit = 7200
        self.mailbox.body.return_value = "x" * 4000

        def fake(*args):
            reply = response(args[-1])
            reply["result"]["results"] = [{"index": 0, "matched": False}]
            return 200, reply

        with patch("broker.exchange", side_effect=fake) as send:
            self.assertTrue(self.analysis.backfill())
            send.assert_called_once()
        self.assertEqual(self.ops("usage_start")[0]["items"], 1)
        self.check_results(False, None, None, deferred=(1, 2))

    def test_bad_output_and_transport_errors_keep_usage_and_defer(self):
        with patch("broker.exchange", side_effect=lambda *a: (200, response(a[-1]))):
            self.assertTrue(self.analysis.backfill())
        (finish,) = self.ops("usage_finish")
        self.assertEqual(finish["outcome"], "invalid_output")
        self.assertEqual(finish["usage"], USAGE)
        self.check_results(None, None, None)
        with patch("broker.exchange", side_effect=Failure("transport", "unknown")):
            self.assertTrue(self.analysis.backfill())
        self.assertEqual(self.ops("usage_finish")[-1]["outcome"], "unknown")
        self.check_results(None, None, None)

    def test_strict_fixture_requires_one_boolean_per_index(self):
        model = Mock(gdpr_strict=True)
        analysis = Analysis(self.mailbox, self.call, {}, model)
        valid = [{"index": i, "matched": True} for i in range(3)]
        for last in (
            [],
            [{"index": 1, "matched": False}],
            [{"index": 2, "matched": 1}],
            [{"index": 2, "matched": True, "action": "ignore"}],
            [{"index": 3, "matched": False}],
        ):
            model.return_value = valid[:2] + last
            self.assertTrue(analysis.backfill())
            self.check_results(None, None, None)
        model.return_value = valid
        self.assertTrue(analysis.backfill())
        self.assertEqual(self.ops("next_backfill")[-1], {"limit": 6})
        self.check_results(True, True, True)
        model.side_effect = RuntimeError("private diagnostic")
        self.assertTrue(analysis.backfill())
        self.check_results(None, None, None)

    def test_worker_services_archive_only_when_regular_work_is_idle(self):
        worker = Mock()
        worker.args = arguments(["--root", ".", "--adapter", ".", "--model"])
        worker.server.socket.fileno.return_value = 10
        worker.stop.is_set.side_effect = [False, False, False, True]
        worker.stop.wait.return_value = True
        worker.call.side_effect = lambda op, **args: (
            [] if op == "config" else {"contexts": {"work": {"description": "Work"}}}
        )
        with (
            patch("worker.Analysis") as cls,
            patch("worker.Accounts"),
            patch("worker.SlackSource"),
            patch("worker.threading.Thread") as thread,
        ):
            Worker.run(worker)
        model = next(
            t.kwargs["args"][1]
            for t in thread.call_args_list
            if t.kwargs["args"][0] == "model"
        )
        analysis = cls.return_value
        analysis.step.side_effect = ["mail", "delayed", None, None]
        analysis.backfill.side_effect = [True, False]
        self.assertEqual(model(), worker.args.model_interval)
        self.assertEqual(model(), worker.args.model_interval)
        analysis.backfill.assert_not_called()
        self.assertEqual(model(), worker.args.model_interval)
        self.assertEqual(model(), 8)
        self.assertEqual(analysis.backfill.call_count, 2)
        analysis.step.assert_called_with(threads_first=False, skip_tasks=True)
        task = next(
            t.kwargs["args"][1]
            for t in thread.call_args_list
            if t.kwargs["args"][0] == "task"
        )
        analysis.step.side_effect = ["task", None]
        self.assertEqual(task(), 1)
        self.assertIs(task(), False)
        analysis.step.assert_called_with(tasks_only=True)
        self.assertEqual(analysis.backfill.call_count, 2)


if __name__ == "__main__":
    unittest.main()
