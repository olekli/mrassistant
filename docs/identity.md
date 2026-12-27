# Owner login

Each installation binds exactly one owner UUID to its gateway. Logging in gives a desktop access to that owner's reader, files, sessions and approvals. Do not share that credential. A provider login for Codex or Vibe has a different purpose and never signs the owner into the desktop.

## Bundled login

Use the default `init` command in the placement guide. Choose two separate, private, lowercase HTTPS hostnames on port 443. `init` generates the owner UUID, an Argon2id password verifier, database credentials and trust material. Use the hidden password prompt and store the password in a password manager. For unattended test setup, `--password-file` takes an owned regular file with mode 0600 containing one printable password of 16 to 256 characters. Protect any copies separately.

The frontend serves the application origin and login site. Hydra and the login application run beside each other with the admin endpoint restricted to loopback. The login application checks the challenge with Hydra, verifies the client, scopes, audience and callback, then asks for the password and explicit consent. Denying consent ends that attempt. See the [Hydra login and consent flow](https://www.ory.com/docs/oauth2-oidc/custom-login-consent/flow) and [the implementation](../deploy/identity/server.py).

The reader uses a short-lived loopback listener on the computer that started login. The authorization code is bound to the S256 proof key. An access token lives for 595 seconds. A refresh grant can live for up to 720 hours per issuance. The normal reader stores its credential through Linux Secret Service or macOS Keychain. `--memory-only` provides an alternative for one invocation. See [desktop setup](desktop.md).

### Trust and renewal

- With generated TLS, distribute only `$SITE/tls/browser-ca/ca.pem` and verify the SHA-256 fingerprint independently. Keep the CA signing keys with the operator. Leaf certificates are generated for 180 days. Plan rotation well before expiry.
- For existing certificates add `--tls-dir /secure/desktop-tls` to `init`. The directory needs `ca.pem`, `origin/server.pem` and `origin/server.key`. The bundled profile also needs `issuer/server.pem` and `issuer/server.key`. Each certificate file contains the leaf first followed by required intermediates. Use unencrypted server keys in protected files under a private directory. Use exact DNS subject alternative names. The operator checks key agreement, dates, names and the configured chains using OpenSSL 3.
- Use `mra connection` to review the intended origin, issuer and desktop trust. Verify DNS and certificates on the actual desktop as well as on the operator host. If either endpoint changes unexpectedly, stop and investigate before using `login --replace`.
- Follow [rotation and recovery](operations.md). A password change alone does not revoke previous grants. If a reader is lost, stop the gateway, revoke the owner's desktop grants at the issuer and confirm the old session no longer has access. Protect or wipe the lost device separately. It may have local files.

## Existing Hydra installation

An identity administrator must provide a production-mode compatible Hydra, an integrated login and consent application and a verified subject UUID for the owner. Never infer the UUID from an email address. Grant the desktop client to this subject alone. Use a disposable issuer for rehearsal. Test unrelated clients before and after registration on a shared installation.

| Required | Contract |
| --- | --- |
| Client | `mrassistant-desktop`, public native client, no secret, public subject, code and refresh grants |
| Callback | Register `http://127.0.0.1:48921/mrassistant/callback`. Allow the same loopback IP and exact path with a dynamically selected unprivileged port. Require PKCE S256. |
| Scope and audience | Request `user offline_access`. Grant only the `mrassistant` audience. The login application should show the purpose and the account before consent. |
| JWT | Use signed RS256 access tokens with a key ID, exact issuer, pinned `sub`, `client_id`, single `aud`, `iat` and `exp`. Include `user` in `scope` or `scp`. Only `offline_access` may accompany it. Maximum lifetime 600 seconds. Use the [registration helper's lifetimes](../examples/gateway/register_hydra.py). |
| Endpoint | One HTTPS origin without a path. Make discovery, `/.well-known/jwks.json`, `/oauth2/auth`, `/oauth2/token` and revocation available privately. Keep admin routes inaccessible from the desktop and application network. |

Run these commands **on the identity operator's machine**, with the correct Hydra admin endpoint reachable only over a private loopback connection. The first is a read-only comparison. Exit status 2 reports missing or different settings.

```sh
python3 -IB examples/gateway/register_hydra.py --admin-port 4445
# Only for a missing client after checking the target issuer
python3 -IB examples/gateway/register_hydra.py --admin-port 4445 --apply
python3 -IB examples/gateway/register_hydra.py --admin-port 4445
```

An existing registration with different settings needs separate review. `--apply --repair` replaces the client configuration. Back it up first and coordinate with every user of this registration. The issuer administrator owns key rotation, access revocation, provider uptime and backup.

For the application operator, build the selected images with `--identity external`. Use the TLS directory described above with a separate `issuer-ca.pem` containing trusted roots for the issuer. Omit the issuer server certificate and private key. Add these arguments to the chosen `mractl init` command, **replacing** its origin and issuer arguments. Set `OWNER_UUID` from the identity administrator. No local login password is required.

```sh
--origin https://assistant.test --issuer https://login.test \
--external-owner "$OWNER_UUID" --issuer-ip 192.168.10.31 \
--tls-dir /secure/desktop-tls
```

Use the address the selected cluster can actually reach for that issuer. The issuer IP is pinned in the application policy. Check the existing DNS, private route, trust on both hosts and grant configuration before onboarding users. Complete [installation](install.md), then exercise denial, consent, login, refresh, a second reader process and logout. Try a different subject on the disposable issuer and verify access is denied. An issuer outage must prevent new logins. Never switch to a different owner or issuer to recover an outage.
