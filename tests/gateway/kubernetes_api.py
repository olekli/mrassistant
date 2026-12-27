#!/usr/bin/env python3
"""Check the real deployment render through a disposable Kubernetes API on loopback."""

import argparse
import copy
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/context_sessions"))
from api_server import server

KINDS = {
    "Namespace": ("v1", "namespaces"),
    "NetworkPolicy": ("networking.k8s.io/v1", "networkpolicies"),
    "Service": ("v1", "services"),
    "Pod": ("v1", "pods"),
    "Secret": ("v1", "secrets"),
    "ConfigMap": ("v1", "configmaps"),
    "Deployment": ("apps/v1", "deployments"),
    "ServiceAccount": ("v1", "serviceaccounts"),
    "RoleBinding": ("rbac.authorization.k8s.io/v1", "rolebindings"),
    "ValidatingAdmissionPolicy": (
        "admissionregistration.k8s.io/v1",
        "validatingadmissionpolicies",
    ),
    "ValidatingAdmissionPolicyBinding": (
        "admissionregistration.k8s.io/v1",
        "validatingadmissionpolicybindings",
    ),
}


def api(version, ns, resource):
    path = "/api/v1/" if version == "v1" else "/apis/" + version + "/"
    return path + ("namespaces/" + ns + "/" if ns else "") + resource


def collection(obj):
    version, plural = KINDS[obj["kind"]]
    return api(version, obj["metadata"].get("namespace"), plural)


KINDS.update(
    {
        "StorageClass": ("storage.k8s.io/v1", "storageclasses"),
        "PersistentVolumeClaim": ("v1", "persistentvolumeclaims"),
        "ClusterRole": ("rbac.authorization.k8s.io/v1", "clusterroles"),
        "Role": ("rbac.authorization.k8s.io/v1", "roles"),
        "ClusterRoleBinding": ("rbac.authorization.k8s.io/v1", "clusterrolebindings"),
    }
)


def run(client, root):
    sys.path.insert(0, str(ROOT / "tests/install"))
    from render_check import cli, sessions, make_bundle, create, opened, render
    from reconcile import snapshot, receipt, contains
    from boundaries import exclusive, admitted
    from store import Error
    from workloads import gw

    make_bundle(root)
    site = create(root / "site")
    args = cli.arguments(
        ["sessions", "configure", "--provider", "codex", "--provider", "vibe"]
    )
    sessions.command(site, None, args)
    site = opened(site.base)
    desired = render(site)
    admin = client()

    def obj_path(o):
        return collection(o) + "/" + o["metadata"]["name"]

    class Observed:
        @staticmethod
        def lookup(resources):
            return {k: admin("GET", obj_path(v)) for k, v in resources.items()}

    # All calls go to a fresh loopback-only Kubernetes server. No kubeconfig.
    for key, document in desired.items():
        seen = admin("POST", collection(document), document)
        admitted(document, seen)
        from boundaries import changed

        assert contains(document, seen), (key, list(changed(document, seen))[:9])
        site.state["objects"][key] = receipt(seen)
        if document["kind"] == "Namespace":
            ns = document["metadata"]["name"]
            admin(
                "POST",
                api("v1", ns, "serviceaccounts"),
                {
                    "apiVersion": "v1",
                    "kind": "ServiceAccount",
                    "metadata": {"name": "default", "namespace": ns},
                },
            )
    assert not snapshot(site, Observed(), desired)[0]
    assert sum(o["kind"] == "ValidatingAdmissionPolicy" for o in desired.values()) == 7
    as_gateway = client("system:serviceaccount:" + gw.NS + ":default")
    for space in (
        gw.NS,
        "mrassistant-state",
        "mrassistant-auth",
        "mrassistant-sessions",
    ):
        as_gateway("GET", api("v1", space, "secrets"), deny=True)
        as_gateway("GET", api("v1", space, "pods"), deny=True)
    deployed = desired["Deployment/" + gw.NS + "/" + gw.APP]
    spec = deployed["spec"]["template"]["spec"]
    assert spec.get("automountServiceAccountToken") is False
    pod = dict(
        apiVersion="v1",
        kind="Pod",
        metadata=dict(namespace=gw.NS, name="reader", labels={"app": gw.APP}),
        spec=copy.deepcopy(spec),
    )
    admin("POST", collection(pod) + "?dryRun=All", pod)
    pod["spec"]["containers"][0]["securityContext"]["privileged"] = True
    admin(
        "POST", collection(pod) + "?dryRun=All", pod, deny=True, expected="privileged"
    )
    pod["spec"]["containers"][0]["securityContext"].pop("privileged")
    pod["spec"]["hostNetwork"] = True
    admin(
        "POST", collection(pod) + "?dryRun=All", pod, deny=True, expected="PodSecurity"
    )
    assert admin("GET", obj_path(pod)) is None
    # Kubernetes accepts changes from its administrator. The installer must
    # notice a new rule even if it preserves the installation annotation.
    policy = next(
        o
        for o in desired.values()
        if o["kind"] == "NetworkPolicy" and o["metadata"]["namespace"] == gw.NS
    )

    class Policies:
        @staticmethod
        def json(verb, resources, flag, ns):
            # kubectl combines heterogeneous collections into a typed List.
            data = admin("GET", api("networking.k8s.io/v1", ns, "networkpolicies"))
            for row in data["items"]:
                row.update(kind="NetworkPolicy", apiVersion="networking.k8s.io/v1")
            return data

    exclusive(site, Policies())
    unrelated = copy.deepcopy(policy)
    unrelated["metadata"] = {"namespace": gw.NS, "name": "unmanaged"}
    unrelated["spec"] = {"podSelector": {}, "ingress": [{}]}
    admin("POST", collection(policy), unrelated)
    try:
        exclusive(site, Policies())
        raise AssertionError("Additional policy was accepted")
    except Error as e:
        assert "unmanaged" in str(e)
    changed = admin("GET", obj_path(policy))
    changed["spec"].setdefault("ingress", []).append({})
    if "Ingress" not in changed["spec"]["policyTypes"]:
        changed["spec"]["policyTypes"].append("Ingress")
    admin("PUT", obj_path(policy), changed)
    try:
        snapshot(site, Observed(), desired)
        raise AssertionError("Gateway policy drift was accepted")
    except Error as e:
        assert "drift" in str(e)
    print(
        "Verified",
        len(desired),
        "objects, admission, gateway isolation and drift detection",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--assets", type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="mra-cluster-") as directory:
        root = Path(directory)
        with server(root, args.assets.resolve()) as client:
            run(client, root)
