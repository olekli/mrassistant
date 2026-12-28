# Contributing to mrassistant

Keep changes generic and reproducible outside your installation. Use synthetic mailboxes, example domains, fake model responses and dedicated test accounts. Keep installation files, keys, tickets, personal context names, email, transcripts, logs and archives out of Git. Read the [security policy](SECURITY.md) before reporting a suspected exposure.

## Set up an isolated Linux test worker

Use a clean checkout and a private home with no existing profiles, cluster or cloud credentials. Run tests as an unprivileged user. Use a disposable worker for any test requiring Docker. Access to the Docker socket is privileged. Review contributions before giving them that access.

Install Rust 1.88 with rustfmt and Clippy, Python 3.12 with venv support, a C/C++ toolchain, CMake, curl, Git, make, OpenSSL, pkg-config and Perl. On Ubuntu add `tmux notmuch neomutt poppler-utils libsecret-tools` for integration tests. Use a current Docker engine with access to public images. The fast test for the optional decoder also needs its precompiled WebAssembly runtime. Prepare all tools once.

```sh
umask 077
WORK=$(mktemp -d)
python3.12 -m venv "$WORK/venv"
. "$WORK/venv/bin/activate"
python -m pip install --require-hashes -r tests/requirements.txt
export CARGO_TARGET_DIR="$WORK/target"
export MRA_TEST_TOOLS="$WORK/tools"
./tests/tools.sh "$MRA_TEST_TOOLS"
cargo fetch --locked
cargo fetch --locked --manifest-path inference-broker/Cargo.toml
```

Use a directory with enough free space for both Cargo trees, tools and temporary test data. If `/tmp` is small or mounted `noexec`, point `TMPDIR` at a private, executable directory with adequate space first. The tool fetcher verifies the archived Linux test programs and installs the decoder. Never give these tools cluster credentials. They exercise an isolated loopback Kubernetes API.

## Run checks

```sh
./tests/check.sh fast
./tests/check.sh integration
./tests/check.sh cluster
```

- **Fast** checks the guides, examples, renderers, maintenance, release inputs and Rust feature sets, including the broker. It also exercises the Python services, fake transports, worker, offline sessions and desktop components.
- **Integration** uses a disposable PostgreSQL container, a real terminal and isolated gateway, broker, mail, calendar and session fixtures. A separate disconnected container tests Secret Service. For a previous-version migration set `MRA_OLD_SERVER` and `MRA_OLD_BASE` to a trusted prior state executable and its deployment base on this worker. The default checks a same-version rerun.
- **Cluster** creates private temporary API servers for object validation, admission and RBAC tests. It cannot replace a live node probe for networking, storage or kernel behavior.
- **Full** runs all three groups with `./tests/check.sh full`. Run it on a clean worker for every release. Then follow the [operator and desktop rehearsal](docs/rehearsal.md).

For a signed local build with both native provider images, run the following separately on the matching Linux architecture. Set `IMAGES` and `KEY` to the protected release directory and independently verified public signing key.

```sh
MRA_TEST_IMAGES="$IMAGES" MRA_TEST_KEY="$KEY" ./tests/check.sh images
```

This uses temporary Docker tags and runs the provider programs with synthetic credentials and networking disabled. Keep everything under `tests/` out of deployed images. Never pass an actual provider credential to a test.

## Update the reader guides

Start with the [documentation index](docs/README.md). Check the examples in the built-in reader with the default keys. Keep the walkthrough and [shortcut reference](docs/shortcuts.md) consistent with `?` in each view.

Use an isolated test account and synthetic fixtures for screenshots. The current images show the packaged reader in a true-color terminal, 102–120 columns wide, with simulated mail, tasks, calendar and draft data. Capture only the terminal contents. Leave login prompts, credentials, personal mail and machine details out of the picture. Check the full-size PNG and its metadata, write descriptive alt text and link it with a relative path. After review, update the matching SHA-256 entry in [the release check](release/check.py). Run the guide and release checks below and `python3 -IB tests/install/release_check.py`.

## Review a change

- Include a focused regression test. Keep state migrations contiguous, immutable after release and compatible with the [recovery path](docs/operations.md). Update [image inputs](deploy/images/inputs.json) if a runtime file changes location.
- Update the matching guides, examples and [release notes](CHANGELOG.md). Check `python3 -IB release/check.py` and run `python3 -IB release/examples.py`. Keep interactive desktop work separate from the operator, and gate all new external effects.
- State the placement, architecture and tests you ran and identify gaps. Include only sanitized results. For a release, rebuild changed artifacts and review the exact signed checksums again.
