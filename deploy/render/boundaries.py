"""Preserve isolation when other software can also add cluster resources."""

from render import key
from store import need

RESOURCES = (
    "networkpolicies.networking.k8s.io,services,ingresses.networking.k8s.io,"
    "roles.rbac.authorization.k8s.io,rolebindings.rbac.authorization.k8s.io,"
    "deployments.apps,statefulsets.apps,daemonsets.apps,jobs.batch,cronjobs.batch"
)


def exclusive(site, kube):
    """Network policies are additive. A second unowned rule can grant access."""
    from reconcile import check_record

    known = site.state["objects"]
    for entry in sorted(known):
        if not entry.startswith("Namespace/-/"):
            continue
        ns = entry.rsplit("/", 1)[1]
        objects = kube.json("get", RESOURCES, "-n", ns)["items"]
        for item in objects:
            identity = key(item)
            need(
                identity in known,
                "Unexpected service, policy or workload in an application namespace · "
                + identity,
            )
            check_record(site, identity, item)


def changed(a, b, key="spec"):
    from reconcile import omitted_default

    if isinstance(a, dict) and isinstance(b, dict):
        for k, v in a.items():
            if k not in b and omitted_default(k, v):
                continue
            yield from changed(v, b.get(k), key + "." + k)
    elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for i, (l, r) in enumerate(zip(a, b)):
            yield from changed(l, r, key + "[" + str(i) + "]")
    elif a != b:
        yield key


def admitted(desired, live):
    """Validate managed fields before recording Kubernetes defaults as expected."""
    from reconcile import contains

    kind = desired["kind"]
    desc = key(desired)
    need(key(live) == desc, "Server changed object identity · " + desc)
    if kind == "Deployment":
        want = desired["spec"]["template"]["spec"]
        got = live["spec"]["template"]["spec"]
        need(
            contains(want, got),
            "Unexpected Pod template mutation · "
            + desc
            + " "
            + ", ".join(changed(want, got))[:240],
        )
        for k in (
            "hostNetwork",
            "hostPID",
            "hostIPC",
            "shareProcessNamespace",
            "runtimeClassName",
            "hostAliases",
            "dnsConfig",
            "imagePullSecrets",
            "nodeName",
            "initContainers",
            "ephemeralContainers",
            "securityContext",
            "automountServiceAccountToken",
            "serviceAccountName",
            "enableServiceLinks",
        ):
            if k in want or k == "serviceAccountName" and got.get(k) == "default":
                continue
            need(not got.get(k), "Unexpected Pod setting " + k + " · " + desc)
        for group in ("initContainers", "containers"):
            for orig, obs in zip(want.get(group, []), got.get(group, []), strict=True):
                for k in (
                    "args",
                    "command",
                    "env",
                    "envFrom",
                    "volumeMounts",
                    "volumeDevices",
                    "lifecycle",
                    "ports",
                    "workingDir",
                ):
                    need(
                        k in orig or not obs.get(k),
                        "Unexpected container setting " + k + " · " + desc,
                    )
                need(
                    not obs["securityContext"].get("privileged"),
                    "Privileged container · " + desc,
                )
    elif kind == "Service":
        spec = live["spec"]
        need(
            contains(desired["spec"], spec)
            and spec.get("type", "ClusterIP") == "ClusterIP"
            and not spec.get("externalIPs")
            and not spec.get("externalName")
            and not any(p.get("nodePort") for p in spec["ports"]),
            "Unexpected service exposure · " + desc,
        )
    elif kind == "NetworkPolicy":
        want, got = desired["spec"].copy(), live["spec"].copy()
        for direction in ("ingress", "egress"):
            want.setdefault(direction, [])
            got.setdefault(direction, [])
        need(want == got, "Unexpected policy mutation · " + desc)
    elif kind in (
        "Role",
        "RoleBinding",
        "ClusterRole",
        "ClusterRoleBinding",
        "Secret",
        "ConfigMap",
    ):
        for field in (
            "rules",
            "roleRef",
            "subjects",
            "aggregationRule",
            "data",
            "binaryData",
            "immutable",
        ):
            need(
                desired.get(field) == live.get(field),
                "Unexpected authority or payload · " + desc,
            )
