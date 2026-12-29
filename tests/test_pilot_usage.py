"""Offline usage accounting with a synthetic Codex process and worker socket."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "examples/pilot"), str(ROOT / "src")]

from analysis import Analysis
from broker import ACTIVITIES, Failure
from usage_meter import extract, measure

COUNTS = {
    "input_tokens": 40,
    "output_tokens": 8,
    "cached_input_tokens": 25,
    "reasoning_output_tokens": 6,
    "cache_write_input_tokens": 0,
    "total_tokens": 48,
}
MAIL = {"id": "m", "revision": 1, "contexts": ["prints"], "gdpr-strict": False}


def events(*entries):
    return b"\n".join(json.dumps(entry).encode() for entry in entries)


class UsageTests(unittest.TestCase):
    def test_strict_or_unassigned_jobs_never_reach_codex(self):
        adapter = Mock()
        analysis = Analysis(None, adapter, {}, policies={"prints": False, "work": True})
        with patch("analysis.codex") as codex:
            for activity in ACTIVITIES:
                for overrides in [
                    {"gdpr-strict": True},
                    {"gdpr-strict": 0},
                    {"gdpr-strict": "false"},
                    {"gdpr-strict": None},
                    {"contexts": []},
                    {"contexts": ["prints", "work"]},
                    {"contexts": ["unknown"]},
                ]:
                    with (
                        self.subTest(activity=activity, overrides=overrides),
                        self.assertRaises(Failure),
                    ):
                        analysis.batch(
                            "Test", [{}], {}, activity=activity, jobs=[MAIL | overrides]
                        )
            with self.assertRaises(Failure):
                analysis.batch("Test", [{}], {}, activity="mail_classify", jobs=[MAIL])
            with self.assertRaises(Failure):
                analysis.batch("Test", [{}], {}, activity="mail_summary", jobs=[])
            with self.assertRaises(Failure):
                analysis.batch(
                    "Test",
                    [{}, {}],
                    {},
                    activity="mail_summary",
                    jobs=[MAIL, {"contexts": ["prints"]}],
                )
            with self.assertRaises(Failure):
                analysis.batch(
                    "Test",
                    [{}, {}],
                    {},
                    activity="mail_summary",
                    jobs=[MAIL, MAIL | {"gdpr-strict": True}],
                )
            codex.assert_not_called()
        adapter.assert_not_called()

    def test_codex_skips_ineligible_rows_and_releases_stale_draft_lease(self):
        task = {"context": "prints", "task_note": None, "notes": [], "digest": "d"}
        rows = [
            task | {"key": "strict", "title": "Secret task", "gdpr-strict": True},
            task | {"key": "ordinary", "title": "Call Pat", "gdpr-strict": False},
        ]
        draft = {"id": "draft", "revision": 3, "gdpr-strict": True}

        def fake(op, **kwargs):
            if op in ("next_tasks", "next_draft"):
                self.assertEqual(kwargs["strict_allowed"], [])
                if op == "next_draft":
                    return draft
                self.assertNotIn("mail_classify", kwargs["allowed"])
                return rows
            return True

        mailbox = Mock()
        adapter = Mock(side_effect=fake)
        analysis = Analysis(mailbox, adapter, {}, policies={"prints": False})
        with patch(
            "analysis.codex", return_value=[{"index": 0, "project": None}]
        ) as cmd:
            self.assertEqual(analysis.step(), "task")
            self.assertTrue(analysis.draft())
            cmd.assert_called_once()
            payload = cmd.call_args.args[1]["records"]
            self.assertEqual(payload, [{"title": "Call Pat", "index": 0}])
        mailbox.read.assert_not_called()
        self.assertEqual(adapter.call_args.args, ("draft_result",))
        self.assertIsNone(adapter.call_args.kwargs["result"])
        self.assertGreater(adapter.call_args.kwargs["retry_seconds"], 0)

    def test_codex_task_update_only_uses_original_text_and_permitted_fields(self):
        task = {
            "key": "private-key",
            "digest": "private-hash",
            "context": "private-name",
            "gdpr-strict": False,
            "title": "Book room",
            "summary": None,
            "messages": [
                dict(
                    source="mail",
                    date="2026-12-01",
                    subject="Room 8",
                    notes=[0],
                    key="private-locator",
                    fingerprint="private-fingerprint",
                    summary="private generated summary",
                )
            ],
            "notes": [
                dict(
                    id="private-id",
                    note="Add checklist items for room setup",
                    written_on="private-date",
                    immediate=True,
                )
            ],
            "task_note": None,
            "choices": [],
            "manual": [],
            "allow_checklist": True,
        }
        mailbox = Mock()
        mailbox.read.return_value = (b"Subject: Meeting\n\nBring chairs.", "hash", 0)
        adapter = Mock(
            side_effect=lambda op, **kw: [task] if op == "next_tasks" else True
        )
        analysis = Analysis(mailbox, adapter, {})
        result = dict(
            index=0,
            project=None,
            summary="Prepare room",
            scheduled=None,
            priority=None,
            deadline=None,
            checklist=["Bring chairs"],
        )
        with patch("analysis.codex", return_value=[result.copy()]) as cmd:
            self.assertEqual(analysis.step(tasks_only=True), "task")
            _, inputs, schema, _ = cmd.call_args.args
            self.assertNotIn("private", str(inputs))
            self.assertNotIn("immediate", str(inputs))
            self.assertIn("Bring chairs", inputs["records"][0]["messages"][0]["body"])
            self.assertNotIn("subtasks", schema["properties"])
            task["task_note"] = "Due tomorrow"
            task["deadline_dates"] = ["2027-01-01"]
            cmd.return_value = [result | {"deadline": "2027-01-01"}]
            self.assertEqual(analysis.step(tasks_only=True), "task")
            self.assertEqual(cmd.call_args.args[1]["records"][0]["deadline_dates"], ["2027-01-01"])
            cmd.return_value = [result | {"scheduled": "2027-01-01"}]
            with self.assertRaises(ValueError):
                analysis.step(tasks_only=True)
            cmd.return_value = [result | {"subtasks": ["Unauthorised"]}]
            with self.assertRaises(ValueError):
                analysis.step(tasks_only=True)
        self.assertEqual(adapter.call_args.args, ("delay",))

    def test_only_terminal_events_count(self):
        output = events(
            {"type": "thread.started", "model": "default"},
            {"type": "item.completed", "model": "bogus", "usage": COUNTS},
            {"type": "turn.completed", "usage": dict(COUNTS, unexpected="private")},
            {
                "type": "turn.completed",
                "usage": {"input_tokens": 2, "output_tokens": 1},
            },
            {"type": "mrassistant.model", "model": "gpt-example"},
        )
        self.assertEqual(
            extract(output),
            (
                "gpt-example",
                dict(COUNTS, input_tokens=42, output_tokens=9, total_tokens=51),
            ),
        )

    def test_codex_matches_new_action_even_without_an_operator_note(self):
        task = {
            "key": "private-key",
            "digest": "private-hash",
            "context": "private-name",
            "gdpr-strict": False,
            "title": "Room 8",
            "summary": None,
            "messages": [
                {
                    "source": "mail",
                    "date": "2026-01-02",
                    "subject": "Room 8",
                    "notes": [],
                    "body": "Same reservation 420, projector included.",
                }
            ],
            "notes": [],
            "task_note": None,
            "choices": [],
            "manual": [],
            "candidates": [],
        }
        adapter = Mock(side_effect=lambda op, **kw: [task] if op == "next_tasks" else True)
        worker = Analysis(None, adapter, {})
        result = {
            "index": 0,
            "project": None,
            "summary": "Check reservation 420.",
            "scheduled": None,
            "deadline": None,
            "priority": None,
            "relation": "independent",
            "target": None,
            "clarification": None,
            "combined_summary": None,
        }
        with patch("analysis.codex", return_value=[result.copy()]) as cmd:
            self.assertEqual(worker.step(tasks_only=True), "task")
            prompt, inputs, schema, _ = cmd.call_args.args
            self.assertEqual(inputs["records"][0]["candidates"], [])
            self.assertIn("one clear continuation", prompt)
            self.assertEqual(set(schema["required"]), result.keys())
            task["candidates"] = [
                {
                    "key": "PILOT-5",
                    "title": "Room",
                    "summary": "Confirm reservation 420",
                    "revision": 7,
                    "note": "private-note",
                }
            ]
            cmd.return_value = [
                dict(
                    result,
                    relation="same",
                    target="PILOT-5",
                    combined_summary="Confirm reservation 420 with projector.",
                )
            ]
            self.assertEqual(worker.step(tasks_only=True), "task")
            self.assertNotIn("private", str(cmd.call_args.args[1]))
            self.assertEqual(adapter.call_args.kwargs["result"]["target"], "PILOT-5")
            self.assertEqual(adapter.call_args.kwargs["result"]["relation"], "same")
            for source in (
                {"source": "mail", "body": "See attached invoice.pdf."},
                {
                    "source": "slack",
                    "posts": [
                        {
                            "time": "10:00",
                            "author": "Alex",
                            "own": False,
                            "text": "See attached PDF.",
                        }
                    ],
                },
            ):
                task["messages"] = [
                    dict(
                        source,
                        notes=[],
                        inspect_attachments=True,
                        date="2026-01-02",
                        subject="Room 8",
                    )
                ]
                cmd.return_value = [
                    dict(
                        result,
                        relation="same",
                        target="PILOT-5",
                        combined_summary="Combine without inspecting invoice.",
                    )
                ]
                self.assertEqual(worker.step(tasks_only=True), "task")
                saved = adapter.call_args.kwargs["result"]
                self.assertEqual(saved["relation"], "ambiguous")
                self.assertEqual(saved["target"], "PILOT-5")
                self.assertTrue(saved["clarification"])
                self.assertIsNone(saved["combined_summary"])
            cmd.return_value = [
                dict(result, relation="same", target="PILOT-9", combined_summary="Wrong target")
            ]
            with self.assertRaises(ValueError):
                worker.step(tasks_only=True)
            self.assertEqual(adapter.call_args.args, ("delay",))

    def test_no_invented_counters_or_model(self):
        self.assertEqual(extract(b"bad json\n[]\nnull"), (None, None))
        self.assertEqual(
            extract(events({"type": "turn.started", "model": "gpt-test"})),
            ("gpt-test", None),
        )
        for bad in [
            None,
            {},
            {"total_tokens": 10},
            {"input_tokens": 4},
            dict(COUNTS, output_tokens=True),
            dict(COUNTS, input_tokens=-1),
            dict(COUNTS, cached_input_tokens=41),
            dict(COUNTS, total_tokens=2**63),
            dict(COUNTS, reasoning_output_tokens="2"),
        ]:
            with self.subTest(bad=bad):
                self.assertEqual(
                    extract(
                        events(
                            {
                                "type": "turn.completed",
                                "model": "reject this",
                                "usage": bad,
                            }
                        )
                    ),
                    (None, None),
                )
        self.assertEqual(
            extract(
                events(
                    {"type": "turn.started", "model": "one"},
                    {"type": "turn.completed", "model": "two", "usage": COUNTS},
                )
            ),
            (None, COUNTS),
        )

    def test_real_wrapper_fake_codex(self):
        adapter = Mock(return_value=True)
        analysis = Analysis(None, adapter, {})
        with (
            tempfile.TemporaryDirectory() as tmp,
            contextlib.redirect_stdout(io.StringIO()) as log,
        ):
            root = Path(tmp)
            timeout = root / "timeout"
            timeout.write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
            timeout.chmod(0o700)
            stub = root / "codex"
            stub.write_text(
                f"#!{sys.executable}\n"
                + """
import json,sys
from pathlib import Path
assert "--json" in sys.argv and "--ephemeral" in sys.argv
assert "secret" not in repr(sys.argv)
prompt=json.loads(sys.stdin.read().split("\\n",1)[1])
assert prompt=={"records":[{"index":0,"body":"secret"}]}
print(json.dumps({"type":"item.completed","item":{"text":"secret"}}))
print(json.dumps({"type":"turn.completed","model":"test-model","usage":{"input_tokens":40,"output_tokens":8,"cached_input_tokens":25,"reasoning_output_tokens":6,"other":"secret"}}))
Path(sys.argv[sys.argv.index("--output-last-message")+1]).write_text(json.dumps({"results":[{"index":0,"summary":"secret answer"}]}))
"""
            )
            stub.chmod(0o700)
            with patch.dict(os.environ, PATH=tmp, HOME=tmp, CODEX_HOME=tmp):
                result = analysis.batch(
                    "Summarize",
                    [{"body": "secret"}],
                    {},
                    activity="mail_summary",
                    context="prints",
                    jobs=[MAIL],
                )
            self.assertEqual(result, [{"index": 0, "summary": "secret answer"}])
        start, finish = adapter.call_args_list
        self.assertEqual(start.args, ("usage_start",))
        key = start.kwargs["id"]
        self.assertEqual(UUID(key).version, 4)
        self.assertEqual(
            start.kwargs,
            {
                "id": key,
                "activity": "mail_summary",
                "context": "prints",
                "items": 1,
                "gdpr-strict": False,
                "targets": [{"identity": "m", "revision": 1}],
            },
        )
        self.assertEqual(finish.args, ("usage_finish",))
        self.assertEqual(
            finish.kwargs,
            {"id": key, "model": "test-model", "ok": True, "usage": COUNTS},
        )
        self.assertEqual(log.getvalue(), "")

    def test_failures_preserve_counter_and_status(self):
        stream = events({"type": "turn.failed", "model": "test-model", "usage": COUNTS})
        for error in [
            subprocess.CalledProcessError(1, "codex", output=stream),
            subprocess.TimeoutExpired("codex", 3, output=stream),
        ]:
            adapter = Mock(return_value=True)
            with (
                patch("analysis.subprocess.run", side_effect=error),
                self.assertRaises(type(error)),
            ):
                Analysis(None, adapter, {}).batch(
                    "Test", [{}], {}, activity="mail_summary", jobs=[MAIL]
                )
            self.assertEqual(adapter.call_args.kwargs["usage"], COUNTS)
            self.assertFalse(adapter.call_args.kwargs["ok"])
        adapter = Mock(return_value=True)
        with patch("analysis.codex", return_value=[]), self.assertRaises(ValueError):
            Analysis(None, adapter, {}).batch(
                "Test", [{}], {}, activity="mail_summary", jobs=[MAIL]
            )
        self.assertIsNone(adapter.call_args.kwargs["usage"])
        self.assertFalse(adapter.call_args.kwargs["ok"])

    @patch("usage_meter.time.sleep")
    def test_telemetry_retries_are_idempotent(self, _sleep):
        adapter = Mock(side_effect=[OSError(), True, ValueError(), True])
        with measure(adapter, "mail_summary", "prints", 2) as capture:
            capture(events({"type": "turn.completed", "usage": COUNTS}))
        start, retry_start, end, retry_end = adapter.call_args_list
        self.assertEqual(start, retry_start)
        self.assertEqual(end, retry_end)
        self.assertEqual(start.kwargs["id"], end.kwargs["id"])
        adapter = Mock(side_effect=[True, ValueError("private"), OSError(), KeyError()])
        with (
            patch("analysis.codex", return_value=[{"index": 0}]) as cmd,
            contextlib.redirect_stdout(io.StringIO()) as log,
        ):
            self.assertTrue(
                Analysis(None, adapter, {}).batch(
                    "Test", [{}], {}, activity="mail_summary", jobs=[MAIL]
                )
            )
        self.assertNotIn("private", log.getvalue())
        cmd.assert_called_once()
        adapter = Mock(side_effect=OSError())
        with patch("analysis.codex") as cmd, self.assertRaises(OSError):
            Analysis(None, adapter, {}).batch(
                "Test", [{}], {}, activity="mail_summary", jobs=[MAIL]
            )
        cmd.assert_not_called()

    def test_activity_and_context_are_assigned_once_per_invocation(self):
        starts = []
        queue = {}

        def adapter(op, **kw):
            if op == "usage_start":
                starts.append((kw["activity"], kw["context"], kw["items"]))
            if op == "next_tasks":
                return queue.pop("task", [])
            if op == "next_threads":
                return [
                    {
                        "thread": "t",
                        "context": "study",
                        "digest": "d",
                        "messages": [],
                        "gdpr-strict": False,
                    }
                ]
            if op == "next_draft":
                return {
                    "gdpr-strict": False,
                    "id": 1,
                    "revision": 1,
                    "key": "k",
                    "fingerprint": "f",
                    "context": "study",
                    "note": "secret",
                }
            return True

        def fake(_prompt, inputs, _schema, capture):
            capture(events({"type": "turn.completed", "usage": COUNTS}))
            if "body" in _schema["properties"]:
                return [{"index": 0, "body": "Hello"}]
            if "priority" in _schema["properties"]:
                return [
                    dict(
                        index=0,
                        project=None,
                        summary="Test",
                        scheduled=None,
                        priority=None,
                        deadline=None,
                    )
                ]
            if "project" in _schema["properties"]:
                return [{"index": 0, "project": None}]
            facts = {
                "items": [],
                "references": [],
                "merchant": "",
                "instructions": "",
                "attention": "",
                "total": "",
            }
            return [
                {"index": r["index"], "summary": "Test", "facts": facts}
                for r in inputs["records"]
            ]

        def message(key, *contexts, order=False):
            return dict(
                id=key,
                key=key,
                contexts=contexts,
                order=order,
                fingerprint="f",
                subject="Test",
                date="",
                to="",
                cc="",
                revision=1,
                **{"from": "sender", "gdpr-strict": False},
            )

        mailbox = Mock()
        mailbox.body.return_value = "Mail body"
        mailbox.read.return_value = (b"From: sender@demo.test\n\nMail", "f", 1)
        analysis = Analysis(mailbox, adapter, {"study": "School"})
        with patch("analysis.codex", side_effect=fake):
            self.assertEqual(analysis.mail([message("1")]), 0)
            mailbox.body.assert_not_called()
            analysis.mail(
                [
                    message("1"),
                    message("s", "study") | {"gdpr-strict": True},
                    message("2", "study"),
                    message("3", "study"),
                ]
            )
            self.assertEqual(
                [c.args[0] for c in mailbox.body.call_args_list], ["2", "3"]
            )
            analysis.mail([message("4", "study"), message("5", "home")])
            analysis.mail([message("6", "home", "bestellungen", order=True)])
            for notes in [[], [{"note": "Test"}]]:
                queue["task"] = [
                    {
                        "gdpr-strict": False,
                        "key": "k",
                        "digest": "d",
                        "context": "home",
                        "notes": notes,
                        "task_note": None,
                        "choices": [],
                        "manual": [],
                        "messages": [],
                    }
                ]
                analysis.step()
            analysis.step(threads_first=True)
            analysis.draft()
        self.assertEqual(
            starts,
            [
                ("mail_summary", "study", 2),
                ("mail_summary", None, 2),
                ("order_extract", "bestellungen", 1),
                ("project_assign", "home", 1),
                ("task_update", "home", 1),
                ("thread_summary", "study", 1),
                ("reply_draft", "study", 1),
            ],
        )


if __name__ == "__main__":
    unittest.main()
