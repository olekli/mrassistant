"""Model activity from the two native protocols. No prompts, text or IDs leave this process."""

import os
import stat
import threading
import time

from mra_sessions.common import (
    IDENTITY,
    Fault,
    atomic,
    decode,
    encode,
    fields,
    new_id,
    require,
    uid,
)

PATH = IDENTITY / "activity"
STATES = ("unknown", "idle", "working", "waiting")


class Activity:
    """Track in-flight RPCs separately from accepted turns and server requests.

    Periodically publish the *whole* state. The sequence orders samples, the
    revision catches a complete turn between two observations, and a new
    stream invalidates any idle time observed before a bridge restart.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.stream = new_id()
        self.revision = 0
        self.turns = set()
        self.pending = set()
        self.finished = set()
        self.waits = {}
        self.started = False
        self.reliable = True
        self.running = False

    def start(self):
        self.running = True

        def publish():
            while self.running:
                with self.lock:
                    self._write()
                time.sleep(4)

        threading.Thread(target=publish, daemon=True).start()

    def state(self):
        if not self.reliable or not self.started:
            return "unknown"
        if self.waits:
            return "waiting"
        if self.pending or self.turns:
            return "working"
        return "idle"

    def _write(self):
        if not self.running:
            return
        try:
            atomic(
                PATH,
                encode(
                    dict(
                        stream=self.stream,
                        seq=time.monotonic_ns(),
                        revision=self.revision,
                        state=self.state(),
                    )
                ),
            )
        except OSError:
            # A lost event invalidates the grace period even if the next
            # sample is still idle. The manager also ages samples out.
            self.revision += 1

    def ready(self):
        with self.lock:
            self.started = True
            self._write()

    def observe(self, outgoing, msg):
        with self.lock:
            try:
                changed = self._observe(outgoing, msg)
            except (KeyError, TypeError, AttributeError, ValueError):
                self.reliable = False
                changed = True
            if changed:
                self.revision += 1
                self._write()

    def _observe(self, outgoing, msg):
        method = msg.get("method")
        key = msg.get("id")
        params = msg.get("params") or {}
        if outgoing:
            if method == "turn/start" and key is not None:
                self.pending.add(key)
            elif not method and key in self.waits:
                self.waits.pop(key)
            else:
                return False
            return True

        if not method and key in self.pending:
            self.pending.remove(key)
            result = msg.get("result") or {}
            turn = result.get("turn") or {}
            # A successful reply without an ID can only be cleared by a
            # provider-confirmed completion. Never infer idle from success.
            if "error" not in msg and turn.get("status") not in (
                "completed",
                "failed",
                "interrupted",
            ):
                tid = turn.get("id") or result.get("turnId")
                if tid:
                    if tid not in self.finished:
                        self.turns.add(tid)
                elif not self.turns:
                    self.turns.add(None)
            if not self.pending:
                self.finished.clear()
            return True
        if not method:
            return False
        turn = (params.get("turn") or {}).get("id") or params.get("turnId")
        if method == "turn/started":
            self.turns.discard(None)
            self.turns.add(turn)
        elif method in (
            "turn/completed",
            "turn/cancelled",
            "turn/canceled",
            "turn/failed",
            "turn/interrupted",
        ):
            if turn is None and len(self.turns) > 1:
                self.reliable = False
            else:
                # A very short turn can finish before its start RPC responds.
                if self.pending and turn is not None:
                    self.finished.add(turn)
                self.turns.discard(turn)
                self.turns.discard(None)
                self.waits = {
                    k: v
                    for k, v in self.waits.items()
                    if v != turn and (v is not None or self.turns)
                }
        elif method == "serverRequest/resolved":
            self.waits.pop(params.get("requestId"), None)
        elif key is not None and method not in (
            "account/chatgptAuthTokens/refresh",
            "platformCredentials/resolve",
        ):
            # Both protocols use server-initiated JSON-RPC requests for
            # interactive approvals, elicitations and questions.
            self.waits[key] = turn
        else:
            return False
        return True


def snapshot():
    """A stopped bridge, malformed record or stale sample conveys no idleness."""
    try:
        fd = os.open(PATH, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            require(stat.S_ISREG(os.fstat(fd).st_mode))
            data = fields(decode(os.read(fd, 513)), ("stream", "seq", "revision", "state"))
        finally:
            os.close(fd)
        uid(data["stream"])
        require(data["state"] in STATES and type(data["seq"]) is int)
        require(0 <= time.monotonic_ns() - data["seq"] < 12_000_000_000)
        require(type(data["revision"]) is int and 0 <= data["revision"] < 2**63)
        return data
    except (Fault, OSError, ValueError, TypeError, RuntimeError, KeyError):
        return None
