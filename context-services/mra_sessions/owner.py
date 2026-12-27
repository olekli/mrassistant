"""One exclusive writer per retained subscription. No upstream retries on ambiguous failure."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import threading
import time
from pathlib import Path

from .common import (
    API,
    INFRA,
    Fault,
    Remote,
    atomic,
    decode,
    encode,
    event,
    fields,
    new_id,
    require,
    uid,
)
from .providers import provider


@contextlib.contextmanager
def lock(path):
    with path.open("a") as fp:
        try:
            fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Fault("busy") from None
        yield


def activate(root, client, account, now=time.time):
    token = client.load(discover=True)
    require(account == token.binding and token.expires > now() + 60, "sign_in_required")
    state = {
        "binding": account,
        "epoch": new_id(),
        "enabled": True,
        "issued": {},
        "revision": new_id(),
        "fingerprint": token.fingerprint,
        "successor": token.successor,
        "rotated": 0,
        "expires": token.expires,
    }
    atomic(root / "state.json", encode(state))
    return state


class Owner:
    def __init__(self, root, client, authorize, now=time.time):
        self.root, self.client, self.authorize, self.now = root, client, authorize, now
        self.state = self.root / "state.json"
        self.mutex = threading.Lock()
        self.epoch = None

    def save(self, data):
        atomic(self.state, encode(data))

    def load(self, state, discover=False):
        try:
            current = self.client.load(discover=discover, binding=state["binding"])
            require(current.binding == state["binding"], "sign_in_required")
            return current
        except Exception:
            raise Fault(
                "renewal_uncertain" if state.get("attempt") else "sign_in_required"
            ) from None

    def reconcile(self, state):
        # The journal precedes the provider exchange. A crash can be reconciled only
        # against a new persisted bearer from this same bound, single-writer login.
        token = self.load(state, discover=True)
        require(
            token.fingerprint != state["fingerprint"] and token.expires > self.now() + 30,
            "renewal_uncertain",
        )
        state.update(
            revision=new_id(),
            fingerprint=token.fingerprint,
            successor=token.successor,
            expires=token.expires,
            rotated=int(self.now()),
        )
        del state["attempt"]
        self.save(state)
        event("owner_renewed")
        return token

    def exchange(self, state):
        """One exchange under change.lock. Leave an interrupted attempt journaled."""
        state["attempt"] = new_id()
        self.save(state)
        try:
            self.client.renew()
        except Exception:
            event("owner_renewal_interrupted")
        return self.reconcile(state)

    def verify_renewal(self, state):
        """Operator-only, under change.lock with the manager quiesced. No bearer returned."""
        now = self.now()
        require(state.get("enabled") and state.get("disabled_until", 0) <= now, "denied")
        if "attempt" in state:
            self.reconcile(state)
        else:
            require(now - state["rotated"] >= 120, "busy")
            require(all(now - v["last"] >= 120 for v in state["issued"].values()), "busy")
            previous = self.load(state)
            require(
                previous.fingerprint == state["fingerprint"]
                and previous.successor == state["successor"],
                "sign_in_required",
            )
            self.exchange(state)
        return {"verified": True, "last_refresh": state["rotated"], "expires": state["expires"]}

    def resolve(self, peer, payload):
        fields(payload, ("request", "minimumValidityMs"), ("rejectedRevision",))
        uid(payload["request"])
        minimum = payload["minimumValidityMs"]
        require(type(minimum) is int and 0 <= minimum <= 300000)
        rejected = payload.get("rejectedRevision")
        if rejected is not None:
            uid(rejected)
        lease = peer.claim()["lease"]
        self.authorize(peer)
        if not self.mutex.acquire(timeout=8):
            raise Fault("busy")
        try:
            with lock(self.root / "change.lock"):
                require(self.state.is_file(), "sign_in_required")
                state = decode(self.state.read_bytes())
                require(state.get("enabled"), "sign_in_required")
                if self.epoch is None:
                    self.epoch = state["epoch"]
                # A changed account needs a clean process (clears SDK caches) and fresh leases.
                require(self.epoch == state["epoch"], "sign_in_required")
                self.authorize(peer, self.epoch)
                now = self.now()
                require(state.get("disabled_until", 0) <= now, "rejected")
                issued = state["issued"]
                if rejected:
                    require(rejected in issued.get(lease, {}).get("revisions", []), "denied")
                token = self.reconcile(state) if "attempt" in state else self.load(state)
                require(
                    token.fingerprint == state["fingerprint"]
                    and token.successor == state["successor"],
                    "sign_in_required",
                )
                if token.expires <= now + max(minimum / 1000, 60) or rejected == state["revision"]:
                    entry = issued.get(lease, {})
                    if rejected == state["revision"]:
                        if now - state["rotated"] < 120 or now - entry.get("forced", 0) < 120:
                            state["disabled_until"] = int(now) + 120
                            self.save(state)
                            raise Fault("rejected")
                        entry["forced"] = int(now)
                    require(now - state["rotated"] >= 30, "busy")
                    token = self.exchange(state)
                require(token.expires > self.now() + max(minimum / 1000, 30), "unavailable")
                self.authorize(peer, self.epoch)
                state["issued"] = {k: v for k, v in issued.items() if v["last"] > now - 28860}
                entry = state["issued"].setdefault(lease, {"revisions": []})
                new = state["revision"] not in entry["revisions"]
                if new:
                    entry["revisions"] = (entry["revisions"] + [state["revision"]])[-4:]
                if new or rejected or entry.get("last", 0) < now - 60:
                    entry["last"] = int(now)
                    self.save(state)
                return token.ready(state["revision"])
        finally:
            self.mutex.release()

    def api(self, peer, path, payload, headers):
        if peer.role == "manager" and path == "/v1/status":
            fields(payload, ())
            require(self.state.is_file(), "sign_in_required")
            state = decode(self.state.read_bytes())
            require(
                state.get("enabled") and self.epoch in (None, state["epoch"]), "sign_in_required"
            )
            return {
                "epoch": state["epoch"],
                "expires": state["expires"],
                "recovering": "attempt" in state,
            }
        require(path == "/v1/credentials/resolve" and peer.role == "workspace", "denied")
        return self.resolve(peer, payload)


def serve(root=Path("/login")):
    kind = os.environ["MRA_PROVIDER"]
    client = provider(kind, root)
    coordinator = Remote(timeout=3)

    def verify(peer, epoch=None):
        coordinator.post("/internal/authorize", dict(peer.claim(), epoch=epoch))

    with lock(root / "writer.lock"):
        service = Owner(root, client, verify)
        API(("", 8443), INFRA, service.api, limit=2048, parallel=8).serve_forever()


def confirm_identity():
    # A newline left in the PTY after the device screen must never count
    # as a decision. A closed PTY or any other response still fails closed.
    while True:
        try:
            answer = input("Bind this account for new sessions? Type APPROVE or CANCEL. ").strip()
        except EOFError:
            raise Fault("denied") from None
        if answer:
            require(answer == "APPROVE", "denied")
            return


def admin(args, root=Path("/login")):
    """Interactive admin exec only. Never return tokens or use argv for sign-in material."""
    (action,) = args
    require(
        action in ("status", "allowance", "login", "approve", "disable", "logout", "verify-renewal")
    )
    kind = os.environ["MRA_PROVIDER"]
    client = provider(kind, root)
    target = root / "state.json"
    with lock(root / "change.lock"):
        state = decode(target.read_bytes()) if target.exists() else {}
        if action == "verify-renewal":
            print(json.dumps(Owner(root, client, None).verify_renewal(state)))
            return
        if action == "allowance":
            from .allowance import read

            print(json.dumps(read(client, state)))
            return
        if action == "status":
            print(
                json.dumps(
                    {
                        "provider": kind,
                        "enabled": state.get("enabled", False),
                        "account_suffix": state.get("binding", {}).get("account", "")[-4:],
                        "expires": state.get("expires"),
                        "epoch": state.get("epoch"),
                        "pending": "attempt" in state,
                        "last_refresh": state.get("rotated"),
                    }
                )
            )
            return
        if action in ("disable", "logout", "login"):
            if action != "disable":
                require(os.isatty(0) and os.isatty(1), "denied")
            if action == "login":
                require(not client.path.exists() and not state.get("enabled"), "conflict")
            state["enabled"] = False
            atomic(target, encode(state))
            if action == "disable":
                return
            if action == "logout":
                client.logout()
                return
            client.login()
            print("Signed in. Review the identity before enabling it.")
            return
        require(not state.get("enabled") and os.isatty(0) and os.isatty(1), "denied")
        require(
            not state.get("attempt")
            or state["successor"] != client.load(binding=state["binding"]).successor,
            "renewal_uncertain",
        )
        identity = client.load(discover=True).binding
        print(json.dumps(identity, indent=2))
        confirm_identity()
        activate(root, client, identity)
        print("Restart the owner before starting new sessions.")
