"""Metadata-only accounting for one ephemeral Codex process per batch."""

import json
import re
import subprocess
import time
from contextlib import contextmanager
from uuid import uuid4

FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)
MODEL = re.compile(r"[a-zA-Z0-9._/-]{1,128}")
TERMINAL = ("turn.completed", "turn.failed")


def counters(data):
    """Only turn deltas are additive. Cache and reasoning are breakdowns."""
    if not isinstance(data, dict):
        return None
    counts = {field: data.get(field, 0) for field in FIELDS}
    if (
        not {"input_tokens", "output_tokens"} <= data.keys()
        or any(type(n) is not int or n < 0 for n in counts.values())
        or counts["cached_input_tokens"] > counts["input_tokens"]
        or counts["reasoning_output_tokens"] > counts["output_tokens"]
    ):
        return None
    if "total_tokens" not in data:
        counts["total_tokens"] = counts["input_tokens"] + counts["output_tokens"]
    return counts


def extract(output):
    """Never use item contents, assistant text or error payloads as telemetry."""
    tags, fallback = set(), set()
    totals = None
    incomplete = False
    for line in (output or b"").splitlines():
        if len(line) > 65536:
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        model = event.get("model")
        if isinstance(model, str) and MODEL.fullmatch(model):
            if kind == "mrassistant.model":
                tags.add(model)
            elif kind in ("thread.started", "turn.started", *TERMINAL):
                fallback.add(model)
        if kind not in TERMINAL:
            continue
        counts = counters(event.get("usage"))
        if counts is None:
            incomplete = True
            continue
        if totals is None:
            totals = dict.fromkeys(FIELDS, 0)
        for key in FIELDS:
            totals[key] += counts[key]
            if totals[key] >= 2**63:
                incomplete = True
    models = tags or fallback
    return (models.pop() if len(models) == 1 else None), (
        None if incomplete else totals
    )


def deliver(call, op, **fields):
    # A transport error can follow a successful commit. Retry only the
    # idempotent receipt with the same identifier, never the model process.
    for attempt in range(3):
        try:
            if call(op, **fields) is not True:
                raise ValueError("Unconfirmed usage receipt")
            return
        except (OSError, ValueError):
            if attempt == 2:
                raise
            time.sleep(0.1 * (attempt + 1))


@contextmanager
def measure(call, activity, context, items, *, targets=None):
    identifier = str(uuid4())
    deliver(
        call,
        "usage_start",
        id=identifier,
        activity=activity,
        context=context,
        items=items,
        **{"gdpr-strict": False},
        **({"targets": targets} if targets else {}),
    )
    ok = False
    model = usage = None

    def capture(output):
        nonlocal model, usage
        model, usage = extract(output)

    try:
        yield capture
        ok = True
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        capture(error.stdout)
        raise
    finally:
        try:
            deliver(
                call,
                "usage_finish",
                id=identifier,
                model=model,
                ok=ok,
                usage=usage,
            )
        except Exception:  # noqa: BLE001 - a broken receipt must not replay Codex
            # The durable start still exposes the gap in the report.
            print("Model usage receipt unconfirmed", flush=True)
