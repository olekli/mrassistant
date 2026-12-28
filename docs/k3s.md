# A dedicated Linux node

Use this page for local Linux or a new separate server. If this machine already belongs to a cluster, follow [existing Kubernetes](existing.md).

## Inspect the target

The tested nodes ran Ubuntu 24.04 on ARM64 with systemd, Linux 6.8 and native ext4 storage. See [measurements](tested.md) for sizing. Keep at least 4 CPUs, 8 GiB RAM and 60 GiB free disk for a small test installation with local builds. Leave more room for incoming mail, retained workspaces, backup verification and compilers. A local-path claim's nominal size need not be a filesystem quota.

Run the following checks on the selected Linux host.

```sh
uname -rm
ip -4 address
ip -4 route
df -hT /var/lib
timedatectl show -p NTPSynchronized
sudo ss -lntup
sudo systemctl status k3s --no-pager
```

An absent K3s unit is expected. Stop if `/etc/rancher/k3s`, `/var/lib/rancher/k3s` or an existing Kubernetes installation is present. Use a stable private IPv4 address and synchronized clock. The default Pod and Service networks are `10.42.0.0/16` and `10.43.0.0/16`. Check LAN, VPN, Docker and other routes for overlap. If you choose new ranges, update the K3s flags and the matching `mractl init` arguments together.

Use a protected operator shell on the Linux node. The following commands assume a root shell, a verified source checkout and an empty installation directory. Run the desktop later as your ordinary user.

```sh
umask 077
apt-get update
apt-get install --no-install-recommends age ca-certificates curl git iproute2 jq nftables openssh-client openssl python3-argon2 python3-cryptography python3-jsonschema python3-yaml util-linux zstd
```

## Keep the control plane private

Review the [K3s networking requirements](https://docs.k3s.io/installation/requirements#networking). Block incoming cluster ports from other machines, including TCP 6443, 10250, 2379–2380 and UDP 8472. Keep the node, Pods and Services able to communicate internally. Disable public port forwarding. Permit TCP 443 from explicitly selected private clients on a separate server. Keep it closed externally for a local reader.

[private.nft](../examples/k3s/private.nft) illustrates a dedicated-host input chain. Review interface names, add the appropriate private client exception for a remote reader and incorporate it in your persistent host policy before installing K3s. Validate with `nft -c -f FILE`. Check the effective rules with `nft list ruleset` after installation and reboot. Preserve the existing firewall and your management access. The sample only covers application and cluster listener ports.

**Also block link-local IPv6 on the Pod bridge.** A Pod in an IPv4 cluster can still acquire an IPv6 link-local address and reach another local interface. On dedicated K3s machines with the standard `cni0` bridge, include [ipv4-only.nft](../examples/k3s/ipv4-only.nft) before starting workloads. The bridge table drops IPv6 from and to this bridge. It leaves management interfaces alone. Check the [network policy limitations](https://kubernetes.io/docs/concepts/services-networking/network-policies/) for your CNI.

On a dedicated node with no competing firewall manager, an example for persistent startup is below. First inspect the two nft files and edit a copy of `private.nft` for your own client range. Preserve your existing management route. Do not use this sample on a shared cluster.

```sh
install -d -m700 /etc/mrassistant
install -m600 examples/k3s/private.nft /etc/mrassistant/ports.nft
# Review the input chain and allow the selected private clients on a separate server.
"${EDITOR:-vi}" /etc/mrassistant/ports.nft
cat /etc/mrassistant/ports.nft examples/k3s/ipv4-only.nft > /etc/mrassistant/host.nft
nft -c -f /etc/mrassistant/host.nft
install -m644 examples/k3s/mrassistant-firewall.service /etc/systemd/system/
install -d -m755 /etc/systemd/system/k3s.service.d
install -m644 examples/k3s/firewall.conf /etc/systemd/system/k3s.service.d/
systemctl daemon-reload
systemctl start mrassistant-firewall.service
nft list table inet mrassistant_host
nft list table bridge mrassistant_ipv4
```

The drop-in requires the firewall unit at every K3s start. Check both tables after any firewall reload and reboot. Never flush the entire nftables ruleset on an active node. Doing so can disable both your host rules and the cluster's policies. Keep K3s stopped until the intended rules are in force.

## Install the pinned K3s release

The [download helper](../examples/k3s/download.sh) downloads an official installer, one node binary and the matching [image archive](https://docs.k3s.io/installation/airgap) into a new directory. It verifies all three against the pins in the reviewed source. Check [upstream release artifacts](https://github.com/k3s-io/k3s/releases/tag/v1.36.8%2Bk3s1) when changing the version.

```sh
K3S_FILES=/var/tmp/mrassistant-k3s
sh examples/k3s/download.sh "$K3S_FILES"
cat "$K3S_FILES/install.sh"
```

Choose the node name from the placement guide. Replace these examples with the address and interface you just inspected.

```sh
NODE=mra-local
NODE_IP=192.168.10.20
IFACE=enp1s0
ip -4 -o address show dev "$IFACE" scope global
```

Confirm the IP belongs to that interface and port 443 is available. Install into empty paths only.

```sh
(
  set -eu
  test ! -e /etc/rancher/k3s
  test ! -e /var/lib/rancher/k3s
  test ! -e /usr/local/bin/k3s
  install -m755 "$K3S_FILES/k3s" /usr/local/bin/k3s
  install -d -m700 /var/lib/rancher/k3s/agent/images
  install -m600 "$K3S_FILES"/k3s-airgap-images-*.tar.zst /var/lib/rancher/k3s/agent/images/
  INSTALL_K3S_SKIP_DOWNLOAD=true sh "$K3S_FILES/install.sh" server \
    --node-name="$NODE" --node-ip="$NODE_IP" --flannel-iface="$IFACE" \
    --cluster-cidr=10.42.0.0/16 --service-cidr=10.43.0.0/16 --cluster-dns=10.43.0.10 \
    --write-kubeconfig-mode=0600 --secrets-encryption --disable=traefik --disable=servicelb
)
kubectl --kubeconfig=/etc/rancher/k3s/k3s.yaml wait --for=condition=Ready "node/$NODE" --timeout=180s
kubectl --kubeconfig=/etc/rancher/k3s/k3s.yaml -n kube-system get pods
k3s secrets-encrypt status
```

K3s should provide CoreDNS, network policy enforcement and the local-path storage provisioner. Verify `kubectl` points at K3s or install a compatible `kubectl` client. The private frontend uses its own socket. Keep the admin kubeconfig, server token and encryption configuration restricted to the operator. Plan a separate node backup.

An optional preliminary test runs with `bash examples/k3s/check.sh "$NODE"`. It requires `sudo` and a pinned BusyBox image, may contact Docker Hub and deletes its own temporary namespace. On an offline node use the approved K3s mirror digest via `MRA_BUSYBOX_IMAGE` or skip this preliminary test. The installation still requires `mractl probe --execute` with the signed application image.

Return to [installation](install.md) after [preparing the release files](build.md).
