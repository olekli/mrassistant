"""Synthetic-only entrypoint layered on the pinned runtime by rehearsal.Dockerfile.

The actual supervisor, manager, coordinator, CLIs, MFA owner state machines,
MCP bridge, pilot and database run unchanged. Replace the upstream issuers and
inference with fixtures. The namespace also denies outbound internet.
"""

import base64
import http.server
import json
import os
import sys
from pathlib import Path

HERE = Path("/opt/session")
sys.path.insert(0, str(HERE))

import real_start
import provider
from mra_sessions import owner
from mra_sessions.common import encode
from mra_sessions.providers import Credential, claims

KIND = provider.KIND


def token(version):
    expiry = 2051222400
    data = claims(provider.login.fake_tokens(version)["access_token"])
    data.update(
        exp=expiry,
        jti=version,
        iss="https://auth.mistral.ai",
        aud="fixture",
        sub="synthetic",
    )
    header = (
        base64.urlsafe_b64encode(encode(dict(alg="RS256", typ="JWT")))
        .decode()
        .rstrip("=")
    )
    bearer = (
        header
        + "."
        + base64.urlsafe_b64encode(encode(data)).decode().rstrip("=")
        + ".fixture"
    )
    return Credential(
        bearer,
        expiry,
        dict(
            provider=KIND,
            account="test-account",
            user="test-user",
            organization=provider.ORG,
            workspace=provider.WS,
        ),
        "test-" + version,
        dict(chatgptPlanType="plus") if KIND == "codex" else {},
    )


class Issuer:
    def __init__(self, path=None):
        self.path = path

    def load(self, **kw):
        return token("v2" if self.path is None or self.path.exists() else "v1")

    def renew(self):
        self.path.touch(exist_ok=False)


def workflow():
    import workspace

    bridge = workspace.Bridge()
    instructions = Path("AGENTS.md").read_text()
    assert "# misc" in instructions
    result = bridge.invoke("upload_list", {})
    expected = next(
        row["upload_id"] for row in result["items"] if row["filename"] == "encoded.txt"
    )
    upload = bridge.invoke("workspace_import", dict(upload_id=expected))
    data = Path(upload["path"]).read_bytes()
    assert data == b"K\xf6ln \x80"
    Path("result.txt").write_text(data.decode("cp1252"))
    label = "misc-" + KIND
    bridge.invoke("task_create", dict(title="workspace-tool-confirmed " + label))
    path = Path("/output", label + ".txt")
    path.write_text(label + " · " + Path("result.txt").read_text())
    bridge.invoke("workspace_propose_export", dict(filename=path.name))
    path.write_text("changed after review request")
    print("verified")


def main(action):
    if action == "trial-command":
        return workflow()
    if action == "admin":
        assert sys.argv[2] == "status"
        return real_start.main(sys.argv[1:])
    if action == "owner":
        root = Path("/login")
        fake = Issuer(root / "rotated")
        owner.provider = lambda *_: fake
        if not (root / "state.json").exists():
            owner.activate(root, fake, fake.load().binding)
    exe = "/usr/bin/python3" if KIND == "codex" else "/usr/local/bin/python3"
    provider.COMMAND = provider.COMMAND.partition("python3 -IB -c")[0] + (
        exe + " -IBu /opt/session/start.py trial-command"
    )
    if action == "terminal" and KIND == "codex":
        import codex_bridge

        old = codex_bridge.Bridge.__init__

        def setup(self, credential, command):
            return old(self, credential, [*command, *provider.options()])

        codex_bridge.Bridge.__init__ = setup
        mock = http.server.ThreadingHTTPServer(("127.0.0.1", 8137), provider.Model)
        mock.initial = token("v1").bearer
        mock.client = Issuer()
        mock.failed = mock.accepted = 0
        provider.start(mock)
    if action == "vibe-bridge":
        from vibe_bridge import Bridge
        import credentials

        return Bridge(credentials.Credentials("vibe")).run(
            [sys.executable, "-IBu", str(HERE / "start.py"), "trial-model"]
        )
    if action == "trial-model":
        return provider.vibe_server()
    return real_start.main([action])


if __name__ == "__main__":
    os.umask(0o077)
    assert __debug__ and os.getuid() == 1004
    main(sys.argv[1])
