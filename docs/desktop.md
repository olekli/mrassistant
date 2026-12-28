# Desktop setup

Use your ordinary desktop account. Get the exact **origin**, **issuer**, **public TLS certificate authority** and its SHA-256 fingerprint from your operator. Confirm the fingerprint independently and check that both names resolve on your machine. The two example names use the reserved `.test` domain. They only work after private DNS or hosts entries are in place.

## Install

Ask your operator which commit the server uses. Build the reader from [the same source revision](build.md#build-from-source). The compiled binary contains the reader and local Python helpers. The machine needs Python 3, tmux and a UTF-8 terminal at runtime. It does not need a database, mail client, SSH keys, Kubernetes or provider installations. Use a recent Rust toolchain compatible with the lockfile. Tests used Rust 1.88.

**Ubuntu Desktop 24.04** with an unlocked login keyring and a working browser

```sh
sudo apt-get install build-essential cmake pkg-config perl python3 tmux dbus-user-session \
  gnome-keyring libsecret-tools xdg-utils ca-certificates
```

Use a normal graphical session with Secret Service. For clipboard integration install `wl-clipboard` on Wayland or `xclip` on X11. The optional NeoMutt reader uses a private generated configuration.

**macOS** with Command Line Tools, an unlocked login Keychain and a working browser

```sh
xcode-select -p
brew install cmake tmux python
```

If the first command fails, install the Command Line Tools with `xcode-select --install`. Choose your usual package manager. Both platforms need Cargo, rustc and their linker. If needed, use [rustup](https://rustup.rs/) and `rustup toolchain install 1.88.0 --profile minimal`. Make sure your interactive shell and any launchers can find the tools. Then run from the source directory

```sh
rustc --version
python3 --version
tmux -V
cargo install --locked --path . --bin mrassistant
mrassistant --version
mrassistant app --help
```

The normal build includes `app`. The older `--features prototype` flag is compatible and optional. For an update, verify the next version and repeat the install command with `--force`. If a different binary runs, check `type -a mrassistant` and your path.

## Trust the endpoint

Both your browser and the app must trust the original issuer and server certificates. Never disable verification. A CA trusted system wide can authorize certificates for other sites too. For a test, prefer a dedicated browser profile and process-specific trust. Use only a verified **public certificate**, never a signing key.

```sh
CA="$HOME/.config/mrassistant/desktop-ca.pem"
openssl x509 -in "$CA" -noout -subject -issuer -fingerprint -sha256
curl --cacert "$CA" -fsS https://assistant.test/.well-known/mrassistant
```

Place the operator-supplied public certificate at that path first. Check the advertised issuer against the one you expected. When an external issuer uses different trust roots, supply the appropriate roots for both endpoints. For a private lab set `SSL_CERT_FILE="$CA"` **on each mrassistant invocation**. This overrides [native certificate discovery](https://docs.rs/rustls-native-certs/latest/rustls_native_certs/). The browser needs separate trust. For a durable launcher use a trusted certificate or install a verified root under your organization's trust policy. See [Firefox certificate authorities](https://support.mozilla.org/en-US/kb/setting-certificate-authorities-firefox) and [macOS certificate trust](https://support.apple.com/guide/keychain-access/change-the-trust-settings-of-a-certificate-kyca11871/mac). On Ubuntu, Firefox may use its own certificate store.

## Sign in

```sh
mrassistant login https://assistant.test
mrassistant auth status
mrassistant app
```

You can also open `mrassistant app`, choose sign-in and enter the origin there. Check the browser address before using the owner password. Approve access only to the intended installation. The redirect completes in the same machine's browser via a short-lived `127.0.0.1` listener. `mrassistant login --no-browser https://assistant.test` prints the URL if the browser did not open. Use it on this device. Keep login URLs out of logs and chat. Close old browser prompts when retrying.

- For another installation, add `--profile testing` to each login, status, app and logout command. A changed origin or owner requires an explicit `login --replace`. Check the installation first. Replacement leaves existing local files on disk.
- With no usable keyring, run `mrassistant app --memory-only https://assistant.test` for a temporary login. Credentials live for the process. Downloaded files remain on disk.
- Use `mrassistant app --standalone` for the connected reader without tmux sessions. It still uses the server. `--neomutt` opts into the alternative email views. Use `--no-mouse` to leave selection to the terminal.
- Use `mrassistant auth status` to see the **login deadline**. The desktop asks you to sign in again after 30 days. The separate **last access expiry** refers to a short-lived token that the app renews automatically. Add `--json` for the non-secret profile binding. The file namespace can differ from the profile name. The app writes binding metadata under `~/.config/mrassistant/gateway` and keeps credentials in the secure store.
- If the app cannot connect to the login service, restore connectivity and retry. A running reader can recover on its next poll. A reader timeout lets an in-progress renewal finish without replaying the operation. If the service may have consumed the credential and the replacement was lost, sign in again.
- End the reader with `:q`. To revoke the stored login, close the reader and run `mrassistant logout`. Check `auth status` afterward. A network failure can require separate revocation by the operator. Local copies and server-side provider sessions have independent lifetimes.

## Optional launchers on macOS

```sh
mrassistant app --install-terminal-launcher
# Alternative, with kitty.app installed locally
mrassistant app --install-launcher
```

The first command creates `~/Applications/mrassistant.command` for Terminal.app. The second builds a private, locally signed `~/Applications/mrassistant.app` from your installed kitty and a generated icon. It needs a functioning graphics backend. Pin the resulting app to the Dock. Choose a stored profile at install time with `--profile testing`. Rerun the launcher installer if the client path, selected profile, bundled terminal, icon or launcher options change. A binary update at the same path normally suffices. Do not redistribute a private copy of kitty.

## File transfers

The interactive app runs the transfer workers while connected. The local base is `~/mrassistant-artifacts/<files>/<context>/files/` where `<files>` is the binding from `auth status --json`. Treat it as sensitive.

| Path or action | Effect |
| --- | --- |
| `uploads/` or `Ctrl-w U` | Stage a file from this computer for the selected context. Check the displayed destination. Regular files placed directly in the folder are also picked up. |
| `mrassistant app --upload-status misc` | Read local receipts for a context. Verify the filename and remote acknowledgement. |
| `attachments/` | Original message attachments requested for download. Collisions use numbered names. |
| `Ctrl-w S` | Inspect the selected session and review an export before publishing it. |

An upload makes bytes available to the installation. Explicit session imports and reviewed exports are separate operations. Removing a local file does not recall an upload. The mirror is not a two-way delete or a complete backup. Back up your desktop separately and read the [starter workflow](reader.md) before using real mail.
