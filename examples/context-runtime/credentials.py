"""Login-free local adapters for the two pinned CLI protocols."""

from __future__ import annotations

import time

from mra_sessions.common import (
    COORDINATOR,
    IDENTITY,
    Fault,
    Remote,
    atomic,
    encode,
    new_id,
    require,
)

AUDIENCE = "https://api.mistral.ai"


class Credentials:
    def __init__(self, provider, remote=None):
        self.provider = provider
        self.remote = remote or Remote(
            f"owner-{provider}.mrassistant-auth.svc", IDENTITY, timeout=9
        )
        self.revision = None
        self.account = None

    def get(self, minimum=60000, rejected=None):
        body = {"request": new_id(), "minimumValidityMs": minimum}
        if rejected is not None:
            body["rejectedRevision"] = rejected
        try:
            ready = self.remote.post("/v1/credentials/resolve", body)
            require(
                ready["expiresAt"] > time.time() * 1000 + minimum and ready["token"],
                "sign_in_required",
            )
            if self.provider == "codex":
                require(
                    ready["kind"] == "chatgptAuthTokens" and ready["chatgptAccountId"], "denied"
                )
                account = ready["chatgptAccountId"]
            else:
                require(
                    ready["kind"] == "oidc_id_token"
                    and ready["audience"] == AUDIENCE
                    and ready["organizationId"]
                    and ready["workspaceId"],
                    "denied",
                )
                account = ready["organizationId"], ready["workspaceId"]
            require(self.account is None or self.account == account, "denied")
            self.account = account
            self.revision = ready["revision"]
            return ready
        except (OSError, KeyError, TypeError):
            raise Fault("unavailable") from None

    def codex(self, params=None):
        if params is not None:
            require(
                self.account
                and params.get("reason") == "unauthorized"
                and params.get("previousAccountId") == self.account,
                "denied",
            )
        current = self.get(rejected=self.revision if params is not None else None)
        value = {"accessToken": current["token"], "chatgptAccountId": current["chatgptAccountId"]}
        if current.get("chatgptPlanType"):
            value["chatgptPlanType"] = current["chatgptPlanType"]
        return value

    def vibe(self, params):
        if params.get("audience") != AUDIENCE:
            return dict(status="unavailable", reason="invalid")
        try:
            return dict(
                status="ready",
                **self.get(params["minimumValidityMs"], params.get("rejectedRevision")),
            )
        except Fault:
            return dict(status="unavailable", reason="reauthentication_required")


def ready():
    atomic(IDENTITY / "ready", b"ready")


def report(turn, usage, model, effort=None, activity="conversation"):
    """Report only structured counters. The coordinator deduplicates by lease and turn."""
    if not isinstance(turn, str) or not isinstance(usage, dict):
        return
    record = dict(
        turn=turn[:128],
        activity=activity,
        model=(model or "unknown")[:96],
        effort=effort,
        usage=usage,
    )
    try:
        Remote(COORDINATOR, IDENTITY, timeout=2).post("/v1/usage", record)
    except Exception:
        # Keep a bounded, content-free retry record, never the source event.
        from mra_sessions.common import digest

        pending = IDENTITY / "usage"
        pending.mkdir(mode=0o700, exist_ok=True)
        if sum(1 for _ in pending.iterdir()) < 128:
            atomic(
                pending / digest(turn.encode()),
                encode(record),
            )
