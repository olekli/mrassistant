"""Render the session installation and the disposable isolation rehearsal.

Standard library only. None of these inputs are credentials. The workspace ID
is assigned by the operator once. The admission policy is confined to the
immutable name of this one generated workspace namespace.
"""

from __future__ import annotations

import ipaddress
import json
import re
import uuid

AUTH = "mrassistant-auth"
CONTROL = "mrassistant-sessions"
STATE = "mrassistant-state"
MANAGER = "context-manager"
APP = "mrassistant-session"
CLASS = "mrassistant-retained"
RBAC = "rbac.authorization.k8s.io/v1"
ADMISSION = "admissionregistration.k8s.io/v1"
NET = "networking.k8s.io/v1"
NS = "kubernetes.io/metadata.name"
SECURE = {
    "allowPrivilegeEscalation": False,
    "readOnlyRootFilesystem": True,
    "capabilities": {"drop": ["ALL"]},
}
POD_SECURITY = {
    "runAsNonRoot": True,
    "runAsUser": 1004,
    "runAsGroup": 1004,
    "fsGroup": 1004,
    "fsGroupChangePolicy": "OnRootMismatch",
    "seccompProfile": {"type": "RuntimeDefault"},
}
DENY = [
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.0.0.0/24",
    "192.0.2.0/24",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "198.51.100.0/24",
    "203.0.113.0/24",
    "224.0.0.0/4",
    "240.0.0.0/4",
]


def workspace(cfg):
    value = uuid.UUID(cfg["workspace"])
    if str(value) != cfg["workspace"] or not value.int:
        raise ValueError("Invalid workspace ID")
    return "mra-ws-" + value.hex


def validate(cfg):
    if (
        cfg["version"] != 1
        or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", cfg["context"])
        or cfg["context"] == "briefing"
        or not uuid.UUID(cfg["generation"]).int
        or not re.fullmatch(r"[a-z0-9-]+", cfg["node"])
    ):
        raise ValueError("Invalid installation")
    workspace(cfg)
    ipaddress.IPv4Address(cfg["node_ipv4"])
    for key in ("codex", "vibe", "control"):
        if not re.fullmatch(r"[a-z0-9._:/-]+@sha256:[0-9a-f]{64}", cfg["images"][key]):
            raise ValueError("Pin all three images")
    for key in ("codex", "vibe"):
        if not re.fullmatch(r"[a-z0-9._:/-]+@sha256:[0-9a-f]{64}", cfg["owners"][key]):
            raise ValueError("Pin both login owners")
    return cfg


def resource(kind, ns, name, version="v1", *, labels=None, **kwargs):
    meta = {"name": name}
    if ns:
        meta["namespace"] = ns
    if labels:
        meta["labels"] = labels
    return {"apiVersion": version, "kind": kind, "metadata": meta, **kwargs}


def namespace(ns):
    labels = {"pod-security.kubernetes.io/" + k: "restricted" for k in ("enforce", "warn", "audit")}
    return resource("Namespace", None, ns, labels=labels)


def pvc(ns, name, capacity, storage=CLASS, **kw):
    return resource(
        "PersistentVolumeClaim",
        ns,
        name,
        spec={
            "accessModes": ["ReadWriteOnce"],
            "resources": {"requests": {"storage": capacity}},
            "storageClassName": storage,
            **kw,
        },
    )


def deployment(
    ns, name, image, action, mounts, *, replicas=1, account=None, health=False, uid=1004
):
    volumes = []
    attach = []
    for key, path, spec in mounts:
        volumes.append({"name": key, **spec})
        attach.append(
            {"mountPath": path, "name": key, "readOnly": "secret" in spec or "configMap" in spec}
        )
    name_label = {"app": name}
    container = {
        "name": action,
        "image": image,
        "args": [action],
        "securityContext": SECURE,
        "resources": {
            "requests": {"memory": "64Mi", "cpu": "30m"},
            "limits": {"memory": "512Mi", "cpu": "1"},
        },
        "volumeMounts": attach,
    }
    if health:
        container["ports"] = [{"containerPort": 8443, "name": "tls"}]
        container["readinessProbe"] = {"tcpSocket": {"port": 8443}, "periodSeconds": 5}
    body = {
        "automountServiceAccountToken": bool(account),
        "enableServiceLinks": False,
        "securityContext": dict(POD_SECURITY, runAsUser=uid, runAsGroup=uid, fsGroup=uid),
        "containers": [container],
        "volumes": volumes,
    }
    if account:
        body["serviceAccountName"] = account
    return resource(
        "Deployment",
        ns,
        name,
        "apps/v1",
        spec={
            "replicas": replicas,
            "strategy": {"type": "Recreate"},
            "revisionHistoryLimit": 2,
            "selector": {"matchLabels": name_label},
            "template": {"metadata": {"labels": name_label}, "spec": body},
        },
    )


def secret(name):
    return {"secret": {"secretName": name, "defaultMode": 0o440}}


def disk(name):
    return {"persistentVolumeClaim": {"claimName": name}}


def tmp():
    return ("tmp", "/tmp", {"emptyDir": {"medium": "Memory", "sizeLimit": "64Mi"}})


def cfgfile(name):
    return {"configMap": {"name": name}}


def service(ns, name, app=None):
    return resource(
        "Service",
        ns,
        name,
        spec={
            "type": "ClusterIP",
            "selector": {"app": app or name},
            "ports": [{"name": "tls", "port": 8443, "targetPort": 8443}],
        },
    )


def connect(ns, app):
    labels = app if type(app) is dict else {"app": app}
    return {"namespaceSelector": {"matchLabels": {NS: ns}}, "podSelector": {"matchLabels": labels}}


def ports(*numbers):
    return [{"protocol": "TCP", "port": n} for n in numbers]


def incoming(*clients):
    return {"from": list(clients), "ports": ports(8443)}


def peers(*servers):
    return {"to": list(servers), "ports": ports(8443)}


def dns():
    return {
        "to": [connect("kube-system", {"k8s-app": "kube-dns"})],
        "ports": [{"protocol": "UDP", "port": 53}, *ports(53)],
    }


def internet(cfg, https_only=False):
    target = {
        "to": [{"ipBlock": {"cidr": "0.0.0.0/0", "except": [*DENY, cfg["node_ipv4"] + "/32"]}}]
    }
    if https_only:
        target["ports"] = ports(443)
    return target


def policy(ns, name, app=None, ingress=None, egress=None):
    selector = {} if not app else {"matchLabels": app if type(app) is dict else {"app": app}}
    spec = {"podSelector": selector, "policyTypes": []}
    if egress is not None:
        spec.update(egress=egress)
        spec["policyTypes"].append("Egress")
    if ingress is not None:
        spec.update(ingress=ingress)
        spec["policyTypes"].append("Ingress")
    return resource("NetworkPolicy", ns, name, NET, spec=spec)


def manager_config(cfg):
    return {
        "version": 1,
        "images": {p: cfg["images"][p] for p in cfg["owners"]},
        "workspaces": {cfg["workspace"]: list(cfg["owners"])},
    }


def policy_config(cfg, route="pod"):
    link = cfg.get("git")
    return {
        "version": 1,
        "capacity": 2,
        "contexts": {
            cfg["context"]: {
                "workspace": cfg["workspace"],
                "generation": cfg["generation"],
                "providers": ["codex", "vibe"],
                "route": route,
                "calendar_details": False,
                "read_only": False,
                "repository": link["repository"] if link else None,
            }
        },
    }


def infrastructure(cfg):
    result = [namespace(n) for n in (AUTH, CONTROL, workspace(cfg))]
    result.append(
        resource(
            "StorageClass",
            None,
            CLASS,
            "storage.k8s.io/v1",
            provisioner="rancher.io/local-path",
            reclaimPolicy="Retain",
            volumeBindingMode="WaitForFirstConsumer",
        )
    )
    for name in (AUTH, CONTROL):
        result.append(policy(name, "deny-all", ingress=[], egress=[]))
    return result


def owners(cfg, replicas=1):
    resources = []
    for provider in cfg["owners"]:
        app = "owner-" + provider
        inbound = incoming(
            connect(CONTROL, MANAGER), connect(workspace(cfg), {"app": APP, "provider": provider})
        )
        resources.extend(
            [
                pvc(AUTH, app, "512Mi", cfg.get("storage",CLASS)),
                service(AUTH, app),
                policy(
                    AUTH,
                    app,
                    app,
                    [inbound],
                    [dns(), internet(cfg, True), peers(connect(STATE, "mrassistant-pilot"))],
                ),
                deployment(
                    AUTH,
                    app,
                    cfg["owners"][provider],
                    "owner",
                    [
                        ("login", "/login", disk(app)),
                        ("tls", "/run/service", secret("sessions-" + app)),
                        tmp(),
                    ],
                    health=True,
                    replicas=replicas,
                ),
            ]
        )
    return resources


def runtime(cfg, *, controller=CONTROL, storage=CLASS):
    ns = workspace(cfg)
    sa = "workspace"
    resources = [
        policy(ns, "isolation", ingress=[], egress=[]),
        resource("ServiceAccount", ns, sa, automountServiceAccountToken=False),
        resource(
            "ResourceQuota",
            ns,
            "one-writer",
            spec={
                "hard": {
                    "pods": "1",
                    "count/pods": "1",
                    "requests.cpu": "100m",
                    "limits.cpu": "2",
                    "requests.memory": "192Mi",
                    "limits.memory": "2Gi",
                    "requests.ephemeral-storage": "32Mi",
                    "limits.ephemeral-storage": "128Mi",
                    "persistentvolumeclaims": "3",
                    "secrets": "0",
                    "services": "0",
                }
            },
        ),
        resource(
            "Role",
            ns,
            "workspace-manager",
            RBAC,
            rules=[
                {
                    "apiGroups": [""],
                    "resources": ["pods"],
                    "verbs": ["get", "list", "create", "delete"],
                },
                {"apiGroups": [""], "resources": ["pods/exec"], "verbs": ["get", "create"]},
            ],
        ),
        resource(
            "RoleBinding",
            ns,
            "workspace-manager",
            RBAC,
            roleRef={
                "kind": "Role",
                "apiGroup": "rbac.authorization.k8s.io",
                "name": "workspace-manager",
            },
            subjects=[{"kind": "ServiceAccount", "namespace": controller, "name": "manager"}],
        ),
    ]
    for name in ("workspace", "codex-history", "vibe-history"):
        capacity = "2Gi" if name == "workspace" else "1Gi"
        resources.append(pvc(ns, name, capacity if storage == cfg.get("storage",CLASS) else "64Mi", storage))
    for provider in ("codex", "vibe"):
        resources.append(
            policy(
                ns,
                provider,
                {"app": APP, "provider": provider},
                egress=[
                    dns(),
                    internet(cfg),
                    peers(connect(STATE, "mrassistant-pilot"), connect(AUTH, "owner-" + provider)),
                ],
            )
        )
    return resources


def admission(cfg):
    ns = workspace(cfg)
    policy_name = "mra-guard-" + ns[7:]
    namespace_selector = {"matchLabels": {NS: ns}}
    spec = {
        "failurePolicy": "Fail",
        "matchConstraints": {
            "namespaceSelector": namespace_selector,
            "resourceRules": [
                {
                    "apiGroups": [""],
                    "apiVersions": ["v1"],
                    "operations": ["CREATE", "UPDATE"],
                    "resources": ["pods", "pods/ephemeralcontainers"],
                }
            ],
        },
        "variables": [
            {"name": "p", "expression": "object.spec"},
            {"name": "c", "expression": "variables.p.containers[0]"},
            {"name": "provider", "expression": "object.metadata.labels['provider']"},
            {"name": "images", "expression": json.dumps(manager_config(cfg)["images"])},
        ],
        "validations": [],
    }

    if cfg.get("archive_operator"):
        spec["variables"].append(dict(name="archive",expression='object.metadata.labels["app"]=="mrassistant-archive"'))

    def rule(message, expression, archive=None):
        if archive is not None and cfg.get("archive_operator"):
            expression=f"variables.archive ? ({archive}) : ({expression})"
        spec["validations"].append({"expression": " ".join(expression.split()), "message": message})

    rule(
        "Require an immutable session identity",
        """
        (!has(request.subResource) || request.subResource=="") && object.metadata.name.matches("^session-[0-9a-f]{32}$") &&
        object.metadata.labels.size()==2 && object.metadata.labels["app"]=="mrassistant-session" &&
        variables.provider in ["codex","vibe"] && !has(object.metadata.finalizers) && !has(object.metadata.ownerReferences) &&
        (!has(object.metadata.annotations) || object.metadata.annotations.size()==0)""",
        """
        (!has(request.subResource) || request.subResource=="") && object.metadata.name.matches("^snapshot-[0-9a-f]{16}$") &&
        object.metadata.labels.size()==2 && variables.provider in ["workspace","codex-history","vibe-history"] &&
        !has(object.metadata.finalizers) && !has(object.metadata.ownerReferences) &&
        (!has(object.metadata.annotations) || object.metadata.annotations.size()==0)""",
    )
    rule(
        "Require a token-free user namespace and renewable session",
        """
        variables.p.hostUsers==false && variables.p.serviceAccountName=="workspace" &&
        variables.p.automountServiceAccountToken==false && variables.p.enableServiceLinks==false &&
        variables.p.restartPolicy=="Never" && variables.p.dnsPolicy=="ClusterFirst" &&
        !has(variables.p.activeDeadlineSeconds) && variables.p.terminationGracePeriodSeconds==12 &&
        (!has(variables.p.hostNetwork) || !variables.p.hostNetwork) && (!has(variables.p.hostPID) || !variables.p.hostPID) &&
        (!has(variables.p.hostIPC) || !variables.p.hostIPC) && !has(variables.p.hostAliases) &&
        !has(variables.p.dnsConfig) && !has(variables.p.runtimeClassName) && !has(variables.p.imagePullSecrets) &&
        !has(variables.p.resourceClaims) && !has(variables.p.shareProcessNamespace) &&
        (!has(variables.p.nodeName) || request.operation=="UPDATE") && !has(variables.p.nodeSelector) &&
        !has(variables.p.initContainers) && !has(variables.p.ephemeralContainers) && variables.p.containers.size()==1""",
    )
    rule(
        "Require a fixed non-root UID and seccomp",
        """
        variables.p.securityContext.runAsNonRoot && variables.p.securityContext.runAsUser==1004 &&
        variables.p.securityContext.runAsGroup==1004 && variables.p.securityContext.fsGroup==1004 &&
        variables.p.securityContext.fsGroupChangePolicy=="OnRootMismatch" &&
        !has(variables.p.securityContext.supplementalGroups) && !has(variables.p.securityContext.sysctls) &&
        variables.p.securityContext.seccompProfile.type=="RuntimeDefault" &&
        !has(variables.p.securityContext.seLinuxOptions) && !has(variables.p.securityContext.appArmorProfile)""",
    )
    rule(
        "Require the pinned terminal and supervisor without alternate commands or credentials",
        """
        variables.c.name=="terminal" && variables.c.image==variables.images[variables.provider] &&
        variables.c.imagePullPolicy=="IfNotPresent" && !has(variables.c.command) && variables.c.args==["supervise"] &&
        variables.c.workingDir=="/work" && variables.c.terminationMessagePath=="/root/termination-log" &&
        variables.c.terminationMessagePolicy=="File" && !has(variables.c.env) && !has(variables.c.envFrom) &&
        !has(variables.c.lifecycle) && !has(variables.c.ports) && !has(variables.c.volumeDevices) &&
        !has(variables.c.restartPolicy) && !has(variables.c.resizePolicy) && !has(variables.c.livenessProbe) &&
        !has(variables.c.readinessProbe) && !has(variables.c.startupProbe) && (!has(variables.c.stdin) || !variables.c.stdin) &&
        (!has(variables.c.tty) || !variables.c.tty)""",
        """
        variables.c.name=="archive" && variables.c.image=="""+json.dumps(cfg.get("pilot_image"))+""" &&
        variables.c.imagePullPolicy=="Never" && variables.c.command==["/usr/bin/tini","--","sleep","7200"] &&
        !has(variables.c.args) && variables.c.workingDir=="/data" &&
        variables.c.terminationMessagePath=="/root/termination-log" && variables.c.terminationMessagePolicy=="File" &&
        !has(variables.c.env) && !has(variables.c.envFrom) && !has(variables.c.lifecycle) && !has(variables.c.ports) &&
        !has(variables.c.volumeDevices) && !has(variables.c.restartPolicy) && !has(variables.c.resizePolicy) &&
        !has(variables.c.livenessProbe) && !has(variables.c.readinessProbe) && !has(variables.c.startupProbe) &&
        (!has(variables.c.stdin) || !variables.c.stdin) && (!has(variables.c.tty) || !variables.c.tty)""",
    )
    rule(
        "Require read-only image, no new privileges and fixed resource caps",
        """
        variables.c.securityContext.readOnlyRootFilesystem && variables.c.securityContext.allowPrivilegeEscalation==false &&
        variables.c.securityContext.capabilities.drop==["ALL"] && !has(variables.c.securityContext.capabilities.add) &&
        !has(variables.c.securityContext.runAsUser) && !has(variables.c.securityContext.runAsGroup) &&
        !has(variables.c.securityContext.seccompProfile) && !has(variables.c.securityContext.procMount) &&
        !has(variables.c.securityContext.appArmorProfile) && !has(variables.c.securityContext.seLinuxOptions) &&
        variables.c.resources.limits.size()==3 && variables.c.resources.requests.size()==3 &&
        variables.c.resources.limits["cpu"]=="2" && variables.c.resources.limits["memory"]=="2Gi" &&
        variables.c.resources.limits["ephemeral-storage"]=="128Mi" && variables.c.resources.requests["cpu"]=="100m" &&
        variables.c.resources.requests["memory"]=="192Mi" && variables.c.resources.requests["ephemeral-storage"]=="32Mi" """,
    )
    rule(
        "Require the exact workspace and only this provider's history",
        """
        variables.p.volumes.size()==7 &&
        variables.p.volumes.all(v,v.name in ["work","history"] ?
          (has(v.persistentVolumeClaim) && v.persistentVolumeClaim.claimName==(v.name=="work"?"workspace":variables.provider+"-history") &&
             (!has(v.persistentVolumeClaim.readOnly) || !v.persistentVolumeClaim.readOnly)) :
          (has(v.emptyDir) && v.emptyDir.medium=="Memory" &&
           v.emptyDir.sizeLimit=={"input":"48Mi","output":"48Mi","scratch":"256Mi","tmp":"128Mi","session":"96Mi"}[v.name])) &&
        variables.c.volumeMounts.size()==7 && variables.c.volumeMounts.all(m,
          m.mountPath==(m.name=="session"?"/run/session":"/"+m.name) && !has(m.subPath) &&
          !has(m.subPathExpr) && !has(m.mountPropagation) && (!has(m.readOnly) || !m.readOnly))""",
        """
        variables.p.volumes.size()==1 && variables.p.volumes[0].name=="volume" &&
        variables.p.volumes[0].persistentVolumeClaim.claimName==variables.provider &&
        variables.c.volumeMounts.size()==1 && variables.c.volumeMounts[0].name=="volume" &&
        variables.c.volumeMounts[0].mountPath=="/data" && !has(variables.c.volumeMounts[0].subPath) &&
        !has(variables.c.volumeMounts[0].subPathExpr) && !has(variables.c.volumeMounts[0].mountPropagation)""",
    )
    return [
        resource("ValidatingAdmissionPolicy", None, policy_name, ADMISSION, spec=spec),
        resource(
            "ValidatingAdmissionPolicyBinding",
            None,
            policy_name,
            ADMISSION,
            spec={
                "policyName": policy_name,
                "validationActions": ["Deny"],
                "matchResources": {"namespaceSelector": namespace_selector},
            },
        ),
    ]


def desktop(cfg,role,deployment):
    """The desktop path is opt-in. No other workload inherits these identities."""
    if "gateway" not in cfg:
        return [deployment]
    import gateway_cluster

    return gateway_cluster.backend(cfg["gateway"],role,deployment)


def manager_egress(cfg):
    return [
        dns(),
        peers(
            connect(STATE, "mrassistant-pilot"),
            *(connect(AUTH, "owner-"+p) for p in cfg["owners"]),
        ),
        {"to": [{"ipBlock": {"cidr": cfg.get("api_service","10.43.0.1") + "/32"}}], "ports": ports(443)},
        {"to": [{"ipBlock": {"cidr": cfg.get("api", cfg["node_ipv4"]) + "/32"}}], "ports": ports(cfg.get("api_port",6443))},
    ]


def control(cfg, replicas=1):
    name = "sessions-relay"
    mounts = [
        ("tls", "/run/service", secret("sessions-manager")),
        ("issuer", "/run/issuer", secret("sessions-issuer")),
        ("relay", "/relay", disk(name)),
        ("policy", "/run/policy", cfgfile("sessions-manager")),
        tmp(),
    ]
    return [
        resource("ServiceAccount", CONTROL, "manager", automountServiceAccountToken=False),
        pvc(CONTROL, name, "16Mi", cfg.get("storage",CLASS)),
        resource(
            "ConfigMap",
            CONTROL,
            "sessions-manager",
            data={"manager.json": json.dumps(manager_config(cfg))},
        ),
        policy(CONTROL, MANAGER, MANAGER, egress=manager_egress(cfg)),
        deployment(
            CONTROL,
            MANAGER,
            cfg["images"]["control"],
            "manager",
            mounts,
            replicas=replicas,
            account="manager",
        ),
    ]


def git(cfg, replicas=1):
    link = cfg.get("git")
    if not link:
        return []
    key = "sessions-git"
    settings = dict(link, version=1, workspace=cfg["workspace"])
    if set(settings) != {"version", "workspace", "repository", "repository_id", "origin", "writer"}:
        raise ValueError("No credentials in the Git mapping")
    # The Docker ingress DNATs public 443 before egress policy enforcement.
    # Pin its private address without changing Git or TLS host verification.
    ingress = str(ipaddress.IPv4Address(cfg["git_ingress_ipv4"]))
    gateway = str(ipaddress.IPv4Address(cfg["git_gateway_ipv4"]))
    if not re.fullmatch(r"https://[a-zA-Z0-9.-]+", link["origin"]):
        raise ValueError("Invalid Git origin")
    items = [
        pvc(CONTROL, key, "2Gi"),
        resource("ConfigMap", CONTROL, key, data={"config.json": json.dumps(settings)}),
        policy(
            CONTROL,
            key,
            key,
            egress=[
                dns(),
                peers(connect(STATE, "mrassistant-pilot")),
                {
                    "to": [
                        {"ipBlock": {"cidr": address + "/32"}} for address in (ingress, gateway)
                    ],
                    "ports": ports(443),
                },
            ],
        ),
        deployment(
            CONTROL,
            key,
            cfg["images"]["control"],
            "git",
            [
                ("store", "/store", disk(key)),
                ("config", "/run/git", cfgfile(key)),
                ("writer", "/run/writer", secret("sessions-writer")),
                ("tls", "/run/service", secret("sessions-git")),
                tmp(),
            ],
            uid=61142,
            replicas=replicas,
        ),
    ]
    items[-1]["spec"]["template"]["spec"]["hostAliases"] = [
        {"ip": gateway, "hostnames": [link["origin"].removeprefix("https://")]}
    ]
    return items


def coordinator(cfg):
    clients = [
        connect(CONTROL, MANAGER),
        connect(workspace(cfg), APP),
        connect(AUTH, "owner-codex"),
        connect(AUTH, "owner-vibe"),
    ]
    if cfg.get("git"):
        clients.append(connect(CONTROL, "sessions-git"))
    return [
        service(STATE, "context-coordinator", "mrassistant-pilot"),
        policy(STATE, "context-coordinator", "mrassistant-pilot", ingress=[incoming(*clients)]),
        resource(
            "ConfigMap",
            STATE,
            "session-policy",
            data={"policy.json": json.dumps(policy_config(cfg))},
        ),
    ]


def sidecar(cfg):
    app = deployment(
        STATE,
        "unused",
        cfg["images"]["control"],
        "coordinator",
        [("tls-sessions", "/run/service", secret("sessions-coordinator")), tmp()],
        health=True,
    )
    spec = app["spec"]["template"]["spec"]
    # The pilot has separate state and database UIDs, with no pod-wide fsGroup.
    # Only the unprivileged coordinator receives this read-only volume.
    spec["volumes"][0]["secret"]["defaultMode"] = 0o444
    mount = {"name": "session-control", "mountPath": "/session-control"}
    control = spec["containers"][0]
    control["volumeMounts"] = [control["volumeMounts"][0], mount]
    return resource(
        "Deployment",
        STATE,
        "mrassistant-pilot",
        "apps/v1",
        spec={
            "template": {
                "spec": {
                    "containers": [
                        {
                            "name": "state",
                            "env": [
                                {
                                    "name": "MRASSISTANT_SESSION_POLICY",
                                    "value": "/session-policy/policy.json",
                                },
                                {
                                    "name": "MRASSISTANT_SESSION_CONTROL",
                                    "value": "/session-control",
                                },
                            ],
                            "volumeMounts": [
                                mount,
                                {
                                    "name": "session-policy",
                                    "mountPath": "/session-policy",
                                    "readOnly": True,
                                },
                            ],
                        },
                        control,
                    ],
                    "volumes": [
                        spec["volumes"][0],
                        {
                            "name": "session-control",
                            "emptyDir": {"medium": "Memory", "sizeLimit": "4Mi"},
                        },
                        {"name": "session-policy", **cfgfile("session-policy")},
                    ],
                }
            }
        },
    )
