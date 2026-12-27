"""Read-only Slack adapter. Only explicitly selected conversation IDs fetch messages."""

import contextlib
import hashlib
import http.client
import json
import os
import re
import tempfile
import time
from pathlib import Path
from urllib.parse import urlencode

DAY = 86400
SECOND = 1_000_000
MAX_RESPONSE = 16 * 1024 * 1024
METHODS = {
    "auth.test",
    "users.list",
    "conversations.list",
    "conversations.history",
    "conversations.replies",
}
CONTROLS = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")


class SlackError(ValueError):
    """Fixed diagnostic only. Never log the token, a request or a response."""


class RateLimit(SlackError):
    def __init__(self, delay):
        super().__init__("Slack rate limit")
        self.delay = delay


def request(token, method, **params):
    """One bounded GET. No redirects, proxies, caller-supplied hosts or token in URLs."""
    if method not in METHODS:
        raise SlackError("Unsupported Slack read")
    path = "/api/" + method
    if params:
        path += "?" + urlencode(params)
    with contextlib.closing(http.client.HTTPSConnection("slack.com", timeout=15)) as conn:
        conn.request("GET", path, headers={"Authorization": "Bearer " + token})
        reply = conn.getresponse()
        if reply.status == 429:
            retry = reply.getheader("Retry-After", "")
            raise RateLimit(max(1, int(retry)) if re.fullmatch(r"[0-9]{1,9}", retry) else 60)
        if reply.status != 200:
            raise SlackError("Slack HTTP request failed")
        body = reply.read(MAX_RESPONSE + 1)
        if len(body) > MAX_RESPONSE or reply.length not in (0, None):
            raise SlackError("Invalid Slack response size")
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        raise SlackError("Invalid Slack response") from None
    if not isinstance(data, dict) or data.get("ok") is not True:
        raise SlackError("Slack refused the read")
    return data


def stamp(micros):
    return f"{micros // SECOND}.{micros % SECOND:06}"


def micros(ts):
    if not isinstance(ts, str) or not re.fullmatch(r"[0-9]{1,11}(?:\.[0-9]{1,6})?", ts):
        raise SlackError("Invalid Slack timestamp")
    seconds, _, fraction = ts.partition(".")
    return int(seconds) * SECOND + int(fraction.ljust(6, "0"))


def clean(text, limit=128):
    text = CONTROLS.sub(" ", text).replace("\n", " ").strip()
    raw = text.encode()
    return text if len(raw) <= limit else raw[: limit - 3].decode("utf-8", "ignore") + "…"


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Z][A-Z0-9]{1,63}", value):
        raise SlackError("Invalid Slack identifier")
    return value


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:32]


class SlackSource:
    def __init__(self, token_path, state_path):
        self.token_path = Path(token_path) if token_path else None
        self.state_path = Path(state_path)
        self.token = None
        self.state = None
        self.directory_due = 0
        self.pending = None

    def _pages(self, method, field, **params):
        """Follow pagination even on empty filtered pages. Slack cursors expire."""
        seen = set()
        while True:
            page = request(self.token, method, limit=200, **params)
            items = page.get(field)
            if not isinstance(items, list):
                raise SlackError("Missing Slack results")
            cursor = page.get("response_metadata", {}).get("next_cursor")
            if cursor:
                if not isinstance(cursor, str) or cursor in seen:
                    raise SlackError("Invalid Slack cursor")
                params["cursor"] = cursor
                seen.add(cursor)
            elif page.get("has_more"):
                # Legacy time pagination, newest first for history and oldest
                # first for replies. Never commit an incomplete transcript.
                if not items or field != "messages":
                    raise SlackError("Incomplete Slack results")
                key = "latest" if method == "conversations.history" else "oldest"
                boundary = stamp(micros(items[-1]["ts"]))
                if boundary == params.get(key):
                    raise SlackError("Slack page did not advance")
                params.pop("cursor", None)
                params[key] = boundary
            more = dict(params) if cursor or page.get("has_more") else None
            yield items, more, bool(page.get("is_limited"))
            if more is None:
                return

    def _directory(self, on_catalog, now, workspace_id):
        auth = request(self.token, "auth.test")
        identity = [identifier(auth["team_id"]), identifier(auth["user_id"])]
        if (
            auth.get("bot_id")
            or identity != self.state.get("identity", identity)
            or (workspace_id and identity[0] != workspace_id)
        ):
            raise SlackError("Unexpected Slack workspace or account")
        self.workspace = clean(auth.get("team") or "") or identity[0]
        self.users = {}
        for members, _, _ in self._pages("users.list", "members"):
            for member in members:
                key = identifier(member["id"])
                profile = member.get("profile", {})
                name = profile.get("display_name") or member.get("real_name") or member.get("name")
                self.users[key] = clean(name or "") or key
        channels = {}
        for rows, _, _ in self._pages(
            "conversations.list",
            "channels",
            types="public_channel,private_channel,im,mpim",
            exclude_archived="true",
        ):
            for row in rows:
                if row.get("is_archived"):
                    continue
                key = identifier(row["id"])
                if row.get("is_im"):
                    other = identifier(row["user"])
                    label = "@" + self.users.get(other, other)
                elif row.get("is_mpim"):
                    label = "@" + (row.get("name") or key)
                else:
                    label = "#" + (row.get("name") or key)
                channels[key] = clean(label)
        choices = [{"id": key, "label": label} for key, label in channels.items()]
        on_catalog(
            identity[0], self.workspace, sorted(choices, key=lambda row: row["label"].casefold())
        )
        self.state["identity"] = identity
        self.channels = channels
        self.directory_due = now + 900

    def _markup(self, match):
        target, _, label = match.group(1).partition("|")
        if target.startswith("@"):
            return "@" + self.users.get(target[1:], label or target[1:])
        if target.startswith("#"):
            return self.channels.get(target[1:], "#" + (label or target[1:]))
        if target in {"!channel", "!here", "!everyone"}:
            return "@" + target[1:]
        return f"{label} ({target})" if label else target

    def _post(self, row):
        user = row.get("user") or row.get("bot_id") or ""
        if user:
            identifier(user)
        author = (
            self.users.get(user) or row.get("username") or row.get("bot_profile", {}).get("name")
        )
        text = row.get("text") or ""
        if not text:
            text = "\n".join(
                a.get("fallback") or a.get("text") or "" for a in row.get("attachments", [])
            )
        for file in row.get("files", []):
            text += "\n[File: " + (file.get("title") or file.get("name") or "attachment") + "]"
        text = re.sub(r"<([^<>\n]+)>", self._markup, text)
        text = text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
        text = CONTROLS.sub(" ", text).strip() or "[Slack message]"
        raw = text.encode()
        if len(raw) > 8192:
            text = raw[:8189].decode("utf-8", "ignore") + "…"
        return {
            "ts": stamp(micros(row["ts"])),
            "user_id": user,
            "author": clean(author or "") or user or "Slack",
            "text": text,
            "own": user == self.state["identity"][1],
        }

    def _thread(self, channel, ts):
        posts = {}
        params = {"channel": channel, "ts": ts}
        # If throttled mid-thread, retain the bounded partial transcript only
        # in memory. An expired cursor or a restart retries the entire thread.
        if self.pending and self.pending[0] == params:
            _, params, posts = self.pending
            self.pending = None
        total = sum(len(p["text"].encode()) for p in posts.values())
        for rows, more, _ in self._pages("conversations.replies", "messages", **params):
            self.pending = None
            for row in rows:
                if row.get("subtype") in ("message_deleted", "tombstone"):
                    continue
                if stamp(micros(row.get("thread_ts") or row["ts"])) != ts:
                    raise SlackError("Unexpected Slack thread")
                post = self._post(row)
                key = post["ts"]
                if key in posts:
                    total -= len(posts[key]["text"].encode())
                posts[key] = post
                total += len(post["text"].encode())
                # Keep the parent and newest replies within the state socket's limits.
                while len(posts) > 100 or total > 65536:
                    oldest = min((k for k in posts if k != ts), key=micros)
                    total -= len(posts.pop(oldest)["text"].encode())
            if more:
                self.pending = ({"channel": channel, "ts": ts}, more, posts)
        return sorted(posts.values(), key=lambda p: micros(p["ts"]))

    def _deliver(self, on_thread, channel, ts, posts):
        on_thread(
            {
                "workspace_id": self.state["identity"][0],
                "workspace": self.workspace,
                "channel_id": channel,
                "conversation": self.channels[channel],
                "thread_ts": ts,
                "posts": posts,
            }
        )

    def _scan(self, channel, entry, on_thread, now):
        # A durable high-water mark with an overlap handles late indexing. A
        # periodic rescan also sees edits, missing roots and new threaded replies.
        high = now * SECOND
        first = entry["first"]
        sweep = now >= entry.get("rescan", 0)
        low = (
            max(first, min(entry["through"], high - 14 * DAY * SECOND))
            if sweep
            else max(first, entry["through"] - 300 * SECOND)
        )
        if low >= high:
            return
        # Resume interrupted descending scans by timestamp. Never persist an
        # opaque provider cursor that may already have expired after a restart.
        scan = entry.setdefault("scan", {"low": low, "high": high, "before": high, "sweep": sweep})
        roots = entry["roots"]
        for rows, _, is_limited in self._pages(
            "conversations.history",
            "messages",
            channel=channel,
            oldest=stamp(scan["low"]),
            latest=stamp(scan["before"]),
        ):
            if is_limited:
                scan["limited"] = True
            for row in rows:
                if row.get("type", "message") != "message":
                    continue
                if row.get("subtype") in ("tombstone", "message_deleted"):
                    continue
                post = self._post(row)
                ts = stamp(micros(row.get("thread_ts") or row["ts"]))
                key = digest(
                    [self.channels[channel], post, row.get("reply_count"), row.get("latest_reply")]
                )
                previous = roots.get(ts, {})
                previous["seen"] = scan["high"]
                threaded = row.get("reply_count", 0) > 0 or post["ts"] != ts
                if previous.get("key") == key and (not threaded or now < previous["check"]):
                    continue
                posts = self._thread(channel, ts) if threaded else [post]
                receipt = digest([self.channels[channel], posts])
                if previous.get("receipt") != receipt:
                    self._deliver(on_thread, channel, ts, posts)
                roots[ts] = {
                    "key": key,
                    "receipt": receipt,
                    "check": now + 900,
                    "seen": scan["high"],
                }
            if rows:
                scan["before"] = min(micros(row["ts"]) for row in rows)
        # Never infer deletion from a partial response, an expired cursor or
        # a free team's retention boundary.
        if not scan.get("limited"):
            for ts in list(roots):
                if not scan["low"] < micros(ts) < scan["high"] or roots[ts]["seen"] == scan["high"]:
                    continue
                self._deliver(on_thread, channel, ts, [])
                del roots[ts]
        entry["through"] = scan["high"]
        del entry["scan"]
        if scan["sweep"]:
            entry["rescan"] = now + 900
            entry["roots"] = {ts: val for ts, val in roots.items() if micros(ts) >= scan["low"]}

    def _save(self):
        # Only account/channel IDs, timestamps, hashes and rate-limit state.
        with tempfile.NamedTemporaryFile(dir=self.state_path.parent, delete=False) as file:
            tmp = Path(file.name)
            try:
                file.write(json.dumps(self.state, separators=(",", ":")).encode())
                file.flush()
                os.replace(tmp, self.state_path)
            finally:
                tmp.unlink(missing_ok=True)

    def poll(self, subscriptions, on_catalog, on_thread, *, workspace_id=None):
        if not self.token_path or not self.token_path.exists():
            self.token = None
            self.pending = None
            return False
        token = self.token_path.read_text().strip()
        if not re.fullmatch(r"xoxp-[a-zA-Z0-9-]{8,4096}", token):
            raise SlackError("Expected a Slack user token")
        if self.state is None:
            try:
                self.state = json.loads(self.state_path.read_bytes())
            except FileNotFoundError:
                self.state = {"channels": {}}
        now = int(time.time())
        if self.state.get("resume", 0) > now:
            return self.state["resume"] - now
        if token != self.token:
            self.token = token
            self.directory_due = 0
            self.pending = None
        before = digest(self.state)
        try:
            if now >= self.directory_due:
                self._directory(on_catalog, now, workspace_id)
            if workspace_id and workspace_id != self.state["identity"][0]:
                raise SlackError("Unexpected Slack workspace")
            subscriptions = set(subscriptions)
            selected = subscriptions.intersection(self.channels)
            if self.pending and self.pending[0]["channel"] not in selected:
                self.pending = None
            entries = self.state["channels"]
            for key in set(entries) - subscriptions:
                del entries[key]
            for key in selected:
                start = (now - DAY) * SECOND
                entries.setdefault(key, {"first": start, "through": start, "roots": {}})
            # Service lagging channels first after a rate limit.
            failed = False
            for key in sorted(selected, key=lambda k: (entries[k]["through"], k)):
                try:
                    self._scan(key, entries[key], on_thread, now)
                except RateLimit:
                    raise
                except SlackError:
                    failed = True
            if failed:
                raise SlackError("Slack conversation delayed")
        except RateLimit as error:
            self.state["resume"] = int(time.time()) + error.delay
            return error.delay
        finally:
            if digest(self.state) != before:
                self._save()
        return 30
