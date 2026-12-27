# Existing Kubernetes

Use one Linux node in an operator-managed cluster. This release places related Pods on that node, including each context workspace. The operator owns the cluster, ingress, runtime, node firewall, storage classes, DNS, backups and infrastructure availability. The current rehearsal used a preconfigured K3s cluster with unrelated workloads and the existing profile. Verify other distributions in a disposable copy before handling real data.

## Compatibility checklist

- Kubernetes 1.33 or later with native sidecars, restricted Pod Security, validating admission policies, [user namespaces and ID-mapped storage](https://kubernetes.io/docs/concepts/workloads/pods/user-namespaces/). The installer checks Linux 6.3 or later. A kernel version alone is insufficient. Verify the runtime, filesystem, mount behavior and CNI with the probe.
- Choose one ready, schedulable node with a stable private InternalIP. Its name must match `kubernetes.io/hostname`. Check clocks, disk and memory independently. Avoid incompatible taints and automatic sidecar injection.
- Require an IPv4 cluster, working CoreDNS at `kube-dns` and ingress and egress NetworkPolicy enforcement, including on the node. Deny private service access from terminal Pods even when Pods acquire link-local IPv6. The installer checks live listener reachability before first apply. Coordinate bridge and firewall changes with the cluster owner. The [dedicated K3s filter](../examples/k3s/ipv4-only.nft) affects the entire named bridge.
- Supply two `WaitForFirstConsumer` classes using the same provisioner. Use `Retain` for application storage and `Delete` for the disposable test volume. Support read-write-once mounts by colocated workloads. Test a real restore into newly provisioned volumes. Enforce encryption and backups of the node, cluster Secrets and volumes.
- Only a trusted installation administrator should operate this instance. Provide a protected, explicit kubeconfig. The administrator must be able to inspect the node and storage, perform server dry runs, create namespaces and manage application resources including Secrets, NetworkPolicies, RBAC, Pods, port-independent `pods/exec` and PVCs. Sessions additionally use cluster roles, bindings, admission policies, namespace provisioning and operator impersonation of the scoped provisioner during recovery. Use the same identity through maintenance. No reader receives this access.
- Reserve a single installation. Use a cluster where the fixed `mrassistant-state`, `mrassistant-identity`, `mrassistant-gateway`, `mrassistant-sessions`, `mrassistant-auth`, `mra-ws-*` namespaces and corresponding RBAC and admission resources belong exclusively to this instance. Check proposed names in the plan. Unrelated workloads keep their own namespaces, roles and policies.
- Install the operator dependencies in [node prerequisites](k3s.md) plus a compatible `kubectl` on the selected Linux node. **Skip K3s installation and its single-node test.** Prepare [release archives](build.md). This profile does not install a runtime or change the default StorageClass or ingress.

## Record existing addresses

Use the selected kubeconfig throughout. Check the trusted CA, context, endpoint, node, IP families, Pod and Service CIDRs, and planned peers before proceeding.

```sh
CONFIG=/etc/mrassistant/kubeconfig
CONTEXT=private
cluster() { kubectl --kubeconfig "$CONFIG" --context "$CONTEXT" "$@"; }
cluster get nodes -o wide
cluster get storageclass
cluster -n default get endpointslice -l kubernetes.io/service-name=kubernetes -o wide
cluster -n kube-system get service kube-dns
cluster get service --all-namespaces -o wide
cluster get ns kube-system -o jsonpath='{.metadata.uid}'
```

Consult the cluster operator for exact networks. Choose two **unused** static Service addresses within the Service range. Pick the actual private API endpoint from the EndpointSlice and the DNS ClusterIP. Select an ingress source CIDR as narrow as possible, usually a single private IPv4 address with `/32`. This must be the source observed after any proxy or NAT, accessible for the selected frontend only. Use `--peer` again for additional allowed peers.

```sh
umask 077
SITE=/var/lib/mrassistant-operator
IMAGES=/opt/mrassistant-images/0.2.0-rc.1
./deploy/mractl init --dir "$SITE" --profile existing \
  --release "$IMAGES" --release-key /etc/mrassistant/release.pub \
  --kubeconfig "$CONFIG" --context "$CONTEXT" \
  --node mra-existing --address 192.168.10.20 --timezone Etc/UTC \
  --storage-class retained-local --peer 192.168.10.30/32 \
  --api 192.168.10.21 --api-port 6443 --dns 10.43.0.10 \
  --pod-cidr 10.42.0.0/16 --service-cidr 10.43.0.0/16 \
  --gateway-ip 10.43.0.80 --frontend-ip 10.43.0.81 \
  --origin https://assistant.test --issuer https://login.test
```

Review [generated settings](../deploy/examples/existing.yaml). To use your own identity service supply the [external issuer arguments](identity.md) at initialization.

## Use the existing ingress

Follow [install and verify](install.md), with the existing-cluster alternatives for import and probe. Configure a **private TCP passthrough** for the selected names on port 443 to the frontend ClusterIP, `10.43.0.81:443` in this example. Preserve SNI, end-to-end TLS and long-lived WebSockets. The backend is `private-frontend` in `mrassistant-identity`. Leave the gateway Service, API, database, Pods, management endpoints and provider owners unexposed. With a separate issuer, route the issuer name to that issuer instead.

Configure DNS from the desktops and from the verification host to use the private route. Set the idle timeout high enough for a terminal, disable response buffering and do not add a second login prompt. Test attach, idle, detach, reconnect, denial from a non-allowed network and startup after reboot. Record an independent health check of an unrelated Deployment, storage class UID and ingress before and after each rehearsal. Keep this inventory for [removal and recovery](operations.md).
