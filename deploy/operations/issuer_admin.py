"""Run only on the issuer loopback in an isolated maintenance Pod.

The admin API can return private keys. Never forward, print or log its replies.
Use known key IDs so repeating an interrupted request is safe.
"""

import http.client
import json
import re
import sys
import time
from urllib.parse import quote

SETS = ("hydra.jwt.access-token", "hydra.openid.id-token")


def request(method, path, body=None, *, public=False):
    conn = http.client.HTTPConnection("127.0.0.1", 4444 if public else 4445, timeout=12)
    try:
        conn.request(
            method,
            path,
            body=json.dumps(body) if body else None,
            headers={"X-Forwarded-Proto": "https", "Content-Type": "application/json"},
        )
        r = conn.getresponse()
        if r.status not in (200, 201, 204):
            raise RuntimeError("Issuer refused the operation")
        if method != "GET":
            # Never materialize the key generation response.
            return
        return json.loads(r.read(1024 * 1024))
    finally:
        conn.close()


def ids(name=None):
    if name:
        keys = request("GET", "/admin/keys/" + name)["keys"]
    else:
        keys = request("GET", "/.well-known/jwks.json", public=True)["keys"]
    for row in keys:
        if not re.fullmatch(r"[a-zA-Z0-9._:-]{1,160}", row["kid"]):
            raise ValueError("Invalid issuer key identifier")
    return {row["kid"] for row in keys}


def rotate(owner, target):
    sys.path.insert(0, "/opt/identity")
    from register_hydra import revoke_desktop_sessions

    if (
        set(target) != set(SETS)
        or len(set(target.values())) != len(SETS)
        or any(not re.fullmatch("[0-9a-f]{32}", kid) for kid in target.values())
    ):
        raise ValueError("Unexpected rotation plan")
    previous = {key: ids(key) for key in SETS}
    for name in SETS:
        if target[name] not in previous[name]:
            request(
                "POST",
                "/admin/keys/" + name,
                dict(alg="RS256", use="sig", kid=target[name]),
            )
    for _ in range(25):
        if set(target.values()).issubset(ids()):
            break
        time.sleep(1)
    else:
        raise RuntimeError("Replacement is not advertised")
    revoke_desktop_sessions(4445, owner)
    for name in SETS:
        before = previous[name]
        if ids(name) != before | {target[name]}:
            raise RuntimeError("Issuer changed during key rotation")
        for key in sorted(before - {target[name]}):
            request("DELETE", "/admin/keys/" + name + "/" + quote(key, safe=""))
        if ids(name) != {target[name]}:
            raise RuntimeError("Issuer did not retire an old key")
    if not set(target.values()).issubset(ids()):
        raise RuntimeError("Verification failed")
    print("rotated")


if __name__ == "__main__":
    try:
        rotate(*json.load(sys.stdin))
    except Exception:
        sys.exit("Issuer maintenance incomplete. Resume the same command.")
