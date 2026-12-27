"""One non-administrator account creates private repositories for reserved writers."""

import http.client
import re
import ssl
import time
from pathlib import Path
from urllib.parse import urlparse

from .common import Fault, Remote, decode, encode, event, fields, require, uid

SETTINGS = Path("/run/git/config.json")
TOKEN = Path("/run/owner/password")
FEATURES = (
    "has_actions",
    "has_packages",
    "has_wiki",
    "has_projects",
    "has_issues",
    "has_releases",
    "has_pull_requests",
)


class Gitea:
    def __init__(self, origin, credential):
        require(re.fullmatch(r"https://[a-zA-Z0-9.-]+(:[0-9]{1,5})?", origin))
        self.origin = origin
        self.credential = credential

    def request(self, method, path, body=None, allow=(200,)):
        target = urlparse(self.origin)
        token = self.credential.read_text().strip()
        require(re.fullmatch(r"[a-zA-Z0-9]{24,128}", token), "denied")
        conn = http.client.HTTPSConnection(
            target.hostname, target.port or 443, timeout=8, context=ssl.create_default_context()
        )
        try:
            conn.request(
                method,
                "/api/v1/" + path,
                None if body is None else encode(body),
                headers={
                    "Authorization": "token " + token,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
            )
            response = conn.getresponse()
            raw = response.read(1024 * 1024 + 1)
            require(
                response.status in allow and len(raw) <= 1024 * 1024,
                "denied" if response.status in (401, 403) else "unavailable",
            )
            return decode(raw) if raw and response.status != 404 else None
        finally:
            conn.close()


def rotated_title(name,key):
    import hashlib
    return name+"-"+hashlib.sha256(public(key).encode()).hexdigest()[:16]


def public(value):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    require(isinstance(value, str) and re.fullmatch(r"ssh-ed25519 [0-9a-zA-Z+/]{68}", value))
    key = serialization.load_ssh_public_key(value.encode())
    require(isinstance(key, Ed25519PublicKey))
    return key.public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    ).decode()


class Setup:
    def __init__(self, config, api=None, remote=None):
        fields(config, ("owner", "owner_id", "account", "origin", "version"))
        require(
            config["version"] == 2
            and re.fullmatch(r"[a-zA-Z0-9_-]+", config["owner"])
            and type(config["owner_id"]) is int
            and config["owner_id"] > 0
        )
        self.owner = config["owner"]
        self.identity = config["owner_id"]
        self.account = config["account"]
        self.api = api or Gitea(config["origin"], TOKEN)
        self.remote = remote or Remote()

    def prepare(self, job):
        fields(
            job,
            (
                "workspace",
                "attempt",
                "marker",
                "public_key",
                "repository",
                "repository_id",
                "deploy_id",
            ),
        )
        name = "ws-" + uid(job["workspace"]).replace("-", "")
        require(job["repository"] == self.owner + "/" + name, "denied")
        marker = "mrassistant " + uid(job["marker"])
        key = public(job["public_key"])
        initial = job["repository_id"] is None
        require(initial == (job["deploy_id"] is None), "conflict")
        request = self.api.request
        login = request("GET", "user")
        require(login["login"] == self.account and login["is_admin"] is False, "conflict")
        org = request("GET", "orgs/" + self.owner)
        require(
            org["id"] == self.identity
            and org["username"] == self.owner
            and org["visibility"] == "private",
            "conflict",
        )
        path = "repos/" + job["repository"]
        repo = request("GET", path, allow=(200, 404))
        if repo is None:
            require(initial, "conflict")
            repo = request(
                "POST",
                "orgs/" + self.owner + "/repos",
                dict(
                    name=name,
                    description=marker,
                    private=True,
                    auto_init=False,
                    default_branch="main",
                ),
                (201,),
            )
        identity = repo["id"]
        require(
            type(identity) is int
            and identity > 0
            and (initial or job["repository_id"] == identity),
            "conflict",
        )

        def verify(data):
            require(
                data["id"] == identity
                and data["owner"]["login"] == self.owner
                and data["owner"]["id"] == self.identity
                and data["permissions"]["admin"] is True
                and data["description"] == marker
                and data["private"] is True
                and (not initial or data["empty"] is True)
                and data["mirror"] is False
                and data["archived"] is False
                and data["full_name"] == job["repository"]
                and data["default_branch"] == "main"
                and data["clone_url"] == self.api.origin + "/" + job["repository"] + ".git",
                "conflict",
            )

        verify(repo)
        if initial:
            request("PATCH", path, dict.fromkeys(FEATURES, False))
        key_path = path + "/keys"
        keys = request("GET", key_path + "?limit=2")
        if not keys and initial:
            request("POST", key_path, dict(title=name, key=key, read_only=False), (201,))
            keys = request("GET", key_path + "?limit=2")
        require(len(keys) == 1, "conflict")
        bound = keys[0]
        require(
            bound["title"] in (name, rotated_title(name,key))
            and bound["read_only"] is False
            and bound["key"].strip() == key
            and type(bound["id"]) is int
            and bound["id"] > 0
            and (initial or bound["id"] == job["deploy_id"]),
            "conflict",
        )
        repo = request("GET", path)
        verify(repo)
        require(repo["has_actions"] is False, "conflict")
        return {"repository_id": identity, "deploy_id": bound["id"]}

    def send(self, action, **args):
        return self.remote.post("/internal/git-setup", dict(action=action, **args))

    def step(self):
        job = self.send("claim")
        if not job:
            return False
        key = {"workspace": uid(job["workspace"]), "attempt": uid(job["attempt"])}
        try:
            binding = self.prepare(job)
        except Exception as error:
            conflict = isinstance(error, Fault) and error.reason == "conflict"
            self.send("failed", **key, conflict=conflict)
            event("repository_conflict" if conflict else "repository_unavailable")
        else:
            self.send("created", **key, **binding)
        return True


def serve():
    setup = Setup(decode(SETTINGS.read_bytes()))
    while True:
        try:
            time.sleep(1 if setup.step() else 5)
        except Exception:
            event("git_setup_unavailable")
            time.sleep(10)
