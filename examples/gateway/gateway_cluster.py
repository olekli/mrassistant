#!/usr/bin/env python3
"""Render a single-installation gateway. No cluster login or credentials needed.

Inputs describe an installation, never a secret key. Keep the rendered owner
binding in the operator release directory. TLS keys are provisioned separately.
"""

import argparse
import copy
import hashlib
import ipaddress
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
import uuid

NS = "mrassistant-gateway"
APP = "desktop-gateway"
PORT = 9443
LINKS = {
    # service name, namespace, Pod app label, existing container
    "state": ("desktop-reader", "mrassistant-state", "mrassistant-pilot", "state"),
    "files": ("desktop-files", "mrassistant-state", "file-runtime", "files"),
    "manager": ("desktop-terminal", "mrassistant-sessions", "context-manager", "manager"),
}
POD_LABEL = "kubernetes.io/metadata.name"
NET = "networking.k8s.io/v1"
LIMITS = {
    "allowPrivilegeEscalation": False,
    "readOnlyRootFilesystem": True,
    "capabilities": {"drop": ["ALL"]},
    "runAsNonRoot": True,
    "runAsUser": 1004,
    "runAsGroup": 1004,
    "seccompProfile": {"type": "RuntimeDefault"},
}
IMAGE = re.compile(r"[a-z0-9][a-z0-9._:/-]+@sha256:[a-f0-9]{64}")
NAMES = {
    "edge": f"{APP}.{NS}.svc",
    **{k: f"{service}.{ns}.svc" for k, (service, ns, *_) in LINKS.items()},
}
SOCKET = "/run/mra-reader/reader.sock"
CONFIG = "/run/gateway-config/config.json"
KEYS = "/run/gateway-tls"
ACCESS = "/run/gateway-access/owner"


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def validate(cfg, *, allow_backends_only=False):
    # An unbound installation can stage internal listeners but never produce
    # a gateway, proxy route or access grant. Missing an owner alone is invalid.
    preparing = allow_backends_only and cfg.get("backends_only") is True
    fields = {
        "version",
        "cohort",
        "origin",
        "issuer",
        "issuer_ipv4",
        "jwks",
        "client_id",
        "audience",
        "backends_only" if preparing else "owner",
        "installation",
        "service_ipv4",
        "proxy_ipv4",
        "image",
        "manager_image",
    }
    optional = {"issuer_ca", "issuer_egress_ipv4"}
    require(fields <= set(cfg) <= fields | optional, "Unexpected gateway configuration fields")
    require(
        type(cfg["version"]) is int
        and cfg["version"] == 1
        and re.fullmatch(r"[a-z][a-z0-9-]{0,20}", cfg["cohort"]),
        "Invalid version or TLS cohort",
    )
    for field in ("image", "manager_image"):
        require(IMAGE.fullmatch(cfg[field]), "Pin the gateway and manager by digest")
    require(cfg["image"] != cfg["manager_image"], "Use separate images for the manager and gateway")
    if not preparing:
        owner = uuid.UUID(cfg["owner"])
        require(owner.int and str(owner) == cfg["owner"], "Invalid owner binding")
    require(re.fullmatch("[0-9a-f]{64}", cfg["installation"]), "Invalid installation binding")
    for name in ("client_id", "audience"):
        require(re.fullmatch(r"[a-zA-Z0-9_.-]{1,96}", cfg[name]), "Invalid OAuth metadata")
    require(cfg["client_id"] != cfg["audience"], "Use distinct resource and client names")
    for field in ("origin", "issuer"):
        url = urlsplit(cfg[field])
        host = url.hostname or ""
        # A local, unprivileged reverse proxy may listen on a high port.
        # The issuer's network policy always permits only HTTPS on TCP 443.
        suffix = ""
        if field == "origin" and url.port is not None and url.port >= 1024:
            suffix = f":{url.port}"
        authority = f"https://{host}{suffix}"
        require(
            re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,251}[a-z0-9]", host)
            and cfg[field] in (authority, authority + "/" if field == "issuer" else authority),
            "Expected a canonical HTTPS origin, optionally with a high proxy port",
        )
    require(cfg["origin"] != cfg["issuer"].rstrip("/"), "Separate the gateway from the issuer")
    require(
        cfg["jwks"] == cfg["issuer"].rstrip("/") + "/.well-known/jwks.json",
        "Pin Hydra's exact HTTPS signing-key URL",
    )
    addresses = ["issuer_ipv4", "proxy_ipv4", "service_ipv4"]
    if "issuer_egress_ipv4" in cfg:
        addresses.append("issuer_egress_ipv4")
    for field in addresses:
        ip = ipaddress.IPv4Address(cfg[field])
        require(
            str(ip) == cfg[field]
            and not (
                ip.is_multicast
                or ip.is_unspecified
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_reserved
            ),
            "Invalid service address",
        )
        if field != "issuer_ipv4":
            require(
                any(
                    ip in ipaddress.ip_network(cidr)
                    for cidr in ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]
                ),
                "Use a private service and proxy",
            )
    require(
        all(cfg["service_ipv4"] != cfg[k] for k in addresses if k != "service_ipv4"),
        "Address conflict",
    )
    require(type(cfg.get("issuer_ca", False)) is bool, "issuer_ca must be a boolean")
    return cfg


def item(kind, ns, name, api="v1", *, labels=None, **extra):
    metadata = {"name": name}
    if ns:
        metadata["namespace"] = ns
    if labels:
        metadata["labels"] = labels
    return dict(apiVersion=api, kind=kind, metadata=metadata, **extra)


def peer(ns, app):
    labels = app if type(app) is dict else {"app": app}
    return dict(
        namespaceSelector=dict(matchLabels={POD_LABEL: ns}), podSelector=dict(matchLabels=labels)
    )


def ip(address):
    return {"ipBlock": {"cidr": address + "/32"}}


def ports(number):
    return [{"protocol": "TCP", "port": number}]


def service(ns, name, app, address=None):
    spec = dict(
        type="ClusterIP",
        selector={"app": app},
        ports=[dict(name="tls", port=PORT, targetPort=PORT, protocol="TCP")],
    )
    if address:
        spec["clusterIP"] = address
    return item("Service", ns, name, spec=spec)


def policy(ns, name, app=None, **rules):
    selector = {"matchLabels": {"app": app}} if app else {}
    return item(
        "NetworkPolicy",
        ns,
        name,
        NET,
        spec=dict(podSelector=selector, policyTypes=[k.capitalize() for k in rules], **rules),
    )


def security(cfg):
    validate(cfg, allow_backends_only=True)
    labels = {"pod-security.kubernetes.io/" + k: "restricted" for k in ("enforce", "warn", "audit")}
    resources = [
        item("Namespace", None, NS, labels=labels),
        policy(NS, "isolate", ingress=[], egress=[]),
        item("ServiceAccount", NS, APP, automountServiceAccountToken=False),
    ]
    # Some CNIs evaluate policy after destination NAT. Allow only the single
    # address observed at the policy hook. The TLS host and dial IP stay pinned.
    issuer = cfg.get("issuer_egress_ipv4", cfg["issuer_ipv4"])
    downstream = []
    for _, (name, ns, app, _) in LINKS.items():
        downstream.append(peer(ns, app))
        resources.extend(
            [
                policy(ns, name, app, ingress=[{"from": [peer(NS, APP)], "ports": ports(PORT)}]),
                service(ns, name, app),
            ]
        )
    # Use one peer containing both selectors. Two peers would allow the entire namespace.
    resources.extend(
        [
            policy(
                NS,
                APP,
                APP,
                ingress=[{"from": [ip(cfg["proxy_ipv4"])], "ports": ports(PORT)}],
                egress=[
                    {
                        "to": [peer("kube-system", {"k8s-app": "kube-dns"})],
                        "ports": [dict(protocol="UDP", port=53), *ports(53)],
                    },
                    {"to": [ip(issuer)], "ports": ports(443)},
                    {"to": downstream, "ports": ports(PORT)},
                ],
            ),
            service(NS, APP, APP, cfg["service_ipv4"]),
        ]
    )
    return resources


def secret_name(cfg, role):
    return "gateway-" + role + "-" + cfg["cohort"]


def listener(edge=False):
    keydir = "/run/edge-tls" if edge else KEYS
    return dict(
        bind=f"0.0.0.0:{PORT}",
        identity=dict(cert=keydir + "/server.pem", key=keydir + "/server.key"),
        clients=dict(
            ca=keydir + "/clients.pem", pins=keydir + ("/proxy.pem" if edge else "/gateway.pem")
        ),
    )


def config(cfg, role):
    if role == "gateway":
        validate(cfg)
        ns = NS
        data = {
            key: cfg[key]
            for key in (
                "origin",
                "issuer",
                "jwks",
                "client_id",
                "audience",
                "installation",
                "owner",
            )
        }
        data.update(
            listener=listener(True),
            access=ACCESS,
            identity=dict(cert=KEYS + "/client.pem", key=KEYS + "/client.key"),
            ca=KEYS + "/ca.pem",
            **{k: dict(host=NAMES[k], port=PORT) for k in LINKS},
        )
        if cfg.get("issuer_ca"):
            data["issuer_ca"] = "/run/issuer-ca/ca.pem"
    else:
        require(role in ("files", "state"), "Invalid bridge role")
        ns = LINKS[role][1]
        data = dict(listener=listener(), role="reader" if role == "state" else role, socket=SOCKET)
    content = json.dumps(data, sort_keys=True, separators=(",", ":"))
    name = "desktop-" + role + "-" + hashlib.sha256(content.encode()).hexdigest()[:16]
    return item("ConfigMap", ns, name, immutable=True, data={"config.json": content})


def grant(cfg):
    validate(cfg)
    return item(
        "ConfigMap", NS, secret_name(cfg, "access"), immutable=True, data={"owner": cfg["owner"]}
    )


def volumes(cfg, role):
    def secret(key):
        return dict(secretName=secret_name(cfg, key), defaultMode=0o444)

    result = [("gateway-tls", KEYS, dict(secret=secret(role)))]
    if role != "manager":
        result.append(
            (
                "gateway-config",
                str(Path(CONFIG).parent),
                dict(configMap={"name": config(cfg, role)["metadata"]["name"]}),
            )
        )
        if role == "gateway":
            result.extend(
                [
                    ("edge-tls", "/run/edge-tls", dict(secret=secret("edge"))),
                    (
                        "gateway-access",
                        str(Path(ACCESS).parent),
                        dict(configMap=dict(name=secret_name(cfg, "access"), optional=True)),
                    ),
                ]
            )
            if cfg.get("issuer_ca"):
                result.append(("issuer-ca", "/run/issuer-ca", dict(secret=secret("issuer-ca"))))
        else:
            result.append(
                (
                    "gateway-socket",
                    str(Path(SOCKET).parent),
                    dict(emptyDir=dict(medium="Memory", sizeLimit="1Mi")),
                )
            )
    return (
        [dict(name=n, **src) for n, _, src in result],
        [dict(name=n, mountPath=p, readOnly=True) for n, p, _ in result],
    )


def container(cfg, role):
    edge = role == "gateway"
    spec = dict(
        name=APP if edge else "desktop-bridge",
        image=cfg["image"],
        args=["serve" if edge else "bridge", CONFIG],
        securityContext=copy.deepcopy(LIMITS),
        volumeMounts=volumes(cfg, role)[1],
        ports=[dict(containerPort=PORT, name="desktop-tls", protocol="TCP")],
        resources=dict(
            requests=dict(cpu="30m", memory="48Mi"),
            limits=dict(cpu="1", memory="768Mi" if edge else "384Mi"),
        ),
    )

    def probe(*args):
        return {
            "exec": {"command": ["/usr/local/bin/mrassistant-gateway", "probe", *args]},
            "timeoutSeconds": 12,
            "periodSeconds": 15,
            "failureThreshold": 3,
        }

    if edge:
        spec.update(readinessProbe=probe(), livenessProbe=probe("--live"))
    else:
        spec["readinessProbe"] = probe("--socket", SOCKET)
    return spec


def edge(cfg, replicas=1):
    validate(cfg)
    require(replicas in (0, 1), "Single gateway required")
    labels = {"app": APP}
    pod = dict(
        automountServiceAccountToken=False,
        enableServiceLinks=False,
        serviceAccountName=APP,
        securityContext=copy.deepcopy(
            {k: LIMITS[k] for k in ("runAsNonRoot", "runAsUser", "runAsGroup", "seccompProfile")}
        ),
        containers=[container(cfg, "gateway")],
        volumes=volumes(cfg, "gateway")[0],
        hostAliases=[dict(ip=cfg["issuer_ipv4"], hostnames=[urlsplit(cfg["issuer"]).hostname])],
    )
    return [
        config(cfg, "gateway"),
        item(
            "Deployment",
            NS,
            APP,
            "apps/v1",
            spec=dict(
                replicas=replicas,
                strategy=dict(type="Recreate"),
                revisionHistoryLimit=2,
                selector=dict(matchLabels=labels),
                template=dict(metadata=dict(labels=labels), spec=pod),
            ),
        ),
    ]


def backend(cfg, role, deployment):
    """Patch one existing workload. Do not mount any of its volumes in a new container."""
    validate(cfg, allow_backends_only=True)
    _, ns, app, target = LINKS[role]
    result = copy.deepcopy(deployment)
    require(
        result["kind"] == "Deployment"
        and result["metadata"]["namespace"] == ns
        and result["metadata"]["name"] == app,
        "Unexpected deployment",
    )
    template = result["spec"]["template"]
    pod = template["spec"]
    require(
        template["metadata"]["labels"]["app"] == app
        and not any(
            pod.get(k) for k in ("hostNetwork", "hostPID", "hostIPC", "shareProcessNamespace")
        ),
        "Unsafe backend scope",
    )
    (control,) = (c for c in pod["containers"] if c["name"] == target)
    uid = control.get("securityContext", {}).get(
        "runAsUser", pod["securityContext"].get("runAsUser")
    )
    require(uid == 1004, "Private sockets require matching UID 1004")
    require(
        not any(
            c["name"] == "desktop-bridge"
            or any(p.get("containerPort") == PORT for p in c.get("ports", []))
            for c in pod["containers"]
        ),
        "Duplicate gateway listener",
    )
    mount, attach = volumes(cfg, role)
    require(
        not {v["name"] for v in pod["volumes"]}.intersection(v["name"] for v in mount),
        "Duplicate gateway volume",
    )
    pod["volumes"].extend(mount)
    env = control.setdefault("env", [])
    require(
        not any(v["name"].startswith("MRASSISTANT_GATEWAY_") for v in env),
        "Conflicting gateway settings",
    )
    if role == "manager":
        require(
            len(pod["containers"]) == 1 and pod.get("serviceAccountName") == "manager",
            "The manager must serve its own listener",
        )
        control["image"] = cfg["manager_image"]
        control["volumeMounts"].extend(attach)
        control.setdefault("ports", []).append(dict(containerPort=PORT, name="desktop-tls"))
        env.append(dict(name="MRASSISTANT_GATEWAY_TLS", value=KEYS))
        return [result]
    require(
        pod.get("automountServiceAccountToken") is False,
        "Disable service account automount on the backend",
    )
    control["volumeMounts"].append(dict(name="gateway-socket", mountPath=str(Path(SOCKET).parent)))
    if role == "state":
        env.extend(
            [
                dict(name="MRASSISTANT_GATEWAY_SOCKET", value=SOCKET),
                dict(name="MRASSISTANT_GATEWAY_INSTALLATION", value=cfg["installation"]),
            ]
        )
    else:
        require(
            "file-runtime" in control.get("command", []) + control.get("args", [])
            and any(e["name"] == "MRASSISTANT_TRANSFER_SOCKET" for e in env),
            "Require the file publication registry",
        )
        env.append(dict(name="MRASSISTANT_GATEWAY_FILES", value=SOCKET))
    pod["containers"].append(container(cfg, role))
    return [config(cfg, role), result]


def route(cfg, *, entrypoint="websecure", keys="/etc/traefik/dynamic/mra-tls", backend_url=None):
    validate(cfg)
    return proxy_route(
        urlsplit(cfg["origin"]).hostname,
        cfg["service_ipv4"],
        keys,
        entrypoint=entrypoint,
        backend_url=backend_url,
    )


def proxy_route(host, service_ipv4, keys, *, entrypoint="websecure", backend_url=None):
    """Render the front proxy without giving it any installation or account data."""
    require(
        re.fullmatch(r"[a-z0-9-]+", entrypoint)
        and str(keys).startswith("/")
        and re.fullmatch(r"[a-z0-9.-]+", host)
        and str(ipaddress.IPv4Address(service_ipv4)) == service_ipv4,
        "Invalid proxy settings",
    )
    name = APP
    url = backend_url or f"https://{service_ipv4}:{PORT}"
    require(
        url == f"https://{service_ipv4}:{PORT}"
        or re.fullmatch(r"https://127\.0\.0\.1:[1-9][0-9]{0,4}", url),
        "Unexpected proxy destination",
    )
    root = Path(keys)
    return {
        "http": dict(
            routers={
                name: dict(
                    rule="Host(\x60" + host + "\x60)",
                    entryPoints=[entrypoint],
                    tls={},
                    service=name,
                    observability=dict(accessLogs=False),
                    middlewares=[name],
                )
            },
            middlewares={
                name: dict(
                    headers=dict(
                        customRequestHeaders={
                            "Forwarded": "",
                            "X-Forwarded-For": "",
                            "X-Forwarded-User": "",
                            "X-Forwarded-Host": "",
                            "X-Real-Ip": "",
                            "X-Auth-Request-User": "",
                        }
                    )
                )
            },
            services={
                name: dict(
                    loadBalancer=dict(
                        passHostHeader=True, serversTransport=name, servers=[dict(url=url)]
                    )
                )
            },
            serversTransports={
                name: dict(
                    serverName=NAMES["edge"],
                    rootCAs=[str(root / "ca.pem")],
                    certificates=[
                        dict(certFile=str(root / "client.pem"), keyFile=str(root / "client.key"))
                    ],
                    insecureSkipVerify=False,
                    disableHTTP2=True,
                )
            },
        )
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument(
        "component", choices=["namespace", "security", "edge", "grant", "route", *LINKS]
    )
    parser.add_argument("--backend", type=Path, help="Existing backend Deployment JSON")
    parser.add_argument("--disabled", action="store_true", help="Render a stopped gateway")
    parser.add_argument("--local-port", type=int, help="Local operator's loopback Service forward")
    parser.add_argument(
        "--proxy-keys", type=Path, help="Location of the proxy's own identity inside Traefik"
    )
    args = parser.parse_args()
    cfg = validate(json.loads(args.config.read_text()))
    if args.component == "route":
        opt = {}
        if args.local_port:
            require(0 < args.local_port <= 65535, "Invalid loopback port")
            opt["backend_url"] = f"https://127.0.0.1:{args.local_port}"
        if args.proxy_keys:
            opt["keys"] = args.proxy_keys
        print(json.dumps(route(cfg, **opt), indent=2))
        return
    if args.component == "namespace":
        items = security(cfg)[:1]
    elif args.component == "security":
        items = security(cfg)
    elif args.component == "edge":
        items = edge(cfg, 0 if args.disabled else 1)
    elif args.component == "grant":
        items = [grant(cfg)]
    else:
        if not args.backend:
            parser.error("Supply the existing backend Deployment as --backend")
        items = backend(cfg, args.component, json.loads(args.backend.read_text()))
    print(json.dumps(dict(apiVersion="v1", kind="List", items=items), indent=2))


if __name__ == "__main__":
    main()
