#!/usr/bin/env python3
"""Exercise Fetchmail's poll boundaries with synthetic accounts and a loopback service."""
import json
import sys
import tempfile
import threading
import unittest
from http.server import HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples/pilot"))
import fetchmail_monitor as fm
from worker import Worker, fetchmail_report

A, B = "a.example.test", "b.example.test"
SLEEP = "fetchmail: sleeping at Sun Dec 27 09:00:00 2026 for 90 seconds\n"
BASE = 1798362000  # 2026-12-27 09:00 UTC


def step(host=A, minute=0, stage="started"):
    return (f"fetchmail: 6.4.37 querying {host} (protocol IMAP) at "
            f"Sun Dec 27 09:{minute:02}:00 2026: poll {stage}\n")


def poll(host=A, minute=0, count="No mail", detail="", status=""):
    line = f"fetchmail: {count} for private@example.test at {host} (folder INBOX) (1750 octets).\n"
    if count == "No mail":
        line = f"fetchmail: No mail for private@example.test at {host}\n"
    return (step(host, minute) + (line if count else "") + detail
            + step(host, minute, "completed") + status)


class Results(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "fetchmail.log"
        self.monitor = fm.Monitor(self.path, [B.upper(), A], 90)

    def append(self, text):
        with self.path.open("a") as stream:
            stream.write(text)
        return self.monitor.report()

    def test_idle_message_counts_and_sensitive_content(self):
        self.assertEqual(self.monitor.report()["problem"], "log")
        report = self.append(poll(count="2 messages (1 seen)", detail=(
            "fetchmail: IMAP< authentication private@example.test SECRET\n"
            "Subject: fetchmail: Query status=3 (AUTHFAIL)\n"
            "fetchmail: reading message private@example.test:1 of 2 (1750 octets) flushed\n"
        )) + poll(B) + SLEEP)
        self.assertIsNone(report["problem"])
        self.assertEqual(report["accounts"], [
            dict(host=host, failure=None, checked_at=BASE, last_success=BASE) for host in (A, B)
        ])
        self.assertEqual(self.monitor.report(), report)
        self.assertNotIn("SECRET", json.dumps(report))
        self.assertNotIn("private", json.dumps(report))
        for i, count in enumerate(("1 message", "1 message (1 seen)", "22 messages"), 1):
            report = self.append(poll(A, i, count) + poll(B, i) + SLEEP)
            self.assertEqual(report["accounts"][0]["last_success"], BASE + i * 60)

    def test_split_delayed_error_after_completed_and_independent_recovery(self):
        first = self.append(poll() + poll(B) + SLEEP)
        # No positive result before the trailing status or next boundary.
        self.assertEqual(first, self.append(poll(A, 2) + "fetchmail: Query sta"))
        report = self.append("tus=3 (AUTHFAIL)\n" + poll(B, 2) + SLEEP)
        left, right = report["accounts"]
        self.assertEqual(left, dict(host=A, checked_at=BASE+120, last_success=BASE, failure="authentication"))
        self.assertEqual(right["last_success"], BASE + 120)
        left = self.append(poll(A, 4) + SLEEP)["accounts"][0]
        self.assertEqual(left, dict(host=A, checked_at=BASE+240, last_success=BASE+240, failure=None))

    def test_unprefixed_verbose_count_requires_the_current_host_and_open_poll(self):
        for minute, count in enumerate((
            "1 message for private@example.test at a.example.test.",
            "3 messages (2 seen) for private@example.test at a.example.test (folder INBOX) (42 octets).",
        )):
            report = self.append(poll(A, minute, "", count + "\n") + SLEEP)
            self.assertEqual(report["accounts"][0]["last_success"], BASE + minute * 60)
        other = self.append(poll(B, 3, "", count + "\n") + SLEEP)
        self.assertEqual(other["accounts"][1]["failure"], "incomplete")
        late = self.append(poll(A, 4, "") + count + "\n" + SLEEP)
        self.assertEqual(late["accounts"][0]["failure"], "incomplete")
        failed = self.append(poll(A, 5, "", count + "\n", "fetchmail: Query status=10 (SMTP)\n") + SLEEP)
        self.assertEqual(failed["accounts"][0]["failure"], "delivery")
        self.assertEqual(failed["accounts"][0]["last_success"], BASE + 60)

    def test_categorize_partial_failed_and_empty_results(self):
        for minute, code in enumerate((0, 1, 2, 3, 4, 5, 6, 8, 9, 10, 11, 12, 13, 14, 99)):
            result = self.append(poll(A, minute, "", status=f"fetchmail: Query status={code}\n") + SLEEP)
            self.assertEqual(result["accounts"][0]["failure"],
                             None if code < 2 else fm.ERRORS.get(code, "query"))
        result = self.append(poll(A, 15, "") + SLEEP)
        self.assertEqual(result["accounts"][0]["failure"], "incomplete")
        failed = self.append(step(A, 16) + poll(B, 16) + SLEEP)
        self.assertEqual(failed["accounts"][0]["failure"], "incomplete")
        failed = self.append(poll(A, 17, "1 message", "fetchmail: MDA returned nonzero status 1\n") + SLEEP)
        self.assertEqual(failed["accounts"][0]["failure"], "delivery")
        self.assertEqual(failed["accounts"][0]["last_success"], BASE + 60)

    def test_roster_missing_repeated_or_unknown_host(self):
        for names in ([], [A, A.upper()], ["x@y.test"], ["x\nBAD.test"], ["-bad.test"], ["a..test"]):
            with self.assertRaises(ValueError):
                fm.inventory(names)
        report = self.append(poll() + SLEEP)
        self.assertIsNone(report["accounts"][1]["checked_at"])
        for third in (A, "unknown.example.test"):
            result = self.append(poll(A, 1) + poll(B, 1) + poll(third, 1) + SLEEP)
            self.assertEqual(result["problem"], "accounts")
            self.assertNotIn("unknown.", json.dumps(result))
            result = self.append(poll(A, 2) + poll(B, 2) + SLEEP)
            self.assertIsNone(result["problem"])

    def test_rotation_truncation_and_log_loss(self):
        self.append(poll() + SLEEP)
        self.path.write_text("padding\n" * 70 + poll(A, 3) + SLEEP)
        self.assertEqual(self.monitor.report()["accounts"][0]["last_success"], BASE + 180)
        old = self.path.with_suffix(".old")
        self.path.rename(old)
        self.path.write_text(poll(A, 1) + poll(B, 3) + SLEEP)
        report = self.monitor.report()
        self.assertEqual([r["last_success"] for r in report["accounts"]], [BASE+180]*2)
        self.path.unlink()
        self.path.symlink_to(old)
        lost = self.monitor.report()
        self.assertEqual(lost["problem"], "log")
        self.assertEqual(lost["accounts"], report["accounts"])
        self.path.unlink()
        self.assertIsNone(self.append(poll(B, 5) + SLEEP)["problem"])

    def test_overlong_protocol_line_must_not_inject_a_result(self):
        self.append("x" * fm.MAX_LINE + poll(A, 1) + SLEEP)
        self.assertIsNone(self.monitor.report()["accounts"][0]["checked_at"])
        with patch.object(fm, "MAX_WINDOW", 10000):
            report = self.append("x" * 12000 + poll(A, 2) + SLEEP + poll(B, 3) + SLEEP)
        self.assertIsNone(report["accounts"][0]["checked_at"])
        self.assertEqual(report["accounts"][1]["last_success"], BASE + 180)

    def test_http_and_worker_recover_from_transport_and_bad_data(self):
        report = self.append(poll() + poll(B) + SLEEP)
        with HTTPServer(("127.0.0.1", 0), fm.Handler) as server:
            server.monitor = self.monitor
            thread = threading.Thread(target=server.serve_forever, kwargs=dict(poll_interval=0.01))
            thread.start()
            try:
                endpoint = "127.0.0.1:%s" % server.server_port
                self.assertEqual(fetchmail_report(endpoint), report)
                for bad in (["bad"], {"too_big": "x"*16385}):
                    with patch.object(self.monitor, "report", return_value=bad):
                        with self.assertRaises(ValueError):
                            fetchmail_report(endpoint)
                worker = Worker.__new__(Worker)
                worker.args = SimpleNamespace(fetchmail_monitor=endpoint)
                worker.stop = threading.Event()
                observations = []

                def record(op, report):
                    self.assertEqual(op, "fetchmail")
                    observations.append(report)
                    if len(observations) == 3:
                        worker.stop.set()

                worker.call = record
                with patch.object(worker.stop, "wait"), patch(
                    "worker.fetchmail_report", side_effect=[TimeoutError(), ValueError(), report]
                ):
                    worker.monitor()
                self.assertEqual(observations, [None, None, report])
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    unittest.main()
