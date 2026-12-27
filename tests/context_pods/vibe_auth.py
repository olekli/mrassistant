"""Vibe 3.2.7 file-backed OIDC renewal in disposable Linux containers.

Only the HTTP transport and the identity provider are synthetic. Use the real
Vibe login service, validation, file locking, rotation and storage in separate
processes. This does not sign in to a Mistral account or start a model.
"""

import asyncio
import contextlib
import multiprocessing
import os
import signal
import tempfile
import time
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

if (
    __name__ != "__main__"
    or not __debug__
    or os.environ.get("MRA_DISPOSABLE_PROBE") != "yes"
    or os.environ.get("HOME") != "/home/node"
    or os.getcwd() != "/work"
    or os.geteuid() == 0
):
    raise SystemExit("Run this only in the disposable cluster.py fixture.")

ISSUER = "https://issuer.example.invalid"
CLIENT = "fixture"
SUBJECT = "synthetic-user"


def mock_issuer(state, key):
    import httpx2
    from joserfc import jwt

    def handle(request):
        path = request.url.path
        assert str(request.url) == ISSUER + path
        if path == "/.well-known/openid-configuration":
            return httpx2.Response(
                200,
                json={
                    "issuer": ISSUER,
                    "authorization_endpoint": ISSUER + "/authorize",
                    "token_endpoint": ISSUER + "/token",
                    "jwks_uri": ISSUER + "/keys",
                },
            )
        if path == "/keys":
            return httpx2.Response(200, json={"keys": [key.as_dict(private=False)]})
        assert request.method == "POST" and path == "/token"
        form = parse_qs(request.content.decode())
        assert form["grant_type"] == ["refresh_token"]
        label, generation = form["refresh_token"][0].split("-")
        assert label in ("alpha", "beta") and generation in ("0", "1")
        # A spent credential always returns invalid_grant, even across processes.
        try:
            (state / f"spent-{label}-{generation}").touch(exist_ok=False)
        except FileExistsError:
            (state / "rejected").touch(exist_ok=False)
            return httpx2.Response(400, json={"error": "invalid_grant"})
        now = int(time.time())
        token = jwt.encode(
            {"alg": "RS256", "kid": "test"},
            {"sub": SUBJECT, "iss": ISSUER, "aud": CLIENT, "iat": now, "exp": now + 3600},
            key,
        )
        successor = f"{label}-{int(generation)+1}"
        return httpx2.Response(
            200,
            json={
                "token_type": "Bearer",
                "id_token": token,
                "expires_in": 3600,
                "access_token": "access-" + successor,
                "refresh_token": successor,
            },
        )

    return httpx2.MockTransport(handle)


def client(home, label, action, key, barrier=None):
    signal.alarm(25)
    with tempfile.TemporaryDirectory(dir="/tmp") as runtime:
        os.environ["XDG_RUNTIME_DIR"] = runtime
        exercise_client(home, label, action, key, barrier)


def exercise_client(home, label, action, key, barrier):
    os.environ.update(
        VIBE_HOME=str(home),
        VIBE_TOKEN_STORE="file",
        VIBE_ENABLE_TELEMETRY="false",
        VIBE_CLI_OIDC_ENABLED="1",
    )
    from vibe.setup.auth import _oidc_client
    from vibe.setup.auth._oidc_config import OidcConfig, OidcError
    from vibe.setup.auth._oidc_credentials import (
        OidcCredentialStore,
        OidcStorageError,
        OidcTokens,
    )
    from vibe.setup.auth._oidc_service import OidcService

    config = OidcConfig(ISSUER, CLIENT, "https://api.example.invalid", "http://127.0.0.1/")
    store = OidcCredentialStore()
    service = OidcService(_oidc_client.OidcClient(config), store)

    async def exercise():
        if action == "seed":
            await store.save(
                OidcTokens(
                    issuer=ISSUER,
                    client_id=CLIENT,
                    audience=config.audience,
                    subject=SUBJECT,
                    session_id=label,
                    access_token="expired",
                    refresh_token=label + "-0",
                    id_token="expired",
                    expires_at=1,
                    id_token_expires_at=1,
                )
            )
            assert (home / "oidc_tokens.json").stat().st_mode & 0o077 == 0
            return
        if barrier:
            # Both processes have loaded the same generation before either can
            # attempt the actual Vibe file lock. Do not replace its lock code.
            acquire = store.refresh_lock

            @contextlib.asynccontextmanager
            async def synchronized():
                barrier.wait(timeout=12)
                async with acquire():
                    yield

            store.refresh_lock = synchronized
        if action == "restart":
            # A fresh process must load the previous rotation without calling
            # the provider, then join a second race using a forced refresh.
            previous = await service.access_tokens(require_fresh_id_token=True)
            assert previous.access_token.get_secret_value() == "access-" + label + "-1"
        try:
            tokens = await service.access_tokens(
                force_refresh=action == "restart", require_fresh_id_token=True
            )
        except OidcError as exc:
            if str(exc) != "OIDC re-login required: refresh token rejected":
                raise
            raise SystemExit(2)
        except OidcStorageError:
            if action != "read-only":
                raise
            raise SystemExit(3)
        assert tokens.session_id == label
        generation = 2 if action == "restart" else 1
        assert tokens.access_token.get_secret_value() == f"access-{label}-{generation}"
        assert tokens.id_token_expires_at > time.time()

    with patch.object(
        _oidc_client, "build_proxy_aware_transport", return_value=mock_issuer(home.parent, key)
    ):
        asyncio.run(exercise())


def run(signing_key, action, *stores, barrier=None):
    ctx = multiprocessing.get_context("fork")
    if barrier is None and action in ("race", "restart"):
        barrier = ctx.Barrier(len(stores))
    children = [
        ctx.Process(target=client, args=(home, label, action, signing_key, barrier))
        for home, label in stores
    ]
    for child in children:
        child.start()
    for child in children:
        child.join()
    return sorted(child.exitcode for child in children)


def scenario(mode, signing_key):
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        state = Path(name)
        left = (state / "a", "alpha")
        right = (
            left if mode == "shared" else (state / "b", "beta" if mode == "separate" else "alpha")
        )
        stores = {left, right} if mode != "read-only" else {left}
        for home, _ in stores:
            home.mkdir(mode=0o700)
        assert run(signing_key, "seed", *stores) == [0] * len(stores)
        if mode == "read-only":
            left[0].chmod(0o500)
            try:
                assert run(signing_key, "read-only", left) == [3]
            finally:
                left[0].chmod(0o700)
            assert (state / "spent-alpha-0").exists()
            assert run(signing_key, "retry", left) == [2]
            print("Read-only login lost the rotated credential. Retry was rejected.")
            return
        results = run(signing_key, "race", left, right)
        assert (state / "spent-alpha-0").is_file()
        if mode == "copied":
            assert results == [0, 2] and (state / "rejected").is_file()
            print("Copied sign-in, two requests, one rejected.")
            return
        assert results == [0, 0] and not (state / "rejected").exists()
        assert len(list(state.glob("spent-*"))) == len(stores)
        assert run(signing_key, "restart", left, right) == [0, 0]
        assert not (state / "rejected").exists()
        assert len(list(state.glob("spent-*"))) == 2 * len(stores)
        count = "one request" if mode == "shared" else "two requests"
        print(
            f"Two processes with {mode} storage made {count} per round. "
            "Restart and forced renewal passed."
        )


def wait_for(path, timeout):
    deadline = time.monotonic() + timeout
    while not path.is_file():
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Missing test marker {path.name}")
        time.sleep(0.05)


def shared_volume(signing_key, peer):
    """Run alpha and beta concurrently with the same fresh /fixture volume."""
    assert peer in ("alpha", "beta")
    other = "alpha" if peer == "beta" else "beta"
    state = Path("/fixture/mra-vibe-auth-test")
    shared = (state / "shared", "alpha")

    def synchronize(stage, timeout=30):
        (state / f"{stage}-{peer}").touch(exist_ok=False)
        wait_for(state / f"{stage}-{other}", timeout)

    if peer == "alpha":
        state.mkdir(mode=0o700)
        shared[0].mkdir(mode=0o700)
        assert run(signing_key, "seed", shared) == [0]
        (state / "seeded").touch(exist_ok=False)
    wait_for(state / "seeded", 30)
    assert state.stat().st_uid == os.geteuid()
    synchronize("started")
    for generation, stage in enumerate(("race", "restart")):
        # A file barrier works across pod IPC namespaces. The actual OIDC lock
        # and peer refresh logic are still supplied by the installed Vibe.
        class Barrier:
            def wait(self, timeout):
                synchronize("loaded-" + stage, timeout)

        assert run(signing_key, stage, shared, barrier=Barrier()) == [0]
        synchronize("done-" + stage)
        assert not (state / "rejected").exists()
        assert (state / f"spent-alpha-{generation}").is_file()
        assert len(list(state.glob("spent-*"))) == generation + 1
        print(peer, stage, "shared directory, two clients, one renewal.")


def main():
    from joserfc.jwk import RSAKey

    signing_key = RSAKey.generate_key(2048, parameters={"kid": "test"})
    if "MRA_VIBE_AUTH_PEER" in os.environ:
        shared_volume(signing_key, os.environ["MRA_VIBE_AUTH_PEER"])
        return
    for case in ("shared", "copied", "separate", "read-only"):
        scenario(case, signing_key)


main()
