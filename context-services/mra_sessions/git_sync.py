"""Trusted Git writer. Only vetted regular files enter the bare object store.

The workspace's Git directory, environment, commands, hooks and remotes never
enter the worker. A local checkpoint needs no network. Only state can hand out
an approved push job, referring to immutable commits in this store.
"""

from __future__ import annotations

import fcntl
import http.client
import os
import re
import ssl
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

from . import checkpoints as rules
from .common import Fault, Remote, decode, digest, encode, event, fields, require, uid

MAIN = "refs/heads/main"
ZERO = "0" * 40
CONFIG = Path("/run/git/config.json")
PASSWORD = Path("/run/writer/password")


def oid(value):
    require(isinstance(value, str) and re.fullmatch("[0-9a-f]{40}", value))
    return value


class Target:
    """One restricted Gitea writer and repository per worker deployment."""

    protocol = "https"

    def __init__(self, config, credential=PASSWORD):
        fields(config, ("version", "workspace", "repository", "repository_id", "origin", "writer"))
        require(
            config["version"] == 1
            and type(config["repository_id"]) is int
            and config["repository_id"] > 0
        )
        self.workspace = uid(config["workspace"])
        self.repository = config["repository"]
        self.writer = config["writer"]
        self.origin = config["origin"]
        self.identity = config["repository_id"]
        self.password = credential
        require(
            re.fullmatch(r"[a-zA-Z0-9_-]+/[a-zA-Z0-9_-]+", self.repository)
            and re.fullmatch(r"[a-zA-Z0-9_-]+", self.writer)
            and re.fullmatch(r"https://[a-zA-Z0-9.-]+(:[0-9]{1,5})?", self.origin)
        )
        self.url = f"{self.origin}/{self.repository}.git"

    def verify(self):
        origin = urlparse(self.origin)
        conn = http.client.HTTPSConnection(
            origin.hostname, origin.port or 443, timeout=8, context=ssl.create_default_context()
        )
        secret = self.password.read_text().strip()
        require(len(secret) > 16 and secret.isalnum(), "denied")
        try:
            conn.request(
                "GET",
                "/api/v1/repos/" + self.repository,
                headers={"Authorization": "token " + secret, "Accept": "application/json"},
            )
            response = conn.getresponse()
            require(
                response.status == 200,
                "denied" if response.status in (401, 403, 404) else "unavailable",
            )
            data = decode(response.read(65536))
            require(
                data["full_name"] == self.repository
                and data["id"] == self.identity
                and data["private"] is True
                and data["has_actions"] is False
                and data["mirror"] is False
                and data["archived"] is False
                and data["permissions"]["push"] is True
                and data["permissions"]["admin"] is False
                and data["default_branch"] == "main"
                and data["clone_url"] == self.url,
                "denied",
            )
        finally:
            conn.close()

    def credentials(self):
        return {
            "MRA_USER": self.writer,
            "MRA_FILE": str(self.password),
            "GIT_ASKPASS": "/opt/session/askpass.sh",
        }


class Store:
    def __init__(self, root, target):
        self.target = target
        self.root = root
        self.repo = root / "trusted.git"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not self.repo.exists():
            self.run("init", "--bare", "--initial-branch=main", str(self.repo))
        require(self.repo.is_dir() and not self.repo.is_symlink())
        require(self.run("rev-parse", "--is-bare-repository").strip() == b"true")

    def run(self, *args, data=b"", index=None, online=False, allowed=(0,)):
        env = {
            "PATH": os.defpath,
            "HOME": "/nonexistent",
            "LANG": "C",
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_DIR": str(self.repo),
            "GIT_ALLOW_PROTOCOL": self.target.protocol if online else "",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "mrassistant",
            "GIT_AUTHOR_EMAIL": "workspace@example.invalid",
            "GIT_COMMITTER_NAME": "mrassistant",
            "GIT_COMMITTER_EMAIL": "workspace@example.invalid",
        }
        if index:
            env["GIT_INDEX_FILE"] = str(index)
        if online:
            env.update(self.target.credentials())
        try:
            response = subprocess.run(
                [
                    "git",
                    "-c",
                    "core.hooksPath=" + os.devnull,
                    "-c",
                    "credential.helper=",
                    "-c",
                    "http.followRedirects=false",
                    "-c",
                    "core.quotePath=false",
                    "-c",
                    "gc.auto=0",
                    "-c",
                    "protocol.ext.allow=never",
                    *args,
                ],
                cwd=self.root,
                env=env,
                input=data,
                capture_output=True,
                timeout=22 if online else 8,
            )
        except subprocess.TimeoutExpired:
            raise Fault("unavailable") from None
        require(response.returncode in allowed, "unavailable" if online else "conflict")
        return response.stdout

    def head(self, ref=MAIN):
        result = self.run("rev-parse", "--verify", "--quiet", ref, allowed=(0, 1))
        return oid(result.strip().decode()) if result else None

    def diff(self, base, tip):
        if not base:
            base = oid(self.run("mktree").strip().decode())
        diff = self.run(
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--no-prefix",
            oid(base),
            oid(tip),
            "--",
        )
        require(len(diff) <= rules.MAX_DIFF, "too_large")
        return diff.decode()

    def tree(self, ref):
        files = {}
        total = 0
        for line in self.run("ls-tree", "-r", "-l", "-z", oid(ref)).split(b"\0"):
            if not line:
                continue
            info, raw = line.split(b"\t", 1)
            mode, kind, sha, size = info.split()
            path = raw.decode()
            require(
                kind == b"blob"
                and mode == b"100644"
                and int(size) <= rules.MAX_FILE
                and rules.allowed(path)
            )
            total += int(size)
            require(total <= rules.MAX_SNAPSHOT and len(files) < 256, "too_large")
            files[path] = oid(sha.decode())
        require(len(files) == len({p.casefold() for p in files}))
        return files

    def checkpoint(self, job):
        # A committed receipt ref makes replay after a lost response deterministic.
        receipt = "refs/receipts/" + uid(job["id"])
        witness = "refs/requests/" + uid(job["id"])
        manifest = job["snapshot"]
        # Only state adds the publication policy. Validate the workspace's
        # original fields and bind the full, unmodified job to the receipt.
        require(isinstance(manifest, dict))
        snapshot = manifest.copy()
        auto_push = snapshot.pop("auto_push", False)
        require(type(auto_push) is bool)
        content = rules.validate(snapshot)
        base = manifest["base"]
        published = job["remote_tip"]
        fingerprint = digest(encode([manifest, published])).encode()
        saved = self.head(receipt)
        if saved:
            require(
                saved == self.head() and self.run("cat-file", "blob", witness) == fingerprint,
                "conflict",
            )
            return saved, self.diff(published, saved)
        require(base == self.head(), "conflict")
        # HEAD still guards the local checkpoint sequence. An automatic job
        # must never inherit omitted files or edits from an unpushed checkpoint.
        source = published if auto_push else base
        existing = self.tree(source) if source is not None else {}
        deleted = set(manifest["deleted"])
        local_only = deleted - existing.keys()
        if local_only:
            require(auto_push and base and local_only <= self.tree(base).keys(), "conflict")
        with tempfile.TemporaryDirectory(dir=self.root) as scratch:
            index = Path(scratch) / "index"
            if source:
                self.run("read-tree", source, index=index)
            rows = []
            for path in manifest["deleted"]:
                if path in existing:
                    rows.append(f"0 {ZERO}\t{path}\0")
            for path, data in sorted(content.items()):
                sha = oid(self.run("hash-object", "-w", "--stdin", data=data).strip().decode())
                rows.append(f"100644 {sha}\t{path}\0")
            self.run("update-index", "-z", "--index-info", index=index, data="".join(rows).encode())
            tree = oid(self.run("write-tree", index=index).strip().decode())
        # No implicit removal through path/file collisions.
        require(set(self.tree(tree)) == (set(existing) - deleted) | set(content))
        if published and self.run("rev-parse", oid(published) + "^{tree}").strip().decode() == tree:
            tip = published
        else:
            # Retain every private checkpoint through its receipt. Parent a
            # publishable commit only on the last approved remote version so
            # a later approval cannot publish rejected intermediate history.
            parents = ["-p", published] if published else []
            tip = oid(
                self.run("commit-tree", tree, *parents, data=(manifest["summary"] + "\n").encode())
                .strip()
                .decode()
            )
        changes = self.diff(published, tip)
        proof = oid(self.run("hash-object", "-w", "--stdin", data=fingerprint).strip().decode())
        self.run(
            "update-ref",
            "--stdin",
            data=(
                f"start\nupdate {MAIN} {tip} {base or ZERO}\ncreate {receipt} {tip}\n"
                f"create {witness} {proof}\nprepare\ncommit\n"
            ).encode(),
        )
        return tip, changes

    def remote(self):
        data = self.run("ls-remote", "--heads", self.target.url, MAIN, online=True).splitlines()
        if not data:
            return None
        require(len(data) == 1)
        value, ref = data[0].decode().split("\t")
        require(ref == MAIN)
        return oid(value)

    def push(self, job):
        tip = oid(job["tip"])
        before = job["remote_tip"]
        require(
            self.head("refs/receipts/" + uid(job["id"])) == tip and self.head() == tip, "conflict"
        )
        parents = self.run("show", "-s", "--format=%P", tip).strip().decode()
        require(parents == (before or ""), "conflict")
        self.target.verify()
        current = self.remote()
        if current == tip:
            return
        require(current == before, "conflict")
        if before:
            self.run("merge-base", "--is-ancestor", oid(before), tip)
        # Compare-and-swap even for creation. The ancestry check above also
        # prevents rewrites if the target changes between discovery and push.
        self.run(
            "push",
            "--porcelain",
            "--no-verify",
            f"--force-with-lease={MAIN}:{before or ''}",
            self.target.url,
            tip + ":" + MAIN,
            online=True,
        )
        require(self.remote() == tip, "conflict")

    def restore(self, tip, destination):
        """Operator only. Never overlay files on a nonempty workspace."""
        require(
            self.head() == oid(tip)
            and destination.is_dir()
            and not destination.is_symlink()
            and not any(destination.iterdir()),
            "conflict",
        )
        self.run("fsck", "--strict", "--no-dangling")
        contents = {}
        for path, sha in self.tree(tip).items():
            data = self.run("cat-file", "blob", sha)
            rules.safe(path, data)
            contents[path] = data
        for path, data in contents.items():
            output = destination / path
            output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with output.open("xb") as fp:
                fp.write(data)
                fp.flush()
                os.fsync(fp.fileno())
        return len(contents)


def step(store, send):
    job = send("poll")
    if job["op"] == "idle":
        return False
    require(job["repository"] == store.target.repository, "denied")
    key = uid(job["id"])
    proof = {}
    if "receipt" in job:
        proof = dict(receipt=uid(job["receipt"]), generation=uid(job["generation"]))
    try:
        if job["op"] == "push":
            store.push(job)
            send("pushed", **proof, id=key, tip=job["tip"])
        else:
            require(job["op"] == "checkpoint")
            tip, diff = store.checkpoint(job)
            send("record", **proof, id=key, tip=tip, diff=diff, remote_tip=job["remote_tip"])
    except (ValueError, TypeError, KeyError):
        send("failed", **proof, id=key, conflict=False)
    except Fault as problem:
        if problem.reason in ("invalid", "conflict", "too_large"):
            send("failed", **proof, id=key, conflict=problem.reason == "conflict")
        else:
            # Retry a lost receipt only after a fresh poll and remote check.
            raise
    return True


class DeployKey:
    """The sync worker has no Gitea API credential and can only use its own deploy key."""

    protocol = "ssh"

    def __init__(self, config, root, info):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives import serialization as ser
        from .git_setup import public
        from .common import atomic

        fields(config, ("version", "owner", "host", "port", "host_key"))
        self.workspace = uid(info["workspace"])
        self.repository = info["repository"]
        self.identity = info["repository_id"]
        self.deploy_id = info["deploy_id"]
        host = config["host"]
        port = config["port"]
        require(
            config["version"] == 2
            and re.fullmatch("[a-zA-Z0-9.-]+", host)
            and type(port) is int
            and 1 <= port <= 65535
            and re.fullmatch("[a-zA-Z0-9_-]+", config["owner"])
            and self.repository == config["owner"] + "/ws-" + self.workspace.replace("-", ""),
            "denied",
        )
        self.url = f"ssh://git@{host}:{port}/{self.repository}.git"
        self.path = root / "deploy-key"
        self.hosts = root / "known_hosts"
        addr = host if port == 22 else f"[{host}]:{port}"
        atomic(self.hosts, (addr + " " + public(config["host_key"]) + "\n").encode())
        require(not self.path.is_symlink(), "conflict")
        if not self.path.exists():
            require(info["public_key"] is None and info["state"] == "reserved", "quarantine")
            secret = Ed25519PrivateKey.generate()
            atomic(
                self.path,
                secret.private_bytes(
                    ser.Encoding.PEM, ser.PrivateFormat.OpenSSH, ser.NoEncryption()
                ),
            )
        meta = self.path.stat()
        require(
            self.path.is_file()
            and meta.st_nlink == 1
            and meta.st_uid == os.getuid()
            and meta.st_size < 8192,
            "conflict",
        )
        # A Kubernetes fsGroup mount can grant group read on remount.
        self.path.chmod(0o600)
        private = ser.load_ssh_private_key(self.path.read_bytes(), None)
        require(isinstance(private, Ed25519PrivateKey), "conflict")
        self.public = (
            private.public_key()
            .public_bytes(ser.Encoding.OpenSSH, ser.PublicFormat.OpenSSH)
            .decode()
        )
        require(info["public_key"] in (None, self.public), "conflict")

    def verify(self):
        require(
            type(self.identity) is int
            and self.identity > 0
            and type(self.deploy_id) is int
            and self.deploy_id > 0,
            "denied",
        )

    def credentials(self):
        import shlex

        return {
            "GIT_SSH_VARIANT": "ssh",
            "GIT_SSH_COMMAND": shlex.join(
                [
                    "/usr/bin/ssh",
                    "-F",
                    "/dev/null",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "IdentitiesOnly=yes",
                    "-o",
                    "IdentityAgent=none",
                    "-o",
                    "StrictHostKeyChecking=yes",
                    "-o",
                    "ForwardAgent=no",
                    "-o",
                    "HostKeyAlgorithms=ssh-ed25519",
                    "-o",
                    "GlobalKnownHostsFile=/dev/null",
                    "-o",
                    "ConnectTimeout=6",
                    "-o",
                    "UserKnownHostsFile=" + str(self.hosts),
                    "-i",
                    str(self.path),
                ]
            ),
        }


def bind(config, root, client):
    info = client.post("/internal/writer", dict(action="binding"))
    if not info:
        return None
    target = DeployKey(config, root, info)
    directory = root / target.workspace
    require(
        not directory.is_symlink() and (not info["tip"] or (directory / "trusted.git").is_dir()),
        "quarantine",
    )
    if info["state"] == "reserved":
        if not info["public_key"]:
            client.post(
                "/internal/writer",
                dict(action="key", workspace=target.workspace, public_key=target.public),
            )
        return None
    target.verify()
    if info["state"] == "verifying":
        store = Store(directory, target)
        require(store.head() == info["tip"] and store.remote() is None, "conflict")
        client.post(
            "/internal/writer",
            dict(
                action="verified",
                workspace=target.workspace,
                repository_id=target.identity,
                deploy_id=target.deploy_id,
            ),
        )
        return None
    require(info["state"] == "ready")
    if not info["enabled"]:
        return None
    return Store(directory, target)


def serve():
    config = decode(CONFIG.read_bytes())
    root = Path("/store")
    with (root / "writer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        client = Remote()
        store = None
        if config["version"] == 1:
            target = Target(config)
            store = Store(root / target.workspace, target)

        def send(action, **values):
            return client.post(
                "/internal/git", dict(action=action, workspace=store.target.workspace, **values)
            )

        delay = 1
        while True:
            try:
                require(decode(CONFIG.read_bytes()) == config, "conflict")
                if store is None:
                    store = bind(config, root, client)
                delay = (1 if step(store, send) else 5) if store else 12
            except Exception:
                event("git_unavailable")
                delay = min(delay * 2, 60)
                if config["version"] == 2:
                    store = None
            time.sleep(delay)
