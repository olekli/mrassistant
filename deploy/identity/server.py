"""One owner, one native client. Listen only on Pod loopback behind the TLS frontend."""

import collections
import html
import http.client
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sys
import signal
import time
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import UUID

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

sys.path.insert(0, str(Path(__file__).resolve().parent))
import register_hydra

COOKIE = "__Host-mra"
MAX_FLOWS = 128
SCOPES = ["user", "offline_access"]


def require(condition):
    if not condition:
        raise ValueError("Invalid request")


def one(values, name):
    (item,) = values[name]
    return item


def params(query):
    return parse_qs(
        query,
        keep_blank_values=True,
        strict_parsing=True,
        errors="strict",
        max_num_fields=16,
    )


def verify_authorization(request, issuer, owner, stage):
    """Check Hydra's own authorization request before accepting either challenge."""
    require(request["client"]["client_id"] == register_hydra.CLIENT)
    require(sorted(request["requested_scope"]) == sorted(SCOPES))
    require(request["requested_access_token_audience"] == ["mrassistant"])
    if stage == "consent":
        require(request.get("subject") == owner)
    else:
        require(request.get("subject", "") in ("", None, owner))
    url = urlsplit(request["request_url"])
    require("https://" + url.netloc == issuer and url.scheme == "https")
    require(url.path == "/oauth2/auth" and not url.fragment)
    q = params(url.query)
    require(one(q, "client_id") == register_hydra.CLIENT)
    require(one(q, "response_type") == "code")
    require(one(q, "code_challenge_method") == "S256")
    require(re.fullmatch(r"[a-zA-Z0-9_-]{43}", one(q, "code_challenge")))
    require(one(q, "audience") == "mrassistant")
    require(sorted(one(q, "scope").split()) == sorted(SCOPES))
    callback = urlsplit(one(q, "redirect_uri"))
    require(
        callback.scheme == "http"
        and callback.port is not None
        and 1024 <= callback.port <= 65535
    )
    require(
        one(q, "redirect_uri")
        == f"http://127.0.0.1:{callback.port}/mrassistant/callback"
    )
    return one(q, "state"), one(q, "code_challenge"), callback.geturl()


def admin(stage, challenge, action="", body=None):
    require(stage in ("login", "consent") and action in ("", "/accept", "/reject"))
    require(re.fullmatch(r"[a-zA-Z0-9._~=-]{16,8192}", challenge))
    query = urlencode({stage + "_challenge": challenge})
    client = http.client.HTTPConnection("127.0.0.1", 4445, timeout=5)
    try:
        client.request(
            "PUT" if action else "GET",
            "/admin/oauth2/auth/requests/" + stage + action + "?" + query,
            None if body is None else json.dumps(body),
            {"X-Forwarded-Proto": "https", "Content-Type": "application/json"},
        )
        response = client.getresponse()
        require(
            response.status == 200
            and response.getheader("Content-Type", "").startswith("application/json")
        )
        raw = response.read(65537)
        require(len(raw) < 65537)
        return json.loads(raw)
    finally:
        client.close()


def redirect(result, issuer):
    url = result["redirect_to"]
    require(isinstance(url, str) and url.isascii() and len(url) <= 16384)
    require(
        url.startswith(issuer + "/oauth2/auth?")
        and not any(ord(c) < 33 or ord(c) == 127 for c in url)
    )
    return url


class Flows:
    """One-use forms bound to a browser and the exact PKCE request. No durable web login."""

    def __init__(self):
        self.items = {}
        self.failures = collections.deque()

    def create(self, **data):
        now = time.monotonic()
        self.items = {k: v for k, v in self.items.items() if v["expires"] > now}
        require(len(self.items) < MAX_FLOWS)
        cookie, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self.items[cookie] = dict(data, csrf=csrf, expires=now + 300)
        return cookie, csrf

    def take(self, cookie, stage, csrf=None):
        item = self.items.get(cookie, {})
        require(item.get("stage") == stage and time.monotonic() < item["expires"])
        if csrf is not None:
            require(secrets.compare_digest(item["csrf"], csrf))
        return self.items.pop(cookie)

    def verify(self, encoded, password):
        now = time.monotonic()
        while self.failures and self.failures[0] < now - 60:
            self.failures.popleft()
        if len(self.failures) >= 5:
            return False
        try:
            return PasswordHasher().verify(encoded, password)
        except VerifyMismatchError:
            self.failures.append(now)
            return False


STYLE = """html{color-scheme:dark;font:17px/1.55 system-ui;background:#0f141b;color:#dee7ef}
main{width:min(27em,86%);margin:10vh auto}small{color:#82d8c3;font-weight:600;letter-spacing:.08em}
h1{font-size:1.55em}input,button{box-sizing:border-box;font:inherit;border:1px solid #5b7188;
border-radius:6px;padding:.55em .9em;background:#1a2532;color:inherit}input{width:100%;margin:.5em 0}
button{margin:.8em .4em 0 0;cursor:pointer}button:first-of-type{background:#a0dbd0;color:#102127}
:focus-visible{outline:3px solid #85baff}strong{overflow-wrap:anywhere}"""


class Handler(BaseHTTPRequestHandler):
    server_version = "mrassistant"
    sys_version = ""

    def log_message(self, *_):
        pass

    def respond(self, status, title="", detail="", *, cookie=None, location=None):
        page = (
            f'<!DOCTYPE html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            f"<title>{title} · mrassistant</title><style>{STYLE}</style><main><small>mrassistant</small>"
            f"<h1>{title}</h1>{detail}</main></html>"
        ).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(page)))
        if cookie is not None:
            self.send_header(
                "Set-Cookie",
                f"{COOKIE}={cookie}; Path=/; Max-Age={300 if cookie else 0}; HttpOnly; Secure; SameSite=Lax",
            )
        if location:
            self.send_header("Location", location)
        self.end_headers()
        self.wfile.write(page)

    def handle_stage(self, post):
        issuer, origin, owner, verifier = self.server.settings
        require("https://" + self.headers["Host"] == issuer)
        u = urlsplit(self.path)
        require(u.path in ("/login", "/consent") and not u.scheme and not u.netloc)
        stage = u.path[1:]
        login = stage == "login"
        jar = SimpleCookie(self.headers.get("Cookie", ""))
        cookie = jar[COOKIE].value if COOKIE in jar else ""
        flows = self.server.flows
        if not post:
            q = params(u.query)
            challenge = one(q, stage + "_challenge")
            request = admin(stage, challenge)
            binding = verify_authorization(request, issuer, owner, stage)
            if not login:
                require(flows.take(cookie, "authenticated")["binding"] == binding)
            cookie, csrf = flows.create(
                stage=stage, challenge=challenge, binding=binding
            )
            title, label = (
                ("Sign in as the owner", "Continue")
                if login
                else ("Connect this desktop?", "Allow access")
            )
            message = (
                '<label>Owner password<input type="password" name="password" autocomplete="current-password" maxlength="512" autofocus required></label>'
                if login
                else "<p>The desktop can read your mail and files, change tasks and settings, start sessions and approve outgoing messages. It can stay signed in for up to 30 days.</p><p>Only continue if you just started this sign-in on a trusted device.</p>"
            )
            detail = (
                f'<p><strong>{html.escape(origin)}</strong></p><form method="post" action="/{stage}">'
                f'<input type="hidden" name="csrf" value="{csrf}">{message}'
                f'<button name="choice" value="allow">{label}</button>'
                '<button name="choice" value="deny" formnovalidate>Cancel</button></form>'
            )
            return self.respond(200, title, detail, cookie=cookie)
        require(not u.query and self.headers.get_all("Origin") == [issuer])
        require(self.headers.get_content_type() == "application/x-www-form-urlencoded")
        length = int(self.headers["Content-Length"])
        require(0 < length <= 8192)
        q = params(self.rfile.read(length).decode("utf-8"))
        flow = flows.take(cookie, stage, one(q, "csrf"))
        challenge = flow["challenge"]
        request = admin(stage, challenge)
        require(verify_authorization(request, issuer, owner, stage) == flow["binding"])
        choice = one(q, "choice")
        require(choice in ("allow", "deny"))
        action, data, next_cookie = "/reject", {"error": "access_denied"}, ""
        if choice == "allow":
            action = "/accept"
            if login:
                password = one(q, "password")
                if not 1 <= len(password) <= 512 or not flows.verify(
                    verifier, password
                ):
                    return self.respond(
                        403,
                        "Sign-in failed",
                        "Start sign-in again from the app. After several attempts, wait one minute.",
                        cookie="",
                    )
                next_cookie, _ = flows.create(
                    stage="authenticated", binding=flow["binding"]
                )
                data = {"subject": owner, "remember": False}
            else:
                data = {
                    "grant_scope": SCOPES,
                    "grant_access_token_audience": ["mrassistant"],
                    "remember": False,
                }
        result = admin(stage, challenge, action, data)
        return self.respond(303, cookie=next_cookie, location=redirect(result, issuer))

    def dispatch(self, post):
        try:
            self.handle_stage(post)
        except (ConnectionError, TimeoutError, http.client.HTTPException):
            self.respond(
                503, "Login unavailable", "Try again from the app in a moment."
            )
        except Exception:
            self.respond(
                400, "Sign-in expired or invalid", "Start a new sign-in from the app."
            )

    def do_GET(self):
        self.dispatch(False)

    def do_POST(self):
        self.dispatch(True)


class InternalServer(HTTPServer):
    def handle_error(self, *args):
        pass  # Never include a URL, cookie, request body or verifier in a traceback.


def serve():
    owner = os.environ["MRA_OWNER"]
    require(str(UUID(owner)) == owner and UUID(owner).int)
    verifier = Path("/run/owner/password").read_text().strip()
    require(verifier.startswith("$argon2id$"))
    for attempt in range(60):
        try:
            require(register_hydra.reconcile(4445, apply=True))
            break
        except (OSError, http.client.HTTPException):
            # The issuer has its own startup and schema checks. A mismatch
            # in an existing client registration must still fail closed.
            if attempt == 59:
                raise
            time.sleep(2)
    with InternalServer(("127.0.0.1", 4446), Handler) as server:
        server.settings = (
            os.environ["MRA_ISSUER"],
            os.environ["MRA_ORIGIN"],
            owner,
            verifier,
        )
        server.flows = Flows()
        server.serve_forever()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        serve()
    except Exception:
        sys.exit(
            "Owner login setup failed. Verify the bundled issuer and desktop registration."
        )
