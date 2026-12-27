"""Private, synthetic-only native client checks for the two reserved .test hosts.

Uses the real client, production-style Hydra, explicit test credentials and
native desktop vault. No test hooks are installed in the issuer or application.
"""

import argparse
import http.cookiejar
import json
import os
from pathlib import Path
import re
import select
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlencode, urlsplit

ORIGIN = "https://assistant.test"
ISSUER = "https://login.test"


def check(ok, reason):
    if not ok:
        raise RuntimeError(reason)


class PrivateRedirect(urllib.request.HTTPRedirectHandler):
    callback = None

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        u = urlsplit(newurl)
        check(
            (
                u.scheme == "https"
                and u.netloc == "login.test"
                and u.path in ("/oauth2/auth", "/login", "/consent")
            )
            or (self.callback and newurl.startswith(self.callback + "?")),
            "Unexpected redirect",
        )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def lookup(proc):
    deadline = time.monotonic() + 15
    raw = b""
    while time.monotonic() < deadline and proc.poll() is None:
        if not select.select([proc.stderr], [], [], 1)[0]:
            continue
        chunk = os.read(proc.stderr.fileno(), 8192)
        if not chunk:
            break
        raw += chunk
        for line in raw.split(b"\n")[:-1]:
            if line.startswith((ISSUER + "/oauth2/auth?").encode()):
                return line.decode()
    raise RuntimeError("Client discovery failed. Verify DNS, TLS and issuer metadata.")


def authorize(proc, ca, password, test="success"):
    url = lookup(proc)
    initial = parse_qs(urlsplit(url).query)
    redir = PrivateRedirect()
    cb = initial["redirect_uri"][0]
    check(
        re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{3,4}/mrassistant/callback", cb),
        "Unexpected callback",
    )
    redir.callback = cb
    jar = http.cookiejar.CookieJar()
    browser = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        redir,
        urllib.request.HTTPCookieProcessor(jar),
        urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=str(ca))),
    )

    def step(endpoint, expected, values=None, origin=ISSUER):
        headers = {"Origin": origin} if values else {}
        req = urllib.request.Request(
            endpoint,
            headers=headers,
            data=urlencode(values).encode() if values else None,
        )
        try:
            res = browser.open(req, timeout=10)
        except urllib.error.HTTPError as error:
            res = error
        with res:
            status = res.status
            path = urlsplit(res.url).path
            data = res.read(32768)
        check(status == expected, f"Expected HTTP {expected} for {path}, got {status}")
        return path, data

    def token(content):
        m = re.search(rb'name="csrf" value="([a-zA-Z0-9_-]+)"', content)
        check(m, "Missing CSRF control")
        return m[1].decode()

    path, page = step(url, 200)
    check(
        path == "/login" and b"Sign in as the owner" in page, "Expected password form"
    )
    fields = dict(csrf=token(page), choice="allow", password=password)
    if test == "bad-password":
        fields.update(password="synthetic-wrong-password")
        step(ISSUER + "/login", 403, fields)
        step(ISSUER + "/login", 400, fields)
        return
    if test == "wrong-origin":
        step(ISSUER + "/login", 400, fields, origin="https://unrelated.test")
        return
    path, page = step(ISSUER + "/login", 200, fields)
    check(
        path == "/consent" and ORIGIN.encode() in page,
        "Expected consent bound to this installation",
    )
    consent = dict(csrf=token(page), choice="deny" if test == "deny" else "allow")
    path, _ = step(ISSUER + "/consent", 200, consent)
    check(path == "/mrassistant/callback", "Expected native loopback")
    step(ISSUER + "/consent", 400, consent)


class Client:
    def __init__(self, a):
        self.binary = a.binary.absolute()
        self.ca = a.ca.absolute()
        self.password = a.password.read_text().strip()
        self.profile = a.profile
        self.env = dict(os.environ, SSL_CERT_FILE=str(self.ca))

    def cmd(self, op, *args, ok=True):
        p = subprocess.run(
            [self.binary, op, *args], capture_output=True, env=self.env, timeout=45
        )
        check(
            (p.returncode == 0) == ok, f"Unexpected result from {op} ({p.returncode})"
        )
        return p.stdout

    def state(self):
        return json.loads(
            self.cmd("auth", "status", "--json", "--profile", self.profile)
        )

    def login(self, test="success"):
        proc = subprocess.Popen(
            [self.binary, "login", ORIGIN, "--profile", self.profile, "--no-browser"],
            env=self.env,
            stdin=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        try:
            authorize(proc, self.ca, self.password, test)
            if test in ("success", "deny"):
                out, err = proc.communicate(timeout=18)
                if proc.returncode:
                    reasons = (
                        "denied",
                        "keychain",
                        "issuer",
                        "network",
                        "refresh",
                        "gateway",
                        "store",
                        "scope",
                        "login token",
                        "installation or login changed",
                        "credentials",
                    )
                    reason = next(
                        (
                            x
                            for x in reasons
                            if x in err.decode(errors="ignore").lower()
                        ),
                        "client",
                    )
                    check(
                        test == "deny" and reason == "denied",
                        "Native login failed · " + reason,
                    )
                check(
                    (proc.returncode == 0) == (test == "success"),
                    "Unexpected login result",
                )
        finally:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=4)
        print("Checked", test, flush=True)

    def cli(self, *args):
        return json.loads(self.cmd("app", "--profile", self.profile, "--cli", *args))

    def logout(self):
        self.cmd("logout", "--profile", self.profile)
        check(not self.state()["signed_in"], "Logout did not clear the binding")

    def main(self, negative=False, keep=False):
        if self.state()["signed_in"]:
            self.logout()
        if negative:
            for case in ("wrong-origin", "bad-password", "deny"):
                self.login(case)
                check(
                    not self.state()["signed_in"],
                    "Created credentials after a denied login",
                )
        self.login()
        check(self.state()["signed_in"], "Keychain did not persist across processes")
        for _ in range(2):
            check(isinstance(self.cli("status"), dict), "No reader status")
        print(
            "Verified native vault, two independent reader connections and credential renewal",
            flush=True,
        )
        if not keep:
            self.logout()
            print("Verified logout", flush=True)


def arguments():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("binary", type=Path)
    p.add_argument("ca", type=Path)
    p.add_argument("password", type=Path)
    p.add_argument("--negative", action="store_true", help="Include negative controls")
    p.add_argument(
        "--populated", action="store_true", help="Reader opens with existing mail"
    )
    p.add_argument(
        "--review-sample",
        action="store_true",
        help="Triage check only. Commit one decision on the synthetic six-message fixture.",
    )
    p.add_argument("--keep", action="store_true")
    p.add_argument(
        "--delivery", choices=("accept", "reject", "disconnect", "verify", "accounts")
    )
    p.add_argument("--await-resume", action="store_true")
    p.add_argument(
        "--expect-saved",
        action="store_true",
        help="Reader check after restart. Fail if login or the prior edit is missing.",
    )
    p.add_argument("--dual", action="store_true")
    p.add_argument("--with-provider", choices=("codex", "vibe"))
    p.add_argument("--add-context", choices=("synthetic", "restricted"))
    p.add_argument("--test-git", choices=("review", "automatic"))
    p.add_argument("--profile", default="rehearsal")
    return p.parse_args()


if __name__ == "__main__":
    try:
        args = arguments()
        check(
            args.password.stat().st_mode & 0o077 == 0, "Password file must be private"
        )
        Client(args).main(args.negative, args.keep)
    except RuntimeError as err:
        sys.exit(str(err))
    except Exception as err:
        sys.exit("Synthetic desktop test failed · " + type(err).__name__)
