# Install and verify

Start with [local Linux](local-linux.md), [client and server](server.md) or [existing Kubernetes](existing.md). Return here after running `init` once. All operator examples assume Bash on the selected Linux node in the corresponding verified source checkout. If you have restarted your shell, set the same path again.

```sh
umask 077
SITE=/var/lib/mrassistant-operator
mra() { ./deploy/mractl --dir "$SITE" "$@"; }
mra --help
```

Keep the installation directory outside the checkout, mode 0700, with its files readable only by the operator. The default operator location is `~/.config/mrassistant-server` if `--dir` is omitted. Avoid changing location accidentally when switching accounts. This directory contains issuer and database secrets, private CAs, provider and Git configuration when enabled, the public signing key, installation identity, resource receipts and the operator journal. Keep it with the original release files for [recovery](operations.md). Never copy it to a desktop.

## Read-only checks

```sh
cat "$SITE/site.yaml"
mra check
mra images verify
```

Confirm the actual kube-system UID, context, node, time zone, IPs, storage and image roles before writing to the cluster. Compare [example configuration](../deploy/examples/) with the [schema](../deploy/schema/site-v1.json). Choose storage sizes before first apply. The two state and database claims each request `stateGiB`. Add the separate mail, identity and optional workspace storage. Check disk free independently. The nominal claim sizes alone do not ensure free space. Do not edit the binding, journal, plan, signed release or Secret data manually. Use the operator commands for optional services.

The default identity is generated once. Nodes, storage class, cluster, names and trust configuration remain bound. To replace a node or reinstall on another cluster follow [restore](operations.md). If a check fails, resolve the underlying problem or prepare a new, empty site where no resources have yet been created. Staging a second site cannot take over an installed namespace.

## Import the exact images

Choose one command according to the node. First verify the signed manifest and archives. The importer checks the node and images before installation. It pins the digest and a durable local tag for rollback. Application Pods use `imagePullPolicy: Never`. Keep the matching archives available if runtime garbage collection removes an unused image.

```sh
# Dedicated K3s, or an existing single-node K3s cluster
mra images import

# Alternative on an existing containerd 2 node with matching ctr and crictl
mra images import --containerd-socket /run/containerd/containerd.sock
```

The second form checks the local socket and matches a running `kube-system` Pod UID with the selected API. Specify the actual absolute socket path. Repeat image import after staging an optional component, before its first deployment. Do not change tags or use a different local build with the same version.

## Test isolation

First inspect the proposed disposable test without `--execute`. Run one of the following pairs. The probe creates two restricted Pods, network policies and a small temporary volume. It checks user ID mapping, storage writes, absence of service tokens, DNS and reachability before and after network isolation. It creates temporary IPv6 listeners if link-local networking is present. Use `--node-listener PORT` to additionally test a known, initially reachable TCP listener on the selected node.

```sh
# Dedicated node
mra probe
mra probe --execute

# Existing cluster, substituting the name of its disposable storage class
mra probe --probe-class local-path
mra probe --probe-class local-path --execute
```

Confirm successful removal of the temporary namespace and disposable storage. If interrupted, inspect `mra-check-*` resources and check the recorded namespace and identities before cleanup. A failed test blocks installation. Fix the network or storage on the node first. Repeat within 72 hours of installation, initial provider enrollment and recovery, and after changes to the node, cluster, CNI or firewall.

## Plan, apply, verify

```sh
mra plan
```

Read the target, storage, schema change, role changes, external effects and restarts. Review `$SITE/plan.json` privately. Some server checks wait for the namespace and policy objects to exist. Every change uses an installation identity, a reviewed resource set and an operator journal. Type the plan identifier printed by the command, deliberately, in this shell.

```sh
read -r -p 'Reviewed plan identifier > ' PLAN
mra apply --plan "$PLAN"
mra route
```

On interruption, inspect `mra status`. Retry the same reviewed command if compatible. If the tool asks for a fresh plan, investigate the difference and review again. Leave existing claims, Secrets, installation identity and unrelated cluster resources alone. For release changes follow [upgrade](operations.md) instead of `apply`.

### Private route

For an **existing cluster**, use the [operator-provided ingress](existing.md) and skip the systemd step. Otherwise review the two generated units. The socket should bind loopback for local Linux or the single private IP on a server. The service forwards TCP to the selected frontend Service, leaving TLS and WSS intact. Check DNS, firewall and port ownership before enabling it.

```sh
cat "$SITE"/route/*.{socket,service}
name=mrassistant-$(jq -er '.install[0:12]' "$SITE/journal.json")
test -f "$SITE/route/$name.socket"
test -f "$SITE/route/$name.service"
test -x /usr/lib/systemd/systemd-socket-proxyd
install -m644 "$SITE/route/$name.socket" "$SITE/route/$name.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now "$name.socket"
systemctl status "$name.socket" --no-pager
```

### Acceptance

```sh
mra status
mra verify
mra connection
mra plan
```

Expect healthy workloads and schema, a trusted TLS connection, discovery and signing keys, anonymous API denial and a final plan with no changes. The first screen should show a Briefing with `misc`, `invoices` and `orders` available. Test [desktop login](desktop.md), restart the test host, verify the firewall and rerun these checks. Check recovery of the original owner binding. Back up before onboarding [a mailbox](accounts.md). An empty inbox with no configured integrations is a valid starting point.

For later settings, this guide uses **review and apply** to mean `mra check`, `mra images import` with the appropriate runtime if needed, `mra plan`, manual review, `mra apply --plan` with the new identifier and `mra verify`. Reusing the previous plan after a configuration change will fail.
