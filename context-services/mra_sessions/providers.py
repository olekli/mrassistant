"""Login owners only. Renewable credentials never cross this module's service boundary."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import os
import select
import subprocess
import time
from dataclasses import dataclass, field

from .common import decode, digest, encode, require, sync_directory, uid

MISTRAL = "https://api.mistral.ai"


@dataclass(frozen=True)
class Credential:
    bearer: str = field(repr=False)
    expires: int
    binding: dict
    successor: str = field(repr=False)
    metadata: dict = field(default_factory=dict)

    @property
    def fingerprint(self):
        return digest(self.bearer.encode())

    def ready(self, revision):
        common = dict(token=self.bearer, expiresAt=self.expires * 1000, revision=revision)
        if self.binding["provider"] == "codex":
            return dict(
                common,
                kind="chatgptAuthTokens",
                chatgptAccountId=self.binding["account"],
                **self.metadata,
            )
        return dict(
            common,
            kind="oidc_id_token",
            audience=MISTRAL,
            organizationId=self.binding["organization"],
            workspaceId=self.binding["workspace"],
        )


def claims(token):
    # Expiry hints from a provider-managed bundle, never used to authenticate a caller.
    h, data, s = token.split(".")
    require(h and s and 0 < len(data) < 32768, "sign_in_required")
    return decode(base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)))


def persist(path):
    require(
        path.is_file()
        and not path.is_symlink()
        and path.stat().st_nlink == 1
        and path.stat().st_mode & 0o077 == 0,
        "sign_in_required",
    )
    with path.open("rb") as fp:
        os.fsync(fp.fileno())
    sync_directory(path.parent)


class Codex:
    def __init__(self, root):
        self.home = root / ".codex"
        self.path = self.home / "auth.json"

    def environment(self):
        return {
            "PATH": os.environ["PATH"],
            "HOME": str(self.home.parent),
            "CODEX_HOME": str(self.home),
            "RUST_LOG": "off",
            "LANG": "C.UTF-8",
        }

    def login(self):
        # Codex rejects an explicitly set CODEX_HOME until the directory exists.
        # This is the first operation on a freshly provisioned login volume.
        self.home.mkdir(mode=0o700, exist_ok=True)
        require(
            not self.home.is_symlink()
            and self.home.is_dir()
            and self.home.stat().st_uid == os.getuid()
            and self.home.stat().st_mode & 0o077 == 0,
            "sign_in_required",
        )
        subprocess.run(
            ["codex", "login", "--device-auth", "-c", 'cli_auth_credentials_store="file"'],
            check=True,
            env=self.environment(),
            cwd=self.home.parent,
        )

    def logout(self):
        subprocess.run(
            ["codex", "logout", "-c", 'cli_auth_credentials_store="file"'],
            check=True,
            env=self.environment(),
            cwd=self.home.parent,
        )

    def load(self, **kwargs):
        persist(self.path)
        data = decode(self.path.read_bytes())
        require(
            data.get("auth_mode", "chatgpt") == "chatgpt" and not data.get("OPENAI_API_KEY"),
            "sign_in_required",
        )
        tokens = data["tokens"]
        token = tokens["access_token"]
        access = claims(token)
        profile = claims(tokens["id_token"])["https://api.openai.com/auth"]
        account = tokens.get("account_id") or profile["chatgpt_account_id"]
        user = profile.get("chatgpt_user_id") or profile.get("user_id")
        require(
            user
            and account == profile["chatgpt_account_id"]
            and access.get("https://api.openai.com/auth", {}).get("chatgpt_account_id", account)
            == account
            and tokens["refresh_token"]
            and type(access["exp"]) is int,
            "sign_in_required",
        )
        meta = {}
        if plan := profile.get("chatgpt_plan_type"):
            meta["chatgptPlanType"] = plan
        return Credential(
            token,
            access["exp"],
            dict(provider="codex", account=account, user=user),
            digest(tokens["refresh_token"].encode()),
            meta,
        )

    def command(self):
        return [
            "codex",
            "app-server",
            "--listen",
            "stdio://",
            "-c",
            'cli_auth_credentials_store="file"',
            "-c",
            "analytics.enabled=false",
            "-c",
            "features.apps=false",
            "-c",
            "features.shell_tool=false",
        ]

    def renew(self):
        # The managed app server remains the sole implementation of the refresh exchange.
        # Limit the process lifetime even if the server doesn't return its reply.
        with subprocess.Popen(
            self.command(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=self.environment(),
            cwd=self.home.parent,
            bufsize=0,
        ) as proc:
            try:
                deadline = time.monotonic() + 8
                pending = bytearray()

                def rpc(seq, method, params):
                    proc.stdin.write(encode(dict(id=seq, method=method, params=params)) + b"\n")
                    while True:
                        while b"\n" not in pending:
                            remaining = deadline - time.monotonic()
                            require(
                                remaining > 0
                                and select.select([proc.stdout], [], [], remaining)[0],
                                "renewal_uncertain",
                            )
                            buf = os.read(proc.stdout.fileno(), 16384)
                            require(buf and len(pending) < 1024 * 1024, "renewal_uncertain")
                            pending.extend(buf)
                        data, _, tail = pending.partition(b"\n")
                        pending[:] = tail
                        reply = decode(bytes(data))
                        if reply.get("id") == seq and "method" not in reply:
                            return reply["result"]

                rpc(1, "initialize", {"clientInfo": {"name": "mrassistant_owner", "version": "1"}})
                proc.stdin.write(b'{"method":"initialized"}\n')
                result = rpc(2, "account/read", {"refreshToken": True})
                require((result.get("account") or {}).get("type") == "chatgpt", "renewal_uncertain")
            finally:
                proc.stdin.close()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=0.4)
                if proc.poll() is None:
                    proc.kill()


class Vibe:
    def __init__(self, root):
        self.home = root / ".vibe"
        self.path = self.home / "oidc_tokens.json"
        os.environ.update(
            HOME=str(root),
            VIBE_HOME=str(self.home),
            VIBE_TOKEN_STORE="file",
            VIBE_CLI_OIDC_FLOW="device",
            VIBE_CLI_OIDC_ENABLED="1",
            VIBE_ENABLE_TELEMETRY="false",
            VIBE_ENABLE_MCP="false",
        )
        logging.disable(logging.CRITICAL)

    def login(self):
        # The regular --setup wizard also offers API keys. Only permit
        # subscription OIDC through the pinned provider's own device flow.
        from vibe.setup.auth._oidc_service import OidcService

        async def run():
            service = OidcService.from_env()
            attempt = await service.start(flow="device")
            shown = False
            try:
                while True:
                    status = service.poll(attempt.attempt_id)
                    require(
                        status.flow == "device" and status.status != "failed", "sign_in_required"
                    )
                    if status.status == "completed":
                        break
                    if status.verification_uri and status.user_code and not shown:
                        url, code = status.verification_uri, status.user_code
                        require(
                            url.startswith("https://") and url.isprintable() and code.isprintable()
                        )
                        print("Open", url, "and enter", code, flush=True)
                        shown = True
                    await asyncio.sleep(0.5)
            finally:
                if attempt.status != "completed":
                    await service.cancel(attempt.attempt_id)

        asyncio.run(asyncio.wait_for(run(), timeout=900))
        require(self.path.is_file() and not (self.home / ".env").exists(), "sign_in_required")

    def logout(self):
        from vibe.setup.auth._oidc_service import OidcService

        asyncio.run(OidcService.from_env().clear())

    def load(self, *, discover=False, binding=None):
        from vibe.setup.auth._oidc_config import OidcConfig
        from vibe.setup.auth._oidc_credentials import OidcCredentialStore
        from vibe.setup.auth._oidc_tenant import OidcTenantResolver, TenantSelection

        persist(self.path)
        config = OidcConfig.from_env()
        stored = asyncio.run(OidcCredentialStore().load())
        require(
            stored
            and stored.matches(config)
            and stored.subject
            and stored.id_token
            and stored.refresh_token
            and stored.id_token_expires_at
            and stored.audience == MISTRAL,
            "sign_in_required",
        )
        token = stored.id_token.get_secret_value()
        identity = dict(
            provider="vibe",
            account=stored.subject,
            issuer=stored.issuer,
            client=stored.client_id,
            audience=stored.audience,
        )
        if discover:
            tenant = asyncio.run(
                asyncio.wait_for(
                    OidcTenantResolver().resolve(
                        config.audience, stored.subject, token, TenantSelection.from_env()
                    ),
                    timeout=6,
                )
            )
            identity.update(
                organization=uid(str(tenant.organization_id)),
                workspace=uid(str(tenant.workspace_id)),
            )
        elif binding:
            identity.update(organization=binding["organization"], workspace=binding["workspace"])
        return Credential(
            token,
            int(stored.id_token_expires_at),
            identity,
            digest(stored.refresh_token.get_secret_value().encode()),
        )

    def renew(self):
        from vibe.setup.auth._oidc_service import OidcService

        async def run():
            await asyncio.wait_for(
                OidcService.from_env().access_tokens(
                    force_refresh=True, require_fresh_id_token=True
                ),
                timeout=7,
            )

        asyncio.run(run())


def provider(kind, root):
    require(
        not any(
            os.environ.get(key) for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "MISTRAL_API_KEY")
        ),
        "denied",
    )
    return {"codex": Codex, "vibe": Vibe}[kind](root)
