#!/usr/bin/env python3
"""Check or create only the native client through a loopback Hydra admin port.

Run on the identity operator's machine (port-forward admin privately if needed).
Refuse to replace an unexpected registration without a separate explicit choice.
"""

import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid

CLIENT = "mrassistant-desktop"
CALLBACK = "http://127.0.0.1:48921/mrassistant/callback"
LIFETIMES = (
    "authorization_code_grant_access_token_lifespan",
    "refresh_token_grant_access_token_lifespan",
    "authorization_code_grant_refresh_token_lifespan",
    "refresh_token_grant_refresh_token_lifespan",
)
DESIRED = {
    "client_id": CLIENT,
    "client_name": "mrassistant desktop",
    "token_endpoint_auth_method": "none",
    "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"],
    "redirect_uris": [CALLBACK],
    "scope": "user offline_access",
    "audience": ["mrassistant"],
    "subject_type": "public",
    **dict.fromkeys(LIFETIMES[:2], "9m55s"),
    **dict.fromkeys(LIFETIMES[2:], "720h"),
}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def revoke_desktop_sessions(port, owner):
    """Revoke this owner's desktop grants only. Stop the gateway first."""
    if not (type(port) is int and 0 < port <= 65535 and isinstance(owner, str)):
        raise ValueError("Check local admin port and pinned owner")
    subject = uuid.UUID(owner)
    if not subject.int or str(subject) != owner:
        raise ValueError("Expected the pinned owner UUID")
    query = urllib.parse.urlencode(dict(subject=owner, client=CLIENT))
    path = f"http://127.0.0.1:{port}/admin/oauth2/auth/sessions/consent?" + query
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    req = urllib.request.Request(path, method="DELETE", headers={"X-Forwarded-Proto": "https"})
    try:
        with opener.open(req, timeout=10) as response:
            if response.status != 204:
                raise RuntimeError("Unexpected response from the private issuer")
    except urllib.error.URLError:
        raise RuntimeError("Desktop revocation unconfirmed. Keep the gateway stopped.") from None


def seconds(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[0-9]+[hms])+", value):
        return None
    return sum(
        int(n) * {"h": 3600, "m": 60, "s": 1}[u] for n, u in re.findall(r"([0-9]+)([hms])", value)
    )


def diff(current):
    changed = []
    for key, expected in DESIRED.items():
        actual = current.get(key)
        if key in LIFETIMES:
            equal = seconds(actual) == seconds(expected)
        elif key == "scope":
            equal = isinstance(actual, str) and sorted(actual.split()) == sorted(expected.split())
        elif isinstance(expected, list):
            equal = isinstance(actual, list) and sorted(actual) == sorted(expected)
        else:
            equal = actual == expected
        if not equal:
            changed.append(key)
    for k in (
        "client_secret",
        "jwks_uri",
        "request_uris",
        "skip_consent",
        "post_logout_redirect_uris",
    ):
        if current.get(k):
            changed.append(k)
    return changed


def reconcile(port, apply=False, repair=False):
    base = f"http://127.0.0.1:{port}/admin/clients"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def call(method):
        url = base if method == "POST" else base + "/" + CLIENT
        req = urllib.request.Request(
            url,
            method=method,
            data=None if method == "GET" else json.dumps(DESIRED).encode(),
            headers={"Content-Type": "application/json", "X-Forwarded-Proto": "https"},
        )
        try:
            with opener.open(req, timeout=6) as response:
                return json.loads(response.read(65536))
        except urllib.error.HTTPError as error:
            if method == "GET" and error.code == 404:
                return None
            raise RuntimeError(f"Hydra {method} failed (HTTP {error.code})") from None

    existing = call("GET")
    changed = diff(existing) if existing is not None else ["missing"]
    if changed:
        print(CLIENT, "changes required", ", ".join(changed))
        if not apply or (existing is not None and not repair):
            return False
        call("PUT" if existing is not None else "POST")
        missing = diff(call("GET") or {})
        if missing:
            raise RuntimeError("Read-back failed for " + ", ".join(missing))
    print(
        CLIENT, "verified. Check issuer PKCE enforcement and a synthetic grant before activation."
    )
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--admin-port", type=int, default=4445)
    parser.add_argument("--apply", action="store_true", help="Create the client if missing")
    parser.add_argument(
        "--repair", action="store_true", help="With --apply, replace this client's drifted settings"
    )
    args = parser.parse_args()
    if not 0 < args.admin_port <= 65535 or (args.repair and not args.apply):
        parser.error("Choose a loopback port and use --repair only with --apply")
    try:
        sys.exit(0 if reconcile(args.admin_port, args.apply, args.repair) else 2)
    except (RuntimeError, ValueError, OSError) as exc:
        sys.exit(
            str(exc)
            if isinstance(exc, RuntimeError)
            else "Cannot verify the private Hydra admin response"
        )
