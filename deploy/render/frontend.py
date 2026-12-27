"""Private TLS ingress. Only the two public HTTPS hosts are routed."""

from workloads import (
    DEPLOY,
    ITEM,
    FRONT,
    FRONT_APP,
    STATE,
    Workload,
    container,
    database,
    empty,
    env,
    exec_probe,
    mount,
    private,
    read,
    gw,
    secret,
    digest,
)


def identity(w):
    site = w.site
    d = site.s["desktop"]
    db = database(w, True)
    h = w.secret(
        "issuer-system",
        dict(system=site.core["system"], cookie=site.core["cookie"]),
        False,
    )
    migrate = container(
        site,
        "hydra-migrate",
        "hydra",
        args=["migrate", "sql", "up", "-e", "-y"],
        memory=384,
    )
    instance = container(
        site,
        "hydra",
        "hydra",
        args=["serve", "all", "--sqa-opt-out"],
        memory=384,
        request=64,
    )
    for c in (migrate, instance):
        env(
            c,
            DSN=(db, "dsn"),
            SECRETS_SYSTEM=(h, "system"),
            SECRETS_COOKIE=(h, "cookie"),
            URLS_SELF_ISSUER=d["issuer"],
            URLS_LOGIN=d["issuer"] + "/login",
            URLS_CONSENT=d["issuer"] + "/consent",
            STRATEGIES_ACCESS_TOKEN="jwt",
            OAUTH2_PKCE_ENFORCED_FOR_PUBLIC_CLIENTS="true",
            OAUTH2_PKCE_METHODS_PLAIN="false",
            SERVE_ADMIN_HOST="127.0.0.1",
            SERVE_PUBLIC_HOST="127.0.0.1",
            SERVE_TLS_ALLOW_TERMINATION_FROM="127.0.0.1/32",
            LOG_LEVEL="error",
            LOG_LEAK_SENSITIVE_VALUES="false",
            TTL_ACCESS_TOKEN="9m55s",
            TTL_REFRESH_TOKEN="720h",
        )
    w.init.append(migrate)
    w.run.append(instance)
    w.secret("owner", dict(password=site.core["password"]))
    owner = container(
        site,
        "owner",
        "identity",
        memory=192,
        request=32,
        readinessProbe=exec_probe(
            "python3",
            "-IB",
            "-c",
            "import socket; socket.create_connection(('127.0.0.1',4446),2).close()",
        ),
    )
    mount(owner, "owner", "/run/owner", True)
    env(owner, MRA_OWNER=site.owner, MRA_ISSUER=d["issuer"], MRA_ORIGIN=d["origin"])
    w.run.append(owner)


def gateway_options(site):
    d = site.s["desktop"]
    c = site.s["cluster"]
    bundled = d["identity"] == "bundled"
    files = ("origin", "edge", "gateway", "state", "proxy", "files", "manager") + (
        ("issuer",) if bundled else ()
    )
    ca = read(site.ca if bundled else site.base / "tls/issuer-ca.pem")
    cohort = (
        "r"
        + digest(
            [digest(ca), *[digest(b"".join(private(site, r).values())) for r in files]]
        )[:15]
    )
    refs = site.release.refs
    return gw.validate(
        dict(
            version=1,
            cohort=cohort,
            origin=d["origin"],
            issuer=d["issuer"],
            issuer_ipv4=d["issuerIP"],
            issuer_ca=True,
            jwks=d["issuer"] + "/.well-known/jwks.json",
            client_id="mrassistant-desktop",
            audience="mrassistant",
            owner=site.owner,
            installation=site.install,
            service_ipv4=c["gateway"],
            proxy_ipv4=c["frontend"],
            image=refs["gateway"],
            manager_image=refs.get("control", refs["application"]),
        )
    )


def gateway(site, cfg):
    d = site.s["desktop"]
    bundled = d["identity"] == "bundled"
    enabled = bool(site.s["sessions"]["providers"])
    downstream = [
        gw.peer(ns, app)
        for role, (_, ns, app, _) in gw.LINKS.items()
        if enabled or role == "state"
    ]
    front = gw.peer(FRONT, FRONT_APP)
    for k in gw.security(cfg):
        ns = k["metadata"].get("namespace")
        name = k["metadata"]["name"]
        if not enabled and name in (gw.LINKS["manager"][0], gw.LINKS["files"][0]):
            continue
        if k["kind"] == "NetworkPolicy" and ns == gw.NS and name == gw.APP:
            rules = k["spec"]
            rules["ingress"][0]["from"] = [front]
            if bundled:
                rules["egress"][1] = {"to": [front], "ports": gw.ports(8443)}
            rules["egress"][2]["to"] = downstream
        yield k
    for role, ns in [("edge", gw.NS), ("gateway", gw.NS), ("state", STATE)] + (
        [("manager", gw.LINKS["manager"][1]), ("files", gw.LINKS["files"][1])]
        if enabled
        else []
    ):
        yield secret(ns, gw.secret_name(cfg, role), private(site, role))
    ca = read(site.ca if bundled else site.base / "tls/issuer-ca.pem")
    yield secret(gw.NS, gw.secret_name(cfg, "issuer-ca"), {"ca.pem": ca})
    yield gw.grant(cfg)
    yield from gw.edge(cfg)


def render_front(site):
    s = site.s
    d = s["desktop"]
    w = Workload(site, FRONT, FRONT_APP)
    template = (DEPLOY / "base/frontend.conf").read_text()
    login = ""
    roles = ["origin", "proxy"]
    if d["identity"] == "bundled":
        identity(w)
        login = (
            (DEPLOY / "base/login.conf")
            .read_text()
            .replace("@ISSUER@", d["issuer"][8:])
        )
        roles.append("issuer")
    content = (
        template.replace("@LOGIN@", login)
        .replace("@ORIGIN@", d["origin"][8:])
        .replace("@EDGE@", gw.NAMES["edge"])
        .replace("@GATEWAY@", s["cluster"]["gateway"])
    )
    w.config("frontend", {"nginx.conf": content})
    c = container(
        site,
        "nginx",
        "frontend",
        command=["nginx", "-c", "/run/front/nginx.conf", "-g", "daemon off;"],
        memory=96,
        request=12,
        ports=[{"name": "https", "containerPort": 8443}],
        readinessProbe=dict(tcpSocket=dict(port=8443), periodSeconds=5),
    )
    w.volume("tmp", empty("32Mi"))
    mount(c, "tmp", "/tmp")
    mount(c, "frontend", "/run/front", True)
    for role in roles:
        w.secret("tls-" + role, private(site, role))
        mount(c, "tls-" + role, "/tls/" + role, True)
    w.run.append(c)
    peers = [{"ipBlock": {"cidr": v}} for v in d["peers"]] or [
        gw.ip(s["node"]["address"])
    ]
    if login:
        peers.append(gw.peer(gw.NS, gw.APP))
    yield gw.policy(
        FRONT,
        FRONT_APP,
        FRONT_APP,
        ingress=[{"from": peers, "ports": gw.ports(8443)}],
        egress=[{"to": [gw.peer(gw.NS, gw.APP)], "ports": gw.ports(9443)}],
    )
    yield ITEM(
        "Service",
        FRONT,
        FRONT_APP,
        spec=dict(
            type="ClusterIP",
            selector={"app": FRONT_APP},
            clusterIP=s["cluster"]["frontend"],
            ports=[dict(name="https", port=443, targetPort=8443, protocol="TCP")],
        ),
    )
    yield from w.objects
    yield w.deployment()
