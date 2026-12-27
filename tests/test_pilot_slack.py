"""Fake Slack Web API. No provider, workspace, credentials or mailbox required."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples/pilot"))
import slack_source as slack

NOW = 1777600000
TOKEN = "xoxp-synthetic-test"
CHANNEL = "C123"
DM = "D123"


def message(offset, text, author="U123", **extra):
    return {"ts": f"{NOW + offset}.1", "text": text, "user": author, **extra}


def page(rows, cursor=""):
    return {"messages": rows, "response_metadata": {"next_cursor": cursor}}


class SourceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        self.token = home / "slack-token"
        # Kubernetes projected secrets appear as symlinks.
        (home / "secret").write_text(TOKEN + "\n")
        self.token.symlink_to(home / "secret")
        self.path = home / "state.json"
        self.catalog = Mock()
        self.delivery = Mock()
        self.now = NOW
        self.source = slack.SlackSource(self.token, self.path)
        self.requests = []
        self.workspace = "T123"
        self.history = {CHANNEL: [page([])], DM: [page([])]}
        self.replies = []
        for mock in (
            patch.object(slack.time, "time", side_effect=lambda: self.now),
            patch.object(slack, "request", side_effect=self.api),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def api(self, token, method, **params):
        self.assertEqual(token, TOKEN)
        self.requests.append((method, params))
        if method == "auth.test":
            return {"team_id": self.workspace, "user_id": "U123", "team": "Oak"}
        if method == "users.list":
            return {
                "members": [
                    {"id": "U123", "name": "Alex"},
                    {"id": "U456", "profile": {"display_name": "Mira\x00Klein"}},
                ]
            }
        if method == "conversations.list":
            if not params.get("cursor"):
                return {"channels": [], "response_metadata": {"next_cursor": "next="}}
            self.assertEqual(params["cursor"], "next=")
            return {
                "channels": [
                    {"id": CHANNEL, "name": "workshop"},
                    {"id": "G123", "name": "archived", "is_archived": True},
                    {"id": DM, "is_im": True, "user": "U456"},
                ]
            }
        self.assertIn(method, ("conversations.history", "conversations.replies"))
        replies = (
            self.replies if method == "conversations.replies" else self.history[params["channel"]]
        )
        result = replies.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result

    def poll(self, *channels, workspace_id="T123"):
        return self.source.poll(channels, self.catalog, self.delivery, workspace_id=workspace_id)

    def test_opt_in_and_discovery_only(self):
        self.poll("G123", "C999")
        self.catalog.assert_called_once_with(
            "T123",
            "Oak",
            [
                {"id": CHANNEL, "label": "#workshop"},
                {"id": DM, "label": "@Mira Klein"},
            ],
        )
        self.assertFalse(any("channel" in query for _, query in self.requests))
        self.token.unlink()
        self.requests.clear()
        self.assertIs(self.poll(DM), False)
        self.assertFalse(self.requests)
        self.token.write_text("xoxb-fake-bot-token")
        with self.assertRaises(slack.SlackError):
            self.poll(DM)
        self.assertFalse(self.requests)

    def test_identity_change_fails_before_access(self):
        self.poll()
        self.requests.clear()
        with self.assertRaises(slack.SlackError):
            self.poll(DM, workspace_id="T456")
        self.assertFalse(self.requests)
        self.workspace = "T456"
        self.source = slack.SlackSource(self.token, self.path)
        with self.assertRaises(slack.SlackError):
            self.poll(DM, workspace_id="T456")
        self.assertEqual(self.requests, [("auth.test", {})])

    def test_pages_threads_and_no_unselected_access(self):
        root = message(-90, "Parent", reply_count=2)
        incoming = message(-80, "Hi <@U123> &amp; <#C123>!\x1b\u202e", "U456", thread_ts=root["ts"])
        newest = message(-70, "OK", thread_ts=root["ts"])
        independent = message(-40, "No mention here", "U456")
        self.history[CHANNEL] = [page([independent], "p2"), page([root])]
        self.replies = [page([root, incoming], "p3"), page([newest])]
        self.poll(CHANNEL)
        self.assertEqual(
            [q.get("cursor") for _, q in self.requests if "channel" in q], [None, "p2", None, "p3"]
        )
        self.assertTrue(all(q["channel"] == CHANNEL for _, q in self.requests if "channel" in q))
        self.assertEqual(self.requests[-4][1]["oldest"], f"{NOW - slack.DAY}.000000")
        self.assertEqual(self.delivery.call_count, 2)
        row = self.delivery.call_args.args[0]
        self.assertEqual(row["thread_ts"], f"{NOW - 90}.100000")
        self.assertEqual([m["own"] for m in row["posts"]], [True, False, True])
        self.assertEqual(row["posts"][1]["text"], "Hi @Alex & #workshop!")
        self.assertEqual(row["posts"][1]["author"], "Mira Klein")
        self.assertEqual(self.path.stat().st_mode & 0o077, 0)
        for private in (TOKEN, "workshop", "Parent", "Mira", "No mention"):
            self.assertNotIn(private, self.path.read_text())
        self.now += 30
        self.source = slack.SlackSource(self.token, self.path)
        self.history[CHANNEL] = [page([independent, root])]
        self.poll(CHANNEL)
        self.assertEqual(self.delivery.call_count, 2)
        self.assertEqual(self.requests[-1][1]["oldest"], f"{NOW - 300}.000000")

    def test_edits_and_deletes_only_after_complete_scan(self):
        root = message(-120, "Before", "U456")
        self.history[DM] = [page([root])]
        self.poll(DM)
        self.assertEqual(self.delivery.call_args.args[0]["conversation"], "@Mira Klein")
        self.history[DM] = [page([dict(root, text="After")])]
        self.now += 30
        self.poll(DM)
        self.assertEqual(self.delivery.call_args.args[0]["posts"][0]["text"], "After")
        self.history[DM] = [page([], "page2"), slack.SlackError()]
        self.now += 30
        with self.assertRaises(slack.SlackError):
            self.poll(DM)
        self.assertEqual(self.delivery.call_count, 2)
        self.history[DM] = [dict(page([]), is_limited=True)]
        self.poll(DM)
        self.assertEqual(self.delivery.call_count, 2)
        self.history[DM] = [page([])]
        self.now += 30
        self.poll(DM)
        self.assertEqual(self.delivery.call_args.args[0]["posts"], [])

    def test_late_replies_and_deleted_reply(self):
        root = message(-1200, "Question")
        self.history[DM] = [page([root])]
        self.poll(DM)
        self.now += 901
        threaded = dict(root, reply_count=1)
        reply = message(5, "Here", "U456", thread_ts=root["ts"])
        self.history[DM] = [page([threaded])]
        self.replies = [page([threaded, reply])]
        self.poll(DM)
        self.assertEqual(len(self.delivery.call_args.args[0]["posts"]), 2)
        self.now += 901
        self.history[DM] = [page([threaded])]
        self.replies = [page([threaded, dict(reply, subtype="tombstone")])]
        self.poll(DM)
        self.assertEqual(len(self.delivery.call_args.args[0]["posts"]), 1)

    def test_no_checkpoint_on_rejected_delivery(self):
        event = message(-10, "", files=[{"title": "Agenda.pdf"}])
        self.history[DM] = [page([event]), page([event])]
        self.delivery.side_effect = ValueError("adapter rejected")
        with self.assertRaises(ValueError):
            self.poll(DM)
        self.delivery.side_effect = None
        self.now += 30
        self.source = slack.SlackSource(self.token, self.path)
        self.poll(DM)
        self.assertEqual(self.delivery.call_count, 2)
        self.assertEqual(self.delivery.call_args.args[0]["posts"][0]["text"], "[File: Agenda.pdf]")

    def test_rate_limit_restart_and_cursor_progress(self):
        newer = message(-10, "newer")
        older = message(-20, "older")
        self.history[CHANNEL] = [page([newer], "p2"), slack.RateLimit(74), page([older])]
        self.assertEqual(self.poll(CHANNEL), 74)
        self.source = slack.SlackSource(self.token, self.path)
        self.requests.clear()
        self.now += 4
        self.assertEqual(self.poll(CHANNEL), 70)
        self.assertFalse(self.requests)
        self.now += 70
        self.poll(CHANNEL)
        self.assertEqual(self.requests[-1][1]["latest"], f"{NOW - 10}.100000")
        self.assertNotIn("cursor", self.requests[-1][1])
        self.assertEqual(self.delivery.call_count, 2)
        saved = json.loads(self.path.read_text())["channels"][CHANNEL]
        self.assertEqual(saved["through"], NOW * slack.SECOND)

    def test_rate_limit_mid_reply_and_size_limits(self):
        root = message(-500, "oldest", reply_count=120)
        children = [message(-400 + i, "€" * 8000, "U456", thread_ts=root["ts"]) for i in range(120)]
        self.history[CHANNEL] = [page([root]), page([root])]
        self.replies = [page([root], "second"), slack.RateLimit(60), page(children)]
        self.assertEqual(self.poll(CHANNEL), 60)
        self.delivery.assert_not_called()
        self.now += 60
        self.poll(CHANNEL)
        self.assertEqual(self.requests[-1][1]["cursor"], "second")
        posts = self.delivery.call_args.args[0]["posts"]
        self.assertEqual(posts[0]["text"], "oldest")
        self.assertEqual(posts[-1]["ts"], f"{NOW - 281}.100000")
        self.assertTrue(all(len(p["text"].encode()) <= 8192 for p in posts))
        self.assertLessEqual(sum(len(p["text"].encode()) for p in posts), 65536)


class TransportTests(unittest.TestCase):
    @patch.object(slack.http.client, "HTTPSConnection")
    def test_fixed_read_only_transport_and_redaction(self, connection):
        conn = connection.return_value
        reply = conn.getresponse.return_value
        reply.status = 200
        reply.length = 0
        reply.read.return_value = b'{"ok":true}'
        slack.request(TOKEN, "auth.test")
        connection.assert_called_once_with("slack.com", timeout=15)
        conn.request.assert_called_once_with(
            "GET", "/api/auth.test", headers={"Authorization": "Bearer " + TOKEN}
        )
        conn.close.assert_called_once()
        with self.assertRaises(slack.SlackError):
            slack.request(TOKEN, "chat.postMessage")
        for code in (302, 401, 200):
            reply.status = code
            reply.read.return_value = json.dumps({"ok": False, "error": TOKEN}).encode()
            with self.assertRaises(slack.SlackError) as raised:
                slack.request(TOKEN, "conversations.history", channel=CHANNEL)
            self.assertNotIn(TOKEN, str(raised.exception))
        reply.status = 429
        reply.getheader.return_value = "67"
        with self.assertRaises(slack.RateLimit) as raised:
            slack.request(TOKEN, "conversations.history", channel=CHANNEL)
        self.assertEqual(raised.exception.delay, 67)


if __name__ == "__main__":
    unittest.main()
