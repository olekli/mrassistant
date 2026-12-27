"""Render one deterministic install inventory in dependency order."""

from workloads import STATE, FRONT, namespace, state, storage, OWNER, HASH
from frontend import render_front, gateway_options, gateway
from store import need, digest

ORDER = {
    "Namespace": 1,
    "StorageClass": 2,
    "NetworkPolicy": 3,
    "ServiceAccount": 4,
    "ConfigMap": 5,
    "Secret": 5,
    "Service": 6,
    "PersistentVolumeClaim": 7,
    "ValidatingAdmissionPolicy": 8,
    "ValidatingAdmissionPolicyBinding": 9,
    "Role": 10,
    "ClusterRole": 10,
    "RoleBinding": 11,
    "ClusterRoleBinding": 11,
    "Deployment": 20,
}


def key(x):
    m = x["metadata"]
    return "/".join([x["kind"], m.get("namespace", "-"), m["name"]])


def items(site):
    yield from namespace(STATE)
    yield from namespace(FRONT)
    yield from storage(site)
    cfg = gateway_options(site)
    yield from state(site, cfg)
    yield from render_front(site)
    yield from gateway(site, cfg)


def render(site):
    result = {}
    for x in sorted(items(site), key=lambda obj: ORDER[obj["kind"]]):
        meta = x["metadata"]
        meta.setdefault("labels", {})[OWNER] = site.ids["marker"]
        if x["kind"] == "Deployment":
            pod = x["spec"]["template"]["spec"]
            pod.setdefault("nodeSelector", {})["kubernetes.io/hostname"] = site.s[
                "node"
            ]["name"]
            for c in pod["containers"] + pod.get("initContainers", []):
                need(
                    c["image"] in site.release.refs.values(),
                    "Unexpected workload image",
                )
                c["imagePullPolicy"] = "Never"
        meta.setdefault("annotations", {})[HASH] = digest(x)
        ident = key(x)
        need(ident not in result, "Duplicate object " + ident)
        result[ident] = x
    return result
