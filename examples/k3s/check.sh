#!/usr/bin/env bash
# Optional preliminary check on a fresh, dedicated K3s node only. See docs/k3s.md.
set -euo pipefail

# Air-gapped nodes can have the verified per-platform manifest in their
# container store without the multi-platform index.
busybox_image=${MRA_BUSYBOX_IMAGE:-docker.io/library/busybox:1.37.0@sha256:5b0da975d434fb4475a57a353c505122dffbe8b066b7414a3a4391e20bc41028}
if ! [[ "$busybox_image" =~ ^docker\.io/(library/busybox|rancher/mirrored-library-busybox)(:[0-9.]+)?@sha256:[0-9a-f]{64}$ ]]; then
    echo "Expected a pinned Docker Hub BusyBox image or its K3s mirror." >&2
    exit 2
fi

cluster() {
    sudo /usr/local/bin/k3s kubectl --kubeconfig=/etc/rancher/k3s/k3s.yaml "$@"
}

node=${1:-mra-local}
if (( $# > 1 )) || [[ ! $node =~ ^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$ ]]; then
    echo "Usage: check.sh [node-name]" >&2
    exit 2
fi
if [[ $(cluster get nodes -o name) != "node/$node" ]]; then
    echo "Expected exactly one node named $node. No test resources created." >&2
    exit 1
fi
cluster wait --for=condition=Ready "node/$node" --timeout=180s
if [[ $(cluster get service kubernetes -n default -o 'jsonpath={.spec.ipFamilies[0]}') != IPv4 ]]; then
    echo "The desktop deployment expects IPv4 services. Check the initial node IP and Service range." >&2
    exit 1
fi
for service in coredns local-path-provisioner; do
    cluster -n kube-system wait --for=create "deployment/$service" --timeout=180s
    cluster -n kube-system rollout status "deployment/$service" --timeout=180s
done
for resource in validatingadmissionpolicies validatingadmissionpolicybindings; do
    cluster get --raw "/apis/admissionregistration.k8s.io/v1/$resource" >/dev/null
done
if [[ $(cluster get storageclass local-path -o jsonpath='{.reclaimPolicy}') != Delete ]]; then
    echo "The probe needs the disposable local-path class with automatic cleanup." >&2
    exit 1
fi

namespace=$(cluster create -f - -o jsonpath='{.metadata.name}' <<'YAML'
apiVersion: v1
kind: Namespace
metadata:
  generateName: mra-check-
  labels:
    pod-security.kubernetes.io/enforce: restricted
YAML
)
echo "Checking $namespace"
probe() { cluster -n "$namespace" "$@"; }
cleanup() {
    if (( $? != 0 )); then
        probe get pods,pvc,events || true
    fi
    cluster delete namespace "$namespace" --wait=false
}
trap cleanup EXIT
probe wait --for=create serviceaccount/default --timeout=45s
probe create -f - <<'YAML'
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: work
spec:
  storageClassName: local-path
  accessModes: [ReadWriteOnce]
  resources:
    requests:
      storage: 16Mi
YAML

# Test the UID mapping, local disk and tmpfs used by a provider Pod.
for name in server peer; do
    volume='emptyDir: {}'
    if [[ $name == server ]]; then volume='persistentVolumeClaim: {claimName: work}'; fi
    probe create -f - <<YAML
apiVersion: v1
kind: Pod
metadata:
  name: $name
  labels: {role: $name}
spec:
  hostUsers: false
  automountServiceAccountToken: false
  restartPolicy: Never
  terminationGracePeriodSeconds: 1
  securityContext:
    runAsNonRoot: true
    runAsUser: 1004
    runAsGroup: 1004
    fsGroup: 1004
    seccompProfile: {type: RuntimeDefault}
  volumes:
    - name: work
      $volume
    - name: tmp
      emptyDir: {medium: Memory, sizeLimit: 4Mi}
  containers:
    - name: check
      image: $busybox_image
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities: {drop: [ALL]}
      volumeMounts:
        - {name: work, mountPath: /work}
        - {name: tmp, mountPath: /tmp}
      command: [sh, -ec]
      args:
        - |
          read -r inside outside count </proc/self/uid_map
          test "\$outside" -gt 0
          echo $name >/tmp/marker
          cp /tmp/marker /work/index.html
          exec httpd -f -p 8080 -h /work
      readinessProbe:
        tcpSocket: {port: 8080}
        periodSeconds: 2
YAML
done
probe wait --for=condition=Ready pod/server pod/peer --timeout=180s
probe exec peer -- nslookup kubernetes.default.svc.cluster.local.
ip=$(probe get pod server -o jsonpath='{.status.podIP}')

# Test both sides of the policy change. An exec error must fail the check.
expect_access() {
    local result
    for attempt in {1..15}; do
        result=$(probe exec peer -- sh -c 'wget -T 2 -qO- "$1" || echo blocked' sh "http://$ip:8080/")
        if [[ $result == "$1" ]]; then return 0; fi
        sleep 1
    done
    echo "Expected $1 from the peer, got $result." >&2
    return 1
}
expect_access server
probe create -f - <<'YAML'
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: isolate-peer
spec:
  podSelector:
    matchLabels: {role: peer}
  policyTypes: [Egress]
YAML
expect_access blocked
probe wait --for=condition=Ready pod/server pod/peer --timeout=10s
sleep 1
expect_access blocked
probe delete networkpolicy isolate-peer
expect_access server
echo "Local K3s checks passed."
