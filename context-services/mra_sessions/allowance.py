"""Operator-only subscription check. No renewal, model call, plan or payment change."""

from __future__ import annotations

import asyncio
import contextlib
import os
import tempfile
import time

from .common import decode, encode, require


async def codex(client, credential):
    # Use the same external auth contract as the terminal. The temporary server
    # never sees a login home or refresh token, and cannot rotate credentials.
    with tempfile.TemporaryDirectory() as home:
        env = dict(PATH=os.environ["PATH"], HOME=home, CODEX_HOME=home, RUST_LOG="off")
        proc = await asyncio.create_subprocess_exec(
            *client.command(),
            env=env,
            cwd=home,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=1048576,
        )

        async def rpc(index, method, params):
            proc.stdin.write(encode(dict(id=index, method=method, params=params)) + b"\n")
            await proc.stdin.drain()
            while True:
                result = decode(await proc.stdout.readline())
                if "method" in result:
                    require("id" not in result, "sign_in_required")
                    continue
                require(result.get("id") == index and "result" in result, "unavailable")
                return result["result"]

        try:
            async with asyncio.timeout(16):
                await rpc(
                    1,
                    "initialize",
                    {
                        "clientInfo": {"name": "mra_allowance", "version": "1"},
                        "capabilities": {"experimentalApi": True},
                    },
                )
                proc.stdin.write(b'{"method":"initialized"}\n')
                await rpc(
                    2,
                    "account/login/start",
                    dict(
                        type="chatgptAuthTokens",
                        accessToken=credential.bearer,
                        chatgptAccountId=credential.binding["account"],
                        **credential.metadata,
                    ),
                )
                data = await rpc(3, "account/rateLimits/read", {})
                rate = data.get("rateLimits") or {}
                windows = [
                    rate[k].get("usedPercent") for k in ("primary", "secondary") if rate.get(k)
                ]
                return dict(
                    provider="codex",
                    plan=rate.get("planType"),
                    used=windows,
                    subscription_available=bool(windows and rate.get("planType"))
                    and all(type(u) in (float, int) and 0 <= u < 95 for u in windows),
                )
        finally:
            proc.stdin.close()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=0.5)
            if proc.returncode is None:
                proc.kill()
                await proc.wait()


async def vibe(credential):
    from vibe.app_server._billing import HttpBillingGateway
    from vibe.core.platform_auth import PlatformCredentialSnapshot, PlatformCredentialRequired
    from vibe.setup.auth._oidc_tenant import OidcTenant

    tenant = OidcTenant(
        organization_id=credential.binding["organization"],
        workspace_id=credential.binding["workspace"],
    )

    class Static:
        async def resolve(self, target):
            require(target.base_url.startswith("https://api.mistral.ai/v1/"), "denied")
            return PlatformCredentialSnapshot(
                kind="oidc_id_token",
                headers={"Authorization": "Bearer " + credential.bearer, **tenant.headers},
                cache_namespace="trial",
                revision="status",
                principal="trial",
            )

        async def reject(self, *args, **kwargs):
            return PlatformCredentialRequired(reason="rejected")

    # Account-only interface on the OIDC audience. The EU inference endpoint
    # returns 404 for both account resources. No model content is submitted.
    data = await HttpBillingGateway().read(
        api_base="https://api.mistral.ai/v1", credentials=Static()
    )
    plan = data.subscription
    budget = data.budget.vibe_budget if data.budget else None
    used = budget.usage_percentage if budget else None
    payg = bool((plan and plan.vibe_payg_enabled) or (budget and budget.payg_enabled))
    return dict(
        provider="vibe",
        plan=plan.plan_name if plan else None,
        used=used,
        payg=payg if plan and budget else None,
        subscription_available=bool(
            plan and budget and budget.initial_budget > 0 and 0 <= used < 0.95 and not payg
        ),
    )


def read(client, state):
    require(state.get("enabled") and not state.get("attempt"), "sign_in_required")
    credential = client.load(binding=state["binding"])
    require(
        credential.binding == state["binding"]
        and credential.fingerprint == state["fingerprint"]
        and credential.successor == state["successor"]
        and credential.expires > time.time() + 30,
        "sign_in_required",
    )
    call = (
        vibe(credential) if credential.binding["provider"] == "vibe" else codex(client, credential)
    )
    return asyncio.run(call)
