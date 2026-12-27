"""One disposable restricted Pod per namespace. No host paths, API token or service."""

import contextlib
import copy
import json
import subprocess
from uuid import uuid4

from workloads import (
    STATE,
    FRONT_APP,
    APP,
    PG,
    SOCKET,
    ITEM,
    OWNER,
    container,
    mount,
    empty,
    env,
    pvc,
    exec_probe,
)
from store import DEPLOY, need
from maintenance import deployments


class Helper:
    def __init__(self, site, kube, ns, uid=1004):
        self.site = site
        self.kube = kube
        self.ns = ns
        self.name = "snapshot-" + uuid4().hex[:16]
        self.pod = dict(
            automountServiceAccountToken=False,
            enableServiceLinks=False,
            restartPolicy="Never",
            nodeSelector={"kubernetes.io/hostname": site.s["node"]["name"]},
            securityContext=dict(
                runAsNonRoot=True,
                fsGroup=uid,
                fsGroupChangePolicy="OnRootMismatch",
                seccompProfile={"type": "RuntimeDefault"},
            ),
            volumes=[],
            containers=[],
            terminationGracePeriodSeconds=25,
        )

    def resource(self):
        return ITEM(
            "Pod",
            self.ns,
            self.name,
            labels={OWNER: self.site.ids["marker"], "app": "mrassistant-snapshot"},
            spec=self.pod,
        )

    def start(self):
        item = self.resource()
        created = self.kube.write("create", item)
        self.uid = created["metadata"]["uid"]
        self.site.state.setdefault("helpers", {})[self.name] = [self.ns, self.uid]
        self.site.save()

    def ready(self):
        self.kube.cmd(
            "wait",
            "-n",
            self.ns,
            "--for=condition=Ready",
            "pod/" + self.name,
            "--timeout=150s",
            "--request-timeout=160s",
            timeout=170,
        )

    def close(self):
        existing = self.kube.get("pod", self.name, self.ns)
        if existing:
            need(
                existing["metadata"]["uid"] == self.uid,
                "Unexpected backup Pod identity",
            )
            self.kube.remove(existing, grace=5)
        self.site.state["helpers"].pop(self.name, None)
        self.site.save()

    def exec(self, *cmd, stdin=False):
        return [
            *self.kube.exe,
            "--request-timeout=0",
            "exec",
            "-n",
            self.ns,
            self.name,
            *(["-i"] if stdin else []),
            "--",
            *cmd,
        ]

    def run(self, *cmd, raw=None):
        p = subprocess.run(
            self.exec(*cmd, stdin=raw is not None),
            input=raw or b"",
            capture_output=True,
            timeout=600,
        )
        need(p.returncode == 0, "Offline volume or database check failed in " + self.ns)
        return p.stdout

    @contextlib.contextmanager
    def open(self):
        self.start()
        try:
            self.ready()
            yield self
        finally:
            self.close()


def cleanup(site, kube):
    for name, (ns, uid) in list(site.state.get("helpers", {}).items()):
        x = Helper(site, kube, ns)
        x.name = name
        x.uid = uid
        x.close()


class Pg(Helper):
    def __init__(self, site, kube, ns, *, mode):
        super().__init__(site, kube, ns)
        self.db = PG if ns == STATE else "hydra"
        self.mode = mode
        if mode == "verify":
            pg = container(
                site,
                "postgres",
                "postgres",
                uid=999,
                memory=384,
                request=64,
                args=[
                    "postgres",
                    "-c",
                    "listen_addresses=",
                    "-c",
                    "shared_buffers=32MB",
                    "-c",
                    "log_min_error_statement=panic",
                ],
                readinessProbe=exec_probe(
                    "sh",
                    "-ec",
                    'test "$(cat /proc/1/comm)" = postgres && exec pg_isready -U postgres -d "$POSTGRES_DB"',
                    period=2,
                ),
            )
            env(
                pg,
                POSTGRES_DB=self.db,
                PGDATA="/var/lib/postgresql/data/main",
                POSTGRES_HOST_AUTH_METHOD="trust",
            )
            for name, path in [
                ("db", "/var/lib/postgresql/data"),
                ("pg", SOCKET),
                ("pg-temp", "/tmp"),
            ]:
                self.pod["volumes"].append(
                    dict(name=name, **empty("16Gi" if name == "db" else "96Mi"))
                )
                mount(pg, name, path)
        else:
            d = deployments(site, kube)[ns, APP if ns == STATE else FRONT_APP]
            spec = d["spec"]["template"]["spec"]
            pg = copy.deepcopy(
                next(c for c in spec["initContainers"] if c["name"] == "postgres")
            )
            allow = {v["name"] for v in pg["volumeMounts"]}
            self.pod["volumes"] = [v for v in spec["volumes"] if v["name"] in allow]
            pg.pop("restartPolicy", None)
            pg.pop("startupProbe", None)
            pg["readinessProbe"] = exec_probe(
                "sh",
                "-ec",
                'test "$(cat /proc/1/comm)" = postgres && exec pg_isready -U postgres -d "$POSTGRES_DB"',
                period=2,
            )
            pg["args"] = [
                "postgres",
                "-c",
                "listen_addresses=",
                "-c",
                "shared_buffers=32MB",
                "-c",
                "log_min_error_statement=panic",
            ]
            check = (
                "test -s /db/main/PG_VERSION"
                if mode == "backup"
                else "test ! -e /db/main || test -s /db/main/PG_VERSION"
                if mode == "retry"
                else "test ! -e /db/main"
            )
            guard = container(
                site, "check-data", "postgres", ["sh", "-ec", check], uid=999
            )
            mount(guard, "db", "/db", True)
            self.pod["initContainers"] = [guard]
        self.pod["containers"].append(pg)

    @staticmethod
    def command(*cmd):
        return [
            "sh",
            "-ec",
            'export PGPASSWORD="$POSTGRES_PASSWORD"; exec "$@"',
            "sh",
            *cmd,
        ]

    def sql(self, sql):
        return (
            self.run(
                *self.command(
                    "psql",
                    "-X",
                    "-qAt",
                    "-U",
                    "postgres",
                    "-d",
                    self.db,
                    "-v",
                    "ON_ERROR_STOP=1",
                ),
                raw=sql.encode(),
            )
            .decode()
            .strip()
        )

    def integrity(self):
        # Sorting row digests ignores physical heap order and includes duplicates.
        # Only the final per-table aggregates leave the database container.
        data = self.sql(r"""SET TIME ZONE 'UTC';
          SET bytea_output='hex';
          SELECT format($cmd$SELECT json_build_array(%L,count(*),
                   encode(sha256(coalesce(string_agg(h,''::bytea ORDER BY h),''::bytea)),'hex'))
                 FROM (SELECT sha256(convert_to(to_jsonb(t)::text,'UTF8')) h FROM %I.%I t) r$cmd$,
                 schemaname||'.'||tablename,schemaname,tablename)
          FROM pg_tables WHERE schemaname IN ('public','pilot') ORDER BY 1
          \gexec
        """)
        return {k: (n, h) for k, n, h in map(json.loads, data.splitlines())}

    def inventory(self):
        tables = self.integrity()
        return (
            {k: n for k, (n, _) in tables.items()},
            {k: h for k, (_, h) in tables.items()},
        )

    def verify(self, inventory):
        counts, fingerprints = self.inventory()
        need(
            counts == inventory["databases"][self.ns],
            "Restored database counts differ · " + self.ns,
        )
        need(
            fingerprints == inventory["fingerprints"][self.ns],
            "Restored database contents differ · " + self.ns,
        )
        return len(counts)

    def dump(self):
        return self.exec(
            *self.command("pg_dump", "-Fc", "-U", "postgres", "-d", self.db)
        )

    def restore(self):
        if self.mode == "verify":
            self.sql(
                "CREATE ROLE pilot_owner; CREATE ROLE pilot_runtime; CREATE ROLE mra_issuer;"
            )
        else:
            core = self.site.core

            def role(name, key):
                password = core[key]
                need(
                    password.isascii()
                    and all(v.isalnum() or v in "-_" for v in password),
                    "Invalid database credential",
                )
                if not self.sql("SELECT 1 FROM pg_roles WHERE rolname='" + name + "';"):
                    self.sql(
                        "CREATE ROLE " + name + " LOGIN PASSWORD '" + password + "';"
                    )

            if self.ns == STATE:
                role("pilot_owner", "migrator")
                role("pilot_runtime", "runtime")
            else:
                role("mra_issuer", "issuer-db")
        return self.exec(
            *self.command(
                "pg_restore",
                "--exit-on-error",
                "--single-transaction",
                "--clean",
                "--if-exists",
                "-U",
                "postgres",
                "-d",
                self.db,
            ),
            stdin=True,
        )


class Files(Helper):
    def __init__(self, site, kube, ns, volumes, restore=False, uid=1004):
        super().__init__(site, kube, ns, uid)
        c = container(
            site,
            "files",
            "application",
            ["/usr/bin/tini", "--", "sleep", "7200"],
            uid=uid,
            memory=384,
        )
        self.pod["containers"].append(c)
        for i, v in enumerate(volumes):
            self.pod["volumes"].append(dict(name=f"claim-{i}", **pvc(v)))
            mount(c, f"claim-{i}", "/data/" + v, not restore)
        self.script = (DEPLOY / "operations/tree.py").read_text()

    def tree(self, volume, restore=False):
        return self.exec(
            "python3",
            "-IB",
            "-c",
            self.script,
            "unpack" if restore else "pack",
            "/data/" + volume,
            stdin=restore,
        )
