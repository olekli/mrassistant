"""Small Kubernetes primitives. Nothing in an application Pod needs an operator's home."""

import base64
from pathlib import Path

from store import DEPLOY, ROOT, need, digest, read
from site_config import gw

STATE = "mrassistant-state"
FRONT = "mrassistant-identity"
FRONT_APP = "private-frontend"
APP = "mrassistant-pilot"
OWNER = "mrassistant.io/installation"
HASH = "mrassistant.io/spec-sha256"
PG = "mrassistant_prototype_live"
SOCKET = "/var/run/postgresql"
ITEM = gw.item


def namespace(name):
    labels = {
        "pod-security.kubernetes.io/" + k: "restricted"
        for k in ("enforce", "warn", "audit")
    }
    return [
        ITEM("Namespace", None, name, labels=labels),
        gw.policy(name, "isolate", ingress=[], egress=[]),
    ]


def claim(site, ns, name, capacity):
    return ITEM(
        "PersistentVolumeClaim",
        ns,
        name,
        spec=dict(
            accessModes=["ReadWriteOnce"],
            storageClassName=site.s["cluster"]["storageClass"],
            resources=dict(requests=dict(storage=f"{capacity}Gi")),
        ),
    )


def storage(site):
    if site.s["profile"] != "existing":
        sc = ITEM(
            "StorageClass",
            None,
            site.s["cluster"]["storageClass"],
            "storage.k8s.io/v1",
            provisioner="rancher.io/local-path",
            reclaimPolicy="Retain",
            volumeBindingMode="WaitForFirstConsumer",
        )
        sc["metadata"]["annotations"] = {"defaultVolumeType": "local"}
        yield sc
    cap = site.s["storage"]
    for name in ("database", "state"):
        yield claim(site, STATE, name, cap["stateGiB"])
    yield claim(site, STATE, "mail", cap["mailGiB"])
    if site.s["desktop"]["identity"] == "bundled":
        yield claim(site, FRONT, "issuer", cap["identityGiB"])


def b64(val):
    return base64.b64encode(val.encode() if isinstance(val, str) else val).decode()


def secret(ns, name, fields):
    return ITEM(
        "Secret",
        ns,
        name,
        type="Opaque",
        immutable=True,
        data={k: b64(v) for k, v in fields.items()},
    )


def private(site, name):
    names = {
        "gateway": ["client.key", "client.pem", "ca.pem"],
        "proxy": ["client.key", "client.pem", "ca.pem"],
        "edge": ["server.key", "server.pem", "clients.pem", "proxy.pem"],
        "origin": ["server.key", "server.pem"],
        "issuer": ["server.key", "server.pem"],
    }
    return {
        f: read(site.base / "tls" / name / f)
        for f in names.get(
            name, ["server.key", "server.pem", "clients.pem", "gateway.pem"]
        )
    }


def environment(spec):
    return [
        dict(name=k, value=v)
        if isinstance(v, str)
        else dict(name=k, valueFrom=dict(secretKeyRef=dict(name=v[0], key=v[1])))
        for k, v in spec.items()
    ]


def env(c, **items):
    c.setdefault("env", []).extend(environment(items))


def mount(c, name, path, ro=False, sub=None):
    v = dict(name=name, mountPath=path)
    if sub:
        v["subPath"] = sub
    if ro:
        v["readOnly"] = True
    c["volumeMounts"].append(v)


def empty(size="64Mi", memory=False):
    return dict(
        emptyDir=dict(sizeLimit=size, **({"medium": "Memory"} if memory else {}))
    )


def pvc(name):
    return dict(persistentVolumeClaim=dict(claimName=name))


def exec_probe(*args, period=12, timeout=4, failures=5):
    return {
        "exec": {"command": list(args)},
        "timeoutSeconds": timeout,
        "periodSeconds": period,
        "failureThreshold": failures,
    }


def container(
    site,
    name,
    role,
    command=None,
    args=None,
    uid=1004,
    memory=256,
    request=32,
    cpu="25m",
    **options,
):
    c = dict(
        name=name,
        image=site.release.refs[role],
        imagePullPolicy="Never",
        securityContext=dict(gw.LIMITS, runAsUser=uid, runAsGroup=uid),
        volumeMounts=[],
        resources=dict(
            requests=dict(cpu=cpu, memory=f"{request}Mi"),
            limits=dict(cpu="2", memory=f"{memory}Mi"),
        ),
        **options,
    )
    if command:
        c["command"] = command
    if args:
        c["args"] = args
    return c


class Workload:
    def __init__(self, site, ns, app):
        self.site, self.ns, self.app = site, ns, app
        self.init = []
        self.run = []
        self.volumes = []
        self.objects = [
            ITEM("ServiceAccount", ns, app, automountServiceAccountToken=False)
        ]

    def volume(self, name, source):
        need(
            not any(v["name"] == name for v in self.volumes), "Duplicate volume " + name
        )
        self.volumes.append(dict(name=name, **source))

    def secret(self, name, values, volume=True):
        data = {k: b64(v) for k, v in values.items()}
        actual = name + "-" + digest(data)[:14]
        self.objects.append(secret(self.ns, actual, values))
        if volume:
            self.volume(name, dict(secret=dict(secretName=actual, defaultMode=0o440)))
        return actual

    def config(self, name, data):
        actual = name + "-" + digest(data)[:14]
        self.objects.append(
            ITEM("ConfigMap", self.ns, actual, immutable=True, data=data)
        )
        self.volume(name, dict(configMap={"name": actual}))
        return actual

    def deployment(self):
        labels = {"app": self.app}
        pod = dict(
            automountServiceAccountToken=False,
            enableServiceLinks=False,
            serviceAccountName=self.app,
            nodeSelector={"kubernetes.io/hostname": self.site.s["node"]["name"]},
            securityContext=dict(
                runAsNonRoot=True,
                fsGroup=1004,
                fsGroupChangePolicy="OnRootMismatch",
                seccompProfile={"type": "RuntimeDefault"},
            ),
            containers=self.run,
            volumes=self.volumes,
            terminationGracePeriodSeconds=60,
        )
        if self.init:
            pod["initContainers"] = self.init
        return ITEM(
            "Deployment",
            self.ns,
            self.app,
            "apps/v1",
            spec=dict(
                replicas=1,
                strategy=dict(type="Recreate"),
                selector=dict(matchLabels=labels),
                revisionHistoryLimit=2,
                template=dict(metadata=dict(labels=labels), spec=pod),
            ),
        )


def database(w, issuer=False):
    """Native sidecar starts before migrations. Only local clients can connect."""
    site = w.site
    key = "issuer-admin" if issuer else "admin"
    db = "hydra" if issuer else PG
    path = "/var/lib/postgresql/data"
    w.volume("db", pvc("issuer" if issuer else "database"))
    w.volume("pg", empty("8Mi", True))
    w.volume("pg-temp", empty())
    admin = w.secret("postgres", dict(password=site.core[key]), False)
    pg = container(
        site,
        "postgres",
        "postgres",
        uid=999,
        memory=384,
        request=72,
        args=[
            "postgres",
            "-c",
            "listen_addresses=" + ("127.0.0.1" if issuer else ""),
            "-c",
            "max_connections=30",
            "-c",
            "shared_buffers=48MB",
            "-c",
            "log_min_error_statement=panic",
        ],
        restartPolicy="Always",
        startupProbe=exec_probe(
            "sh",
            "-ec",
            'test "$(cat /proc/1/comm)" = postgres && exec pg_isready -U postgres -d "$POSTGRES_DB"',
            period=2,
            failures=90,
        ),
        readinessProbe=exec_probe("pg_isready", "-U", "postgres", "-d", db),
    )
    env(
        pg,
        PGDATA=path + "/main",
        POSTGRES_DB=db,
        POSTGRES_PASSWORD=(admin, "password"),
        POSTGRES_INITDB_ARGS="--auth-local=scram-sha-256 --auth-host=scram-sha-256 --data-checksums",
    )
    mount(pg, "db", path)
    mount(pg, "pg", SOCKET)
    mount(pg, "pg-temp", "/tmp")
    w.init.append(pg)

    def psql(name, file, role="postgres", password=admin, **more):
        c = container(
            site,
            name,
            "postgres",
            [
                "psql",
                "-X",
                "-q",
                "-v",
                "ON_ERROR_STOP=1",
                "-U",
                role,
                "-d",
                db,
                "-f",
                "/bootstrap/" + file,
            ],
            uid=999,
        )
        env(c, PGPASSWORD=(password, "password"), **more)
        mount(c, "roles", "/bootstrap", True)
        mount(c, "pg", SOCKET)
        w.init.append(c)

    if issuer:
        raw = site.core["issuer-db"]
        role = w.secret("issuer-db", {"password": raw}, False)
        w.config("roles", {"issuer.sql": (DEPLOY / "base/issuer.sql").read_text()})
        psql("issuer-role", "issuer.sql", HYDRA=(role, "password"))
        return w.secret(
            "issuer-dsn",
            dict(
                dsn="postgres://mra_issuer:"
                + raw
                + "@127.0.0.1:5432/hydra?sslmode=disable&max_conns=8&max_idle_conns=3"
            ),
            False,
        )
    migrator = w.secret("migrator", dict(password=site.core["migrator"]), False)
    runtime = w.secret("runtime", dict(password=site.core["runtime"]), False)
    w.config(
        "roles",
        {
            f: (DEPLOY / "base" / f).read_text()
            for f in ("roles.sql", "permissions.sql")
        },
    )
    psql(
        "database-roles",
        "roles.sql",
        MIGRATOR=(migrator, "password"),
        RUNTIME=(runtime, "password"),
    )

    def client(c, role, password):
        env(
            c,
            PG_SECRET=(password, "password"),
            MRASSISTANT_PROTOTYPE_DATABASE_URL=f"host={SOCKET} dbname={db} user={role} password=$(PG_SECRET)",
        )
        mount(c, "pg", SOCKET)
        mount(c, "home", "/runtime")

    cli = ["mrassistant", "prototype", "--dir", "/runtime/home"]
    migrate = container(site, "migrate", "application", [*cli, "migrate"])
    client(migrate, "pilot_owner", migrator)
    w.init.append(migrate)
    psql("runtime-permissions", "permissions.sql", "pilot_owner", migrator)
    control = container(
        site,
        "state",
        "application",
        [
            *cli,
            "state-serve",
            "--live-policy",
            "/policy/context-policy.toml",
            "--adapter-dir",
            "/adapter/socket",
        ],
        memory=768,
        request=64,
    )
    client(control, "pilot_runtime", runtime)
    return control


def state(site, cfg):
    w = Workload(site, STATE, APP)
    w.volume("home", pvc("state"))
    w.volume("mail", pvc("mail"))
    w.volume("adapter", empty("16Mi", True))
    w.volume("worker-tmp", empty("512Mi"))
    w.volume("state-tmp", empty("128Mi"))
    init = container(
        site,
        "private-directories",
        "application",
        ["python3", "-IB", "/bootstrap/root.py", site.ids["marker"]],
    )
    w.config("bootstrap", {"root.py": (DEPLOY / "base/root.py").read_text()})
    mount(init, "bootstrap", "/bootstrap", True)
    mount(init, "home", "/runtime")
    mount(init, "mail", "/mail")
    mount(init, "adapter", "/adapter")
    w.init.append(init)
    control = database(w)
    policy = (ROOT / "examples/pilot/default-contexts.toml").read_text()
    for context in site.s["strictContexts"]:
        title = f"[{context}]"
        if title not in policy.splitlines():
            policy += f'\n{title}\ndescription = "{context}"\nupdate_at = "06:00"\nsession = false\n'
        policy = policy.replace(title + "\n", title + "\ngdpr-strict = true\n", 1)
    if site.s["sessions"]["providers"]:
        policy = policy.replace("session = false", "session = true")
    w.config("context-policy", {"context-policy.toml": policy})
    mount(control, "context-policy", "/policy", True)
    mount(control, "adapter", "/adapter")
    mount(control, "state-tmp", "/tmp")
    env(control, MRASSISTANT_PROTOTYPE_TZ=site.s["node"]["timezone"])
    w.run.append(control)
    worker = container(
        site,
        "mailbox",
        "application",
        ["python3", "-IBu", "/opt/pilot/examples/pilot/worker.py"],
        [
            "--root",
            "/mail/source",
            "--adapter",
            "/adapter/socket",
            "--timezone",
            site.s["node"]["timezone"],
            "--inference",
            site.s["models"]["background"],
        ],
        memory=768,
        request=48,
    )
    env(
        worker,
        HOME="/tmp",
        TZ=site.s["node"]["timezone"],
        MRASSISTANT_DATA_DIR="/mail/source",
    )
    if site.s["mail"]["primary"] != "active":
        worker["args"].append("--primary-disabled")
    mount(worker, "worker-tmp", "/tmp")
    mount(worker, "adapter", "/adapter")
    mount(worker, "mail", "/mail")
    w.run.append(worker)
    import mail

    mail.attach(w, control, worker)
    import connectors

    connectors.attach(w, control, worker)
    import task_mirror

    task_mirror.attach(w, control)
    import observer

    observer.attach(w, worker)
    import models

    models.attach(w, control, worker)
    import sessions

    sessions.attach(w, control, cfg)
    yield from w.objects
    yield from gw.backend(cfg, "state", w.deployment())
