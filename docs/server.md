# Linux server and separate reader

Use a dedicated Linux node reachable over a trusted private network or VPN. This placement keeps sync running when the reader closes. The Linux or macOS reader needs the application origin and a trusted browser login. It does not need an SSH account, Kubernetes credentials, a VPN managed by the application or a local cluster.

## Prepare the private endpoint

1. Reserve a stable private address for the node and two HTTPS names on port 443. On a disposable LAN use `assistant.test` and `login.test`. Point both names at the server's private address from **each desktop and the server**. Use an internal DNS zone or [persistent host entries](troubleshooting.md). Verify both names again after a reboot. Avoid public DNS, public port forwarding and proxies that terminate TLS.
2. [Prepare a dedicated K3s node](k3s.md) with node name `mra-server`. Add a firewall exception only for your selected private clients on TCP 443 before the drop rule. For example, on a dedicated VPN interface permit `iifname "wg0" ip saddr 192.168.10.40/32 tcp dport 443 return` in the sample input chain. Adapt the address and interface to the observed traffic. Leave the Kubernetes API and all internal services private.
3. [Prepare the release](build.md) on a trusted Linux builder. Verify the transferred artifacts on the node. Choose the [bundled owner login or a compatible issuer](identity.md) before initialization.

## Initialize once

In a protected root Bash shell on the server, from the verified release source, substitute your node IP, names, actual bundle path and time zone.

```sh
umask 077
SITE=/var/lib/mrassistant-operator
IMAGES=/opt/mrassistant-images/0.2.0-rc.1
./deploy/mractl init --dir "$SITE" --profile server \
  --node mra-server --address 192.168.10.20 --timezone Etc/UTC \
  --origin https://assistant.test --issuer https://login.test \
  --release "$IMAGES" --release-key /etc/mrassistant/release.pub
```

Review [server settings](../deploy/examples/server.yaml) and continue with [install and verify](install.md). The generated socket binds only the selected node IP. Check `ss -lntp` on the server. Test a real browser login and a full reader round trip on the allowed network. Check that a device outside that network cannot reach the listener. If a separate gateway handles the private route, see [existing clusters](existing.md).

## Hand off to the desktop owner

Give the owner the application URL, issuer URL, public CA and fingerprint through authenticated channels. Share the password separately. Keep the operator directory on the server. The [desktop guide](desktop.md) covers native credential storage, file transfer and reconnect. Record [backups](operations.md) before adding live data.
