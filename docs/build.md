# Obtain a trusted source tree and images

Build the client from the same revision as the operator. A release consists of source, a versioned `release.json`, its detached `release.json.sig`, the selected OCI archives and a signed inventory. A source build works without logging in to a container registry. It contacts public upstreams to fetch dependencies. A release signed by a test key belongs on test machines.

## Verify a supplied bundle

Obtain the release public key independently and compare its fingerprint with the maintainer. Keep one protected directory per release. Do this before extracting or running source.

```sh
openssl pkey -pubin -in /etc/mrassistant/release.pub -outform DER | sha256sum
openssl pkeyutl -verify -pubin -inkey /etc/mrassistant/release.pub -rawin \
  -in SHA256SUMS -sigfile SHA256SUMS.sig
sha256sum --strict --check SHA256SUMS
```

Run these checks in each supplied directory separately. Stop on a failure. Verify the detached signature on `release.json` the same way. The operator validates it again, including the operator templates, migration history, versions and selected platform. An archive name or a local container tag alone does not establish trust. See [release rehearsal](rehearsal.md) for inventories, artifact generation and independent review.

On a **Mac reader**, only the source directory is needed. Use OpenSSL 3 from Homebrew and the built-in `shasum`. Set `KEY` to the path of the independently obtained release public key. From the directory containing `SHA256SUMS` run

```sh
brew install openssl@3
OPENSSL="$(brew --prefix openssl@3)/bin/openssl"
"$OPENSSL" pkey -pubin -in "$KEY" -outform DER | shasum -a 256
"$OPENSSL" pkeyutl -verify -pubin -inkey "$KEY" -rawin \
  -in SHA256SUMS -sigfile SHA256SUMS.sig
shasum -a 256 -c SHA256SUMS
```

After confirming the fingerprint and **all** verification results, use a fresh directory to extract `mrassistant-0.2.0-rc.1.tar.gz` or clone the verified initial bundle. These are two alternatives. For example, on a machine with Git installed, the second option takes this form

```sh
git clone mrassistant-0.2.0-rc.1.bundle ../mrassistant-review
cd ../mrassistant-review
git rev-parse HEAD
git status --porcelain
```

Compare the commit with `provenance.json`. A clean checkout prints no status entries. The clone points at a local bundle. Keep the release, keys, credentials and installation state outside the checkout.

## Build your own private evaluation

Use a verified source tree on a **trusted Linux builder**. Keep signing keys, application credentials and the eventual site directory outside the checkout. The installer uses Python 3.12 with PyYAML, jsonschema, argon2-cffi and cryptography. Install the packages in [K3s prerequisites](k3s.md) on Ubuntu. Provide a recent BuildKit with an OCI worker. This example starts a short-lived rootful builder with its own local socket. Treat access to that socket as root. Never give it to the application or untrusted code.

The following commands assume a root shell in the source directory. Use a new directory. You can substitute an existing compatible [BuildKit](https://github.com/moby/buildkit/blob/master/README.md) instead of starting one.

```sh
umask 077
BUILDER=/var/lib/mra-build
mkdir -m700 "$BUILDER"
case "$(uname -m)" in
  aarch64) ARCH=arm64; SHA=57def7822b3159b49843bcce41adde80f5622d0f28352acd5779a082b6ab9eb1 ;;
  x86_64) ARCH=amd64; SHA=4c4f173e211d644cc02b04f6af5701d570888edcc28509e2b2835fa1cff49b67 ;;
  *) exit 1 ;;
esac
curl -fsSL --proto '=https' --proto-redir '=https' \
  "https://github.com/moby/buildkit/releases/download/v0.35.2/buildkit-v0.35.2.linux-$ARCH.tar.gz" \
  -o "$BUILDER/buildkit.tar.gz"
printf '%s  %s\n' "$SHA" "$BUILDER/buildkit.tar.gz" | sha256sum -c - &&
  tar -xzf "$BUILDER/buildkit.tar.gz" -C "$BUILDER"
install -m600 examples/k3s/buildkit.toml "$BUILDER/buildkit.toml"
export PATH="$BUILDER/bin:$PATH"
export BUILDKIT_HOST=unix:///run/mra-build/buildkitd.sock
systemd-run --unit=mra-build --setenv=PATH="$PATH" \
  "$BUILDER/bin/buildkitd" --config="$BUILDER/buildkit.toml" \
  --root="$BUILDER/cache" --addr="$BUILDKIT_HOST"
buildctl debug workers
```

Wait for the worker before building. If container DNS fails, point the `[dns]` section in the builder configuration at your reachable resolver and restart that transient unit. The builder is independent of K3s.

From the source root, choose the roles you will need. This builds the seven core and bundled login images. No account is created, message sent, API inference run, image pushed or cluster changed.

```sh
IMAGES=/opt/mrassistant-images/0.2.0-rc.1
python3 -IB deploy/images/build.py --out "$IMAGES"
```

For optional roles, include the flags **before signing**. Selecting a role here only makes it available. All optional integrations begin disabled.

```sh
python3 -IB deploy/images/build.py --out "$IMAGES" \
  --with codex --with vibe --with inference --with embeddings --with fetchmail
```

- A provider adds a session image, a dedicated login-owner image and the shared control image. Read [provider terms and distribution limits](../THIRD_PARTY.md) before choosing either.
- `--identity external` omits the bundled login service and Hydra. Configure an [external issuer](identity.md) before using it.
- `--only ROLE` builds one archive for development. Run the complete build command again to emit an installable manifest.
- The host architecture is the default target. `--arch amd64` or `--arch arm64` selects a Linux target explicitly. Cross-builds use the matching target standard library, a native compiler and a cross-linker. Foreign runtime checks still require an emulator. Prefer native builds.
- BuildKit may reuse layers and the script verifies existing archives against their original input hashes. Use a new output directory for each release. Image pins identify actual outputs. Rebuilding at a later time can produce different digests, including from package repository changes.

The [build input list](../deploy/images/inputs.json) limits files passed to the builder. [Upstream image pins](../deploy/images/upstream.json) and pinned Dockerfile bases, lockfiles, release metadata and the SBOM describe the resulting software. An official build uses a clean Git checkout for a commit ID. A source archive build reports a digest of its inputs.

## Sign the local inventory

On a trusted host, create an Ed25519 key solely for private testing. Never place the private key in the image directory. Keep it separate from operator storage and off the node for long-lived installations. The initial operator key is pinned for subsequent releases.

```sh
umask 077
install -d -m700 /root/mra-test-signing /etc/mrassistant
python3 -IB release/sign.py --new-test-key /root/mra-test-signing/local.pem
python3 -IB release/sign.py /root/mra-test-signing/local.pem "$IMAGES/release.json"
install -m600 /root/mra-test-signing/local.pub /etc/mrassistant/release.pub
openssl pkeyutl -verify -pubin -inkey /etc/mrassistant/release.pub -rawin \
  -in "$IMAGES/release.json" -sigfile "$IMAGES/release.json.sig"
```

If using the transient builder, stop it after the last build with `systemctl stop mra-build.service`. Retain the protected image directory and exact source for upgrades and rollback. On a separate target, copy the verified public key independently and the complete deployment bundle over a trusted channel. Continue with [installation](install.md).
