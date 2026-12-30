"""Offline install profiles, signatures and capability combinations."""

import contextlib
import datetime as dt
import hashlib
import io
import json
from pathlib import Path
import secrets
import sys
import tempfile
from unittest.mock import Mock, patch
from uuid import uuid4

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy/render"))
import cli
from bundle import Release, build
from store import atomic, Error, digest
from site_config import Site, initialize, inspect_tls
from render import render
import sessions
import rotation


class Fake:
    def __init__(self, *args):
        self.cluster = str(uuid4())

    def identity(self):
        return self.cluster


def make_bundle(path):
    private = Ed25519PrivateKey.generate()
    key = private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    atomic(path / "test.pub", key)
    manifest = build.manifest(
        "arm64",
        {
            role: dict(
                ref=build.TAG + role + "@sha256:" + digest(role),
                bytes=1,
                sha256=digest(role),
                inputs=digest(role),
            )
            for role in (*build.CORE, *build.BUNDLED, *build.SESSIONS, *build.EXTRAS)
        },
        "buildctl fixture",
    )
    atomic(path / "release.json", manifest)
    atomic(
        path / "release.json.sig", private.sign((path / "release.json").read_bytes())
    )


def create(base, profile="local"):
    bundle = base.parent
    pwd = bundle / "owner.pass"
    atomic(pwd, secrets.token_urlsafe(34).encode())
    extra = (
        [
            "--context",
            "test",
            "--kubeconfig",
            "/tmp/k3s",
            "--storage-class",
            "existing-disks",
            "--api",
            "192.168.3.9",
            "--peer",
            "192.168.3.2/32",
        ]
        if profile == "existing"
        else []
    )
    a = cli.arguments(
        [
            "init",
            "--dir",
            str(base),
            "--release",
            str(bundle),
            "--release-key",
            str(bundle / "test.pub"),
            "--profile",
            profile,
            "--node",
            "mra-test",
            "--address",
            "192.168.3.9",
            "--password-file",
            str(pwd),
            *extra,
        ]
    )
    initialize(base, a, Fake)
    return opened(base)


def opened(base):
    s = Site(base)
    s.release = Release(s.base, s.s, s.directory)
    return s


def run(root):
    make_bundle(root)
    for profile in ("local", "server", "existing"):
        s = create(root / profile, profile)
        if profile == "local":

            class Expired(dt.datetime):
                @classmethod
                def now(cls, tz=None):
                    return super().now(tz) + dt.timedelta(days=181)

            with patch("site_config.dt.datetime", Expired):
                try:
                    inspect_tls(s.base, s.s)
                except Error as exc:
                    assert "expired" in str(exc)
                else:
                    raise AssertionError("Accepted expired identity")
            browser = s.base / "tls/browser-ca/ca.pem"
            saved = browser.read_bytes()
            atomic(browser, (s.base / "tls/edge-ca/ca.pem").read_bytes())
            try:
                inspect_tls(s.base, s.s)
            except Error as exc:
                assert "certificate chain" in str(exc)
            else:
                raise AssertionError("Accepted an untrusted leaf")
            atomic(browser, saved)
            inspect_tls(s.base, s.s)
        original = render(s)
        assert not any(
            "owner-codex" in k or "mrassistant-sessions" in k for k in original
        )
        assert original == render(opened(s.base))
        import task_mirror

        assert not any("todoist" in name for name in original)
        with (
            patch("task_mirror.hidden", return_value="test-credential"),
            patch("task_mirror.resolve", return_value=["1.1.1.1"]),
        ):
            task_mirror.command(
                s, None, cli.arguments(["todoist", "configure", "--account-id", "test"])
            )
        staged = render(opened(s.base))
        spec = staged["Deployment/mrassistant-state/mrassistant-pilot"]["spec"][
            "template"
        ]["spec"]
        assert "test-credential" not in str(spec)
        assert "NetworkPolicy/mrassistant-state/todoist-sync" in staged
        for c in spec["initContainers"] + spec["containers"]:
            names = {v["name"] for v in c["volumeMounts"]}
            assert ("todoist" in names) == (c["name"] == "todoist")
            assert ("todoist-socket" in names) == (c["name"] in ("state", "todoist"))
        assert sum(c["name"] == "todoist" for c in spec["containers"]) == 1
        assert (s.base / "integrations/todoist.json").stat().st_mode & 0o077 == 0
        assert "test-credential" not in (s.base / "site.yaml").read_text()
        assert "test-credential" not in str(s.state)
        assert any(
            x.get("name") == "MRASSISTANT_TODOIST_SOCKET"
            and x.get("value") == "/todoist/adapter.sock"
            for c in spec["containers"]
            if c["name"] == "state"
            for x in c["env"]
        )
        test_operator = Mock()
        test_operator.cmd.return_value.returncode = 0
        test_operator.cmd.return_value.stdout = b'{"ok":true}'
        for args, tail in [
            (["preview", "--descriptions"], ["preview", "--descriptions"]),
            (["enable", "--accept", "a" * 64], ["enable", "a" * 64]),
            (["status"], ["status"]),
            (["pause"], ["pause"]),
            (["rebaseline"], ["rebaseline"]),
        ]:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                task_mirror.command(s, test_operator, cli.arguments(["todoist", *args]))
            assert json.loads(out.getvalue()) == {"ok": True}
            assert test_operator.cmd.call_args.args == (
                "exec",
                "-n",
                "mrassistant-state",
                "deployment/mrassistant-pilot",
                "-c",
                "state",
                "--",
                "mrassistant",
                "prototype",
                "--dir",
                "/runtime/home",
                "todoist",
                *tail,
            )
        test_operator.reset_mock()
        for args in (
            ["configure", "--account-id", "other"],
            ["enable", "--accept", "stale"],
        ):
            try:
                task_mirror.command(s, test_operator, cli.arguments(["todoist", *args]))
            except Error:
                pass
            else:
                raise AssertionError("Unexpected mirror activation or account switch")
        test_operator.cmd.assert_not_called()
        ca = s.ca.read_bytes()
        rotation.run(s, None, cli.arguments(["rotate", "links"]))
        assert s.ca.read_bytes() == ca
        for providers in [["codex"], ["vibe"], ["codex", "vibe"]]:
            params = ["sessions", "configure"] + [
                item for p in providers for item in ["--provider", p]
            ]
            sessions.command(s, None, cli.arguments(params))
            s = opened(s.base)
            result = render(s)
            assert result == render(opened(s.base))
            assert all("sessions-git" not in name for name in result)
            for provider in sessions.PROVIDERS:
                assert ("Deployment/mrassistant-auth/owner-" + provider in result) == (
                    provider in providers
                )
            policy = next(
                x
                for k, x in result.items()
                if k.startswith("ConfigMap/mrassistant-state/session-policy-")
            )
            rules = json.loads(policy["data"]["policy.json"])["installation"]
            assert (
                rules["launch_hold"]
                and rules["providers"] == providers
                and rules["writers"] == 0
                and rules["automatic"]
            )
            assert all(
                not x.get("spec", {})
                .get("template", {})
                .get("spec", {})
                .get("hostNetwork")
                for x in result.values()
            )
            assert all(
                x["spec"]["storageClassName"] == s.s["cluster"]["storageClass"]
                for x in result.values()
                if x["kind"] == "PersistentVolumeClaim"
            )
            assert not any(x["kind"] == "PersistentVolume" for x in result.values())
        print(
            profile,
            "repeatable renders, links rotation, disabled, single and dual providers",
            file=sys.stderr,
        )
    atomic(root / "release.json.sig", bytes(64))
    try:
        opened(s.base)
        raise AssertionError("Invalid signature accepted")
    except Error:
        pass


if __name__ == "__main__":
    with (
        tempfile.TemporaryDirectory() as tmp,
        contextlib.redirect_stdout(io.StringIO()),
    ):
        run(Path(tmp).resolve())
