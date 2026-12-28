# Release rehearsal

Use clean machines, empty installation directories and disposable credentials. A reviewer should start with the supplied artifacts, verification key fingerprint and public instructions alone. Keep the private operator machine and the desktop accounts separate. Do not copy real operator directories, account credentials or archives into any test.

## Independent reviewer

1. Confirm the trusted key and release identifier independently. Follow [bundle verification](build.md#verify-a-supplied-bundle) before extracting source. Verify the source and selected platform directories separately. Inspect the extracted code before building or granting privileges. Use a fresh, **unprivileged** home without access to any cluster, existing desktop profile, private registry or SSH key for the reader build.
2. Run the default Cargo installation in [desktop setup](desktop.md). Confirm `mrassistant --version`, `mrassistant app --help` and issuer trust. Keep the verified operator checkout separate. Run [contributor checks](../CONTRIBUTING.md) on an isolated worker.
3. Rehearse [local Linux](local-linux.md), [client/server](server.md) and [existing Kubernetes](existing.md) in separate, disposable installations. Review actual address ranges and firewall rules. Include a second client on each remote placement. Collect only timings, versions, aggregate counts and expected and actual decisions.
4. Verify the [operator](install.md) and two consecutive plans. An unchanged installation should have no changes. Record the private route, service and storage bindings. On an existing cluster record unrelated object UIDs privately for comparison. Prove that the installation works with application image pulls blocked.
5. Sign in, refuse consent, retry, edit `misc` with `$EDITOR`, sign out, sign in again and check after reboot. Test a normal, recoverable sleep and wake on a workstation with console access. Confirm the origin and server clock after wake. Do not run low-level power-management tests on remote guests without console access.
6. Connect only a [synthetic mailbox](sample-inbox.md). Include read, unread, old, duplicate, self-addressed and threaded examples. Compare preview counts against the fixture, interrupt a pull, retry, stage decisions and apply. Verify a review and task deadline across restart. Count every flag write, model call and accepted message at independent test endpoints. With those features off the counts must stay zero.
7. For [optional services](sessions.md) use the disconnected provider checks and synthetic mail and model fixtures. Rehearse both provider choices, hold, takeover, restricted contexts, a second context, wrong-context denial, file upload, reviewed export and private Git if included. The [test harnesses](../tests/install) include scripts for the reserved `assistant.test` and `login.test` names. Use their synthetic owner, never a real owner. The [temporary test images](../tests/install/fixture_build.py) have a separate name and must stay outside the release.
8. Exercise [backup and recovery](operations.md) with a deliberately interrupted upgrade, damaged copy, wrong key and separate recovery node. Fence the original. Check database and file receipts, context separation and pending external outcomes before enabling any service again. Remove the test workload using the documented uninstall. Compare retained volumes and unrelated resources.
9. Record missing steps, failures, workarounds and the exact revisions tested. [Report security issues privately](../SECURITY.md). Before an official release, an independent human reviewer must reproduce the installation and review the release.

### Repeatable desktop and interruption checks

Only use these on a disposable installation with the reserved test names. On a regular desktop account with an unlocked credential store set `READER` to the installed executable, `CA` to the verified public lab CA and `PASSWORD` to a private 0600 file holding the **synthetic owner password**. Create a separate test profile. The tests do not need an operator credential. Run the first group with an empty inbox.

```sh
python3 -IB tests/install/desktop.py "$READER" "$CA" "$PASSWORD" --profile lab --negative
python3 -IB tests/install/reader.py "$READER" "$CA" "$PASSWORD" --profile lab --keep
# After a reboot, on the same desktop account
python3 -IB tests/install/reader.py "$READER" "$CA" "$PASSWORD" --profile lab --expect-saved
```

The second command edits the synthetic fallback description through the reader. The third command insists on the existing vault binding and the saved value. For a graphical login test, use `tests/install/browser.py` with the same three paths and profile. It uses Selenium, Firefox, geckodriver and NSS `certutil` with a disposable trust database. The default driver is `/snap/bin/geckodriver` on Ubuntu. Set `MRA_TEST_FIREFOX` and `MRA_TEST_GECKODRIVER` to the verified programs' full paths on other systems.

To automate step 5 of the [sample inbox](sample-inbox.md) instead of reviewing it manually, run the first command once. It waits up to two minutes for the initial scan, checks all six rows and the empty task list, then drives the reader through staging, cancellation and confirmation. It creates one task on the disposable installation. The second command checks persistence without making a decision. Add `--populated` to `reader.py` for a reader that now opens in Triage.

```sh
python3 -IB tests/install/triage.py "$READER" "$CA" "$PASSWORD" --profile lab --review-sample
python3 -IB tests/install/triage.py "$READER" "$CA" "$PASSWORD" --profile lab
```

For fault injection on an **empty disposable cluster**, review the initial `mra plan`. Select an exact resource from the plan's `changes` map. Set `MRA_DISPOSABLE_CLUSTER` to the verified kube-system namespace UID and `MRA_INTERRUPT_AFTER` to that planned identity. The following test really applies the plan until the selected mutation, then exits before recording its acknowledgement. Confirm the expected interruption before resuming the same reviewed plan through `mra apply`. Check each resulting UID and volume binding, then request an empty plan.

```sh
MRA_DISPOSABLE_CLUSTER="$CLUSTER_UID" MRA_INTERRUPT_AFTER="$RESOURCE" \
  python3 -IB tests/install/interrupt.py --dir "$SITE" apply --plan "$PLAN"
```

## Assemble a release candidate

Start from an audited, clean Git checkout. Review its history and all author and committer fields. Keep all tools, Cargo caches and output outside the checkout. Use the clean [test prerequisites](../CONTRIBUTING.md) and [build instructions](build.md). Fetch both Cargo locks into an empty `CARGO_HOME` using Cargo 1.88 before running the offline inventory. Check the metadata and the upstream terms in [third-party components](../THIRD_PARTY.md).

Use [Syft 1.58.0](https://github.com/anchore/syft/releases/tag/v1.58.0) on Linux for source and all-layer SPDX documents. Install in a new private directory on the trusted builder.

```sh
umask 077
TOOLS=$(mktemp -d)
case "$(uname -m)" in
  aarch64) ARCH=arm64; SHA=3d9c44f7ce58599d3bd81461dfec1db79d0df5590485376831b079896448b1e2 ;;
  x86_64) ARCH=amd64; SHA=8bf6b1b9f1cd0b9eaca595f8f4b45f5d2815850a5b0f78d31fac0023772d24e8 ;;
  *) exit 1 ;;
esac
curl -fsSL --proto '=https' --proto-redir '=https' \
  "https://github.com/anchore/syft/releases/download/v1.58.0/syft_1.58.0_linux_$ARCH.tar.gz" \
  -o "$TOOLS/syft.tgz"
printf '%s  %s\n' "$SHA" "$TOOLS/syft.tgz" | sha256sum --strict -c - &&
  tar -xzf "$TOOLS/syft.tgz" -C "$TOOLS" syft
export PATH="$TOOLS:$PATH"
```

Set `OUT` to a new protected directory outside the checkout. Set `IMAGES` to the complete image set built from this commit and signed as in [build](build.md). `KEY` names its trusted public key. Select `PLATFORM` to match the actual artifacts. Omit `--initial-bundle` for a normal checkout. That flag is reserved for an initial Git export with a single reviewed root commit on `main` and no remotes.

```sh
python3 -IB release/check.py --git
python3 -IB release/artifacts.py source --out "$OUT/source"
python3 -IB release/artifacts.py images --input "$IMAGES" --key "$KEY" --out "$OUT/$PLATFORM"
```

Repeat image assembly per platform. Check the revision, build tools, input inventory, SPDX documents, each image layer and executable, and source archive and file list for unexpected content, including contact details, real accounts, local paths and embedded credentials. Review failed checks manually. The archive is derived from Git. The scanner can add creation timestamps and document identifiers. A rerun needs new signatures.

For a **local rehearsal only**, sign the reviewed checksum files with the independent local test key. Keep private keys off the build worker for an official release.

```sh
python3 -IB release/sign.py "$PRIVATE_KEY" "$OUT/source/SHA256SUMS" "$OUT/$PLATFORM/SHA256SUMS"
python3 -IB release/artifacts.py verify --key "$KEY" --input "$OUT/source"
python3 -IB release/artifacts.py verify --key "$KEY" --input "$OUT/$PLATFORM"
```

Use OpenSSL and the checksum utility from [bundle verification](build.md#verify-a-supplied-bundle) first on a new machine. The helper also rejects unlisted files. Verify and sign every platform directory independently. Keep the key and reports outside those directories.

## Decision record

Record the source commit and tree, version, reviewer, key fingerprint, exact artifact hashes, architecture, tool versions, storage and network assumptions, test results and exclusions. Stop for unresolved credentials, rights, privacy, authorization, mail safety, recovery or platform gaps. Require a maintainer decision for changes to supported targets, an agreed private reporting channel, final release signing and distribution. Publish only reviewed, authorized artifacts. Repeat verification with anonymous downloads after publication. Keep the original artifacts for incident response. If necessary withdraw a version and issue a new one.
