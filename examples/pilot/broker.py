"""Synchronous inference only. No proxy, redirects, provider key or fallback."""

import contextlib
import http.client
import json
import os
import random
import re
import socket
import ssl
import threading
import time
from urllib.parse import urlsplit
from uuid import uuid4

from usage_meter import FIELDS, deliver

ACTIVITIES = (
    "mail_classify",
    "mail_summary",
    "order_extract",
    "thread_summary",
    "task_update",
    "project_assign",
    "reply_draft",
)
MODELS = {
    "mistral-large-4-0": {"low", "medium", "high"},
    "mistral-medium-3-5": {"none", "high"},
    "mistral-small-2603": {"none", "high"},
}
REVISION = re.compile(r"[A-Za-z0-9._-]{1,64}")
PERMANENT = {
    "provider_auth",
    "unavailable_model",
    "schema_rejected",
    "model_mismatch",
    "bad_request",
}
ERRORS = {
    "unauthorized": (401, "not_dispatched"),
    "denied": (403, "not_dispatched"),
    "bad_request": (400, "not_dispatched"),
    "capacity": (429, "not_dispatched"),
    "rate_limit": (429, "rejected"),
    "unreachable": (503, "not_dispatched"),
    "unavailable": (503, "not_dispatched"),
    "provider_auth": (502, "rejected"),
    "unavailable_model": (502, "rejected"),
    "schema_rejected": (502, "rejected"),
    "model_mismatch": (502, "invalid_output"),
    "invalid_output": (502, "invalid_output"),
    "transport": (502, "unknown"),
    "timeout": (504, "unknown"),
    "upstream": (502, "unknown"),
}
MAX_BYTES = 512 * 1024


def encode(value):
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode()


def revision(value):
    return isinstance(value, str) and REVISION.fullmatch(value)


def integer(value, maximum):
    return type(value) is int and 0 <= value <= maximum


def approved(route):
    return (
        isinstance(route, dict)
        and route.get("provider") == "mistral"
        and route.get("region") == "eu"
        and route.get("output") == "json_schema"
        and route.get("disabled") is False
        and type(route.get("gdpr-strict", False)) is bool
        and route.get("effort") in MODELS.get(route.get("model"), set())
        and integer(route.get("max_output_tokens"), 32768)
        and route["max_output_tokens"] > 0
    )


class Failure(Exception):
    """Fixed codes only. No untrusted diagnostics escape the client."""

    def __init__(self, code, disposition="not_dispatched", retry=None):
        super().__init__(code)
        self.code = code
        self.disposition = disposition
        self.retry = min(86400, max(30, retry or 0) + random.randint(1, 10))
        self.attempt = None

    @property
    def transient(self):
        return (
            self.disposition in ("not_dispatched", "rejected")
            and self.code != "too_large"
        )


def exchange(url, key, ca, payload=None):
    """One HTTP request, one verified connection. Even a dropped response is final."""
    try:
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.path not in ("", "/")
            or parts.username is not None
            or parts.query
            or parts.fragment
            or parts.port == 0
        ):
            raise ValueError
        token = key.read_text("ascii").rstrip("\r\n")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{32,512}", token):
            raise ValueError
        context = ssl.create_default_context(cafile=ca)
        conn = http.client.HTTPSConnection(
            parts.hostname, parts.port, context=context, timeout=8
        )
    except (OSError, ValueError):
        raise Failure("credentials") from None
    with contextlib.closing(conn):
        try:
            conn.connect()
        except (OSError, http.client.HTTPException):
            raise Failure("unreachable") from None
        sock = conn.sock

        def cancel():
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

        limit = 135 if payload is not None else 10
        timer = threading.Timer(limit, cancel)
        timer.daemon = True
        timer.start()
        try:
            sock.settimeout(limit)
            conn.request(
                "GET" if payload is None else "POST",
                "/v1/capabilities" if payload is None else "/v1/infer",
                payload,
                {
                    "Authorization": "Bearer " + token,
                    "Content-Type": "application/json",
                },
            )
            response = conn.getresponse()
            raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES or response.length not in (0, None):
                raise ValueError
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise TypeError
            return response.status, body
        except (
            OSError,
            ValueError,
            TypeError,
            RecursionError,
            http.client.HTTPException,
        ):
            raise Failure("transport", "unknown") from None
        finally:
            timer.cancel()


def validate_usage(usage):
    if usage is None:
        return None
    if not isinstance(usage, dict) or set(usage) != set(FIELDS):
        raise ValueError
    for field in FIELDS:
        if usage[field] is None and field in (
            "cached_input_tokens",
            "cache_write_input_tokens",
            "reasoning_output_tokens",
        ):
            continue
        if not integer(usage[field], 10_000_000):
            raise ValueError
    if (
        usage["input_tokens"] + usage["output_tokens"] != usage["total_tokens"]
        or (usage["cached_input_tokens"] or 0) > usage["input_tokens"]
        or (usage["reasoning_output_tokens"] or 0) > usage["output_tokens"]
    ):
        raise ValueError
    return usage


def receipt(status, data, attempt, route, policy, fields):
    """Validate attribution before copying anything into durable telemetry."""
    code, outcome = data.get("error"), data.get("disposition")
    if data.get("attempt_id") != attempt and not (
        data.get("attempt_id") is None
        and outcome == "not_dispatched"
        and status in (400, 401, 413)
    ):
        raise Failure("receipt", "unknown")
    if status != 200:
        valid = ERRORS.get(code) == (status, outcome) or (
            status == 413
            and code == "too_large"
            and outcome in ("not_dispatched", "rejected")
        )
        if not valid:
            raise Failure("receipt", "unknown")
        if outcome == "not_dispatched" and "route" not in data:
            raise Failure(code)
    elif outcome != "completed" or code is not None:
        raise Failure("receipt", "unknown")
    if (
        data.get("route") != route
        # Python considers True == 1. Capability assertions must be booleans.
        or data["route"].get("gdpr-strict") is not route.get("gdpr-strict")
        or data.get("policy_revision") != policy
    ):
        raise Failure("route_changed", "unknown")
    model = data.get("actual_model")
    if model is not None and model not in MODELS:
        raise Failure("receipt", "unknown")
    usage = validate_usage(data.get("usage"))
    cost, price = data.get("estimated_cost_nanos"), data.get("price_revision")
    if (
        not integer(data.get("elapsed_ms"), 180000)
        or (cost is None) != (price is None)
        or (
            cost is not None
            and (not integer(cost, 2**63 - 1) or not revision(price) or usage is None)
        )
    ):
        raise Failure("receipt", "unknown")
    fields.update(
        model=model,
        usage=usage,
        estimated_cost_nanos=cost,
        price_revision=price,
        elapsed_ms=data["elapsed_ms"],
    )
    if status != 200:
        retry = data.get("retry_after")
        raise Failure(code, outcome, retry if integer(retry, 86400) else None)
    if model != route["model"]:
        raise Failure("model_mismatch", "invalid_output")
    if not isinstance(data.get("result"), dict) or set(data["result"]) != {"results"}:
        raise Failure("invalid_output", "invalid_output")
    return data["result"]["results"]


class Broker:
    def __init__(self, call, url, key, ca, *, batch_size=4, pause=None):
        self.call = call
        self.connection = (url, key, ca)
        self.batch_size = batch_size
        self.pause = pause
        self.lock = threading.Lock()
        self.routes = {}
        self.blocked = {}
        self.strict_blocked = set()
        self.until = {}
        self.policy = None
        self.checked = 0
        self.limit = MAX_BYTES

    def _status(self):
        self.call(
            "inference_status",
            mode="broker",
            revision=self.policy,
            blocked=dict(self.blocked),
        )

    def allowance(self):
        if os.environ.get("MRASSISTANT_CHECK_DISPATCH") == "1":
            return self.call("inference_allowance")
        return None

    def refresh(self):
        """Check all activities before taking work. Never use a prompt as a probe."""
        try:
            status, caps = exchange(*self.connection)
            if status == 401:
                raise Failure("unauthorized")
            if (
                status != 200
                or caps.get("version") != 1
                or not revision(caps.get("policy_revision"))
                or not isinstance(caps.get("activities"), dict)
                or not integer(caps.get("max_request_bytes"), MAX_BYTES)
                or caps["max_request_bytes"] < 1024
            ):
                raise Failure("capabilities")
            routes = {
                a: r
                for a, r in caps["activities"].items()
                if a in ACTIVITIES
                and approved(r)
                and (a != "mail_classify" or r.get("gdpr-strict") is True)
            }
            problem = None
        except (Failure, TypeError) as error:
            problem = (
                error.code
                if isinstance(error, Failure)
                and error.code in ("credentials", "unauthorized", "unreachable")
                else "capabilities"
            )
            routes = {}
        hold = self.allowance()
        with self.lock:
            if self.policy is None:
                saved = self.call("inference_state")
                self.policy = saved["revision"]
                self.blocked = saved["blocked"]
            if not problem:
                if self.policy != caps["policy_revision"]:
                    self.blocked = {}
                    self.until = {}
                self.policy = caps["policy_revision"]
                self.limit = caps["max_request_bytes"]
            self.routes = routes
            self.strict_blocked.clear()
            self.checked = time.monotonic()
            blocked = {}
            for activity in ACTIVITIES:
                previous = self.blocked.get(activity)
                if previous in PERMANENT or self.until.get(activity, 0) > self.checked:
                    blocked[activity] = previous
                elif hold:
                    blocked[activity] = hold
                elif self.pause and self.pause.exists():
                    blocked[activity] = "paused"
                elif activity not in routes:
                    blocked[activity] = problem or "denied"
            self.blocked = blocked
            self._status()

    def _strict_allowed(self, activity):
        return (
            activity not in self.strict_blocked
            and self.routes[activity].get("gdpr-strict") is True
        )

    def allowed(self, *, strict=False):
        if self.allowance():
            return []
        with self.lock:
            if time.monotonic() - self.checked > 60 or (
                self.pause and self.pause.exists()
            ):
                return []
            return [
                a
                for a in self.routes
                if a not in self.blocked and (not strict or self._strict_allowed(a))
            ]

    def _block(self, activity, error, policy, strict):
        with self.lock:
            if self.policy != policy:
                return
            if strict and error.code == "denied" and activity != "mail_classify":
                # The policy may have changed since discovery. Keep ordinary
                # work runnable while waiting for the next capability refresh.
                self.strict_blocked.add(activity)
                return
            if error.code in PERMANENT | {
                "credentials",
                "denied",
                "unauthorized",
                "unreachable",
                "capacity",
                "rate_limit",
                "route_changed",
            }:
                self.blocked[activity] = error.code
                if error.code in ("capacity", "rate_limit"):
                    self.until[activity] = time.monotonic() + error.retry
                with contextlib.suppress(ValueError, OSError):
                    self._status()

    def infer(
        self, activity, context, targets, system, inputs, schema, check, *, strict
    ):
        """Send a bounded prefix. The remaining queue is re-read after commit."""
        with self.lock:
            if (
                activity in self.blocked
                or activity not in self.routes
                or type(strict) is not bool
                or (activity == "mail_classify" and not strict)
                or (strict and not self._strict_allowed(activity))
                or time.monotonic() - self.checked > 60
                or (self.pause and self.pause.exists())
            ):
                raise Failure("denied")
            route, policy, limit = self.routes[activity], self.policy, self.limit
        attempt = str(uuid4())
        size = min(self.batch_size, len(inputs["records"]))
        while size:
            data = encode(dict(inputs, records=inputs["records"][:size]))
            body = encode(
                {
                    "attempt_id": attempt,
                    "activity": activity,
                    "gdpr-strict": strict,
                    "system": system,
                    "input": data.decode(),
                    "output": {"type": "json_schema", "schema": schema},
                }
            )
            if len(body) <= limit and len(data) <= 384 * 1024:
                break
            size -= 1
        if not size:
            error = Failure("too_large")
            error.size = 1
            raise error
        planned = {k: route[k] for k in ("provider", "region", "model", "effort")}
        planned["gdpr-strict"] = route.get("gdpr-strict", False)
        planned["policy_revision"] = policy
        fields = {
            "id": attempt,
            "route": planned,
            "ok": False,
            "model": None,
            "usage": None,
            "outcome": "unknown",
            "error_code": "transport",
        }
        deliver(
            self.call,
            "usage_start",
            id=attempt,
            activity=activity,
            context=context,
            items=size,
            route=planned,
            targets=targets[:size],
            **{"gdpr-strict": strict},
        )
        try:
            try:
                status, response = exchange(*self.connection, body)
                results = receipt(status, response, attempt, route, policy, fields)
            except (KeyError, ValueError, TypeError):
                raise Failure("receipt", "unknown") from None
            try:
                answer = check(results, size)
            except (KeyError, ValueError, TypeError):
                raise Failure("invalid_output", "invalid_output") from None
            fields.update(ok=True, outcome="completed", error_code=None)
            return answer
        except Failure as error:
            error.attempt = attempt
            error.size = size
            fields.update(outcome=error.disposition, error_code=error.code)
            self._block(activity, error, policy, strict)
            raise
        finally:
            try:
                deliver(self.call, "usage_finish", **fields)
            except (OSError, ValueError, KeyError):
                # The durable start is still visible. Never repeat a paid call.
                print("Model usage receipt unconfirmed", flush=True)
