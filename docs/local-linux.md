# Local Linux

This placement runs the same Kubernetes services as the separate server. The reader runs under your normal Linux account. You get a local inbox and a full set of context boundaries. Background work pauses when the machine sleeps or powers off.

## Before installation

1. Choose a workstation with a stable private IPv4 address, native disk and a working Secret Service in your desktop session. Leave system port 443 on loopback unused. Read the [limits and test results](tested.md).
2. In your private resolver or in `/etc/hosts` on this machine only, set `127.0.0.1 assistant.test login.test`. Keep a single mapping for each test name. Confirm `getent ahostsv4 assistant.test` and `getent ahostsv4 login.test` return loopback, including after a reboot. If the hosts file is generated, [make the mapping persistent](troubleshooting.md). Keep these names out of remote proxies.
3. [Prepare dedicated K3s](k3s.md) using node name `mra-local`. Add the firewall before starting the cluster. [Build and sign the server images](build.md#build-from-source).

## Initialize once

From the exact source tree, in a root Bash shell on this node, use the paths you chose. Substitute the node's actual InternalIP from `kubectl get nodes -o wide`, the directory containing `release.json` and your IANA time zone.

```sh
umask 077
SITE=/var/lib/mrassistant-operator
IMAGES=/opt/mrassistant-images/0.2.0-rc.1
./deploy/mractl init --dir "$SITE" --profile local \
  --node mra-local --address 192.168.10.20 --timezone Etc/UTC \
  --release "$IMAGES" --release-key /etc/mrassistant/release.pub
```

The operator prompts for one owner password. Compare [example settings](../deploy/examples/local.yaml). Follow [install and verify](install.md) including the local systemd socket step. The socket must listen on `127.0.0.1:443`. Only the operator's administrative commands run as root. Log in using your normal desktop account.

## Routine checks

After a suspend, confirm that networking and time synchronization recovered. Open the reader and check the last successful sync in the footer. If the machine slept past a token lifetime, use the [login and reconnect instructions](desktop.md). The mail worker catches up on the next successful poll. After a kernel, CNI or firewall change, repeat the [network probe](install.md) before resuming sensitive work.

Use [backup and recovery](operations.md) even on a laptop. A lost disk can take the mail index, provider history, Git keys, credentials and recovery material with it. Keep a verified encrypted backup on a different device and its decryption key separately.
