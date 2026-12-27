"""Offline context volume inventory. The manager, terminals and provisioner are stopped."""

import json
import re

from store import DEPLOY, Error, need, encode
from volumes import Helper
from render import key
from reconcile import check_record
from workloads import ITEM
from sessions import fleet, r
from mra_sessions import pod, provisioner
from mra_sessions.common import Fault

CLAIMS = ("workspace", "codex-history", "vibe-history")


class Archive(Helper):
    """The installer may start one isolated, inert container on one claim."""

    def __init__(self, site, kube, ns, claim, restore=False):
        super().__init__(site, kube, ns)
        need(
            claim in CLAIMS and re.fullmatch("mra-ws-[a-f0-9]{32}", ns),
            "Unknown session volume",
        )
        self.claim = claim
        self.pod.update(
            serviceAccountName="workspace",
            hostUsers=False,
            dnsPolicy="ClusterFirst",
            terminationGracePeriodSeconds=12,
            securityContext=dict(r.POD_SECURITY),
            volumes=[
                dict(
                    name="volume",
                    persistentVolumeClaim=dict(claimName=claim, readOnly=not restore),
                )
            ],
            containers=[
                dict(
                    name="archive",
                    image=site.release.refs["application"],
                    imagePullPolicy="Never",
                    securityContext=r.SECURE,
                    command=["/usr/bin/tini", "--", "sleep", "7200"],
                    workingDir="/data",
                    terminationMessagePath="/root/termination-log",
                    terminationMessagePolicy="File",
                    resources=dict(limits=pod.LIMITS, requests=pod.REQUESTS),
                    volumeMounts=[
                        dict(name="volume", mountPath="/data", readOnly=not restore)
                    ],
                )
            ],
        )
        self.script = (DEPLOY / "operations/tree.py").read_text()

    def resource(self):
        return ITEM(
            "Pod",
            self.ns,
            self.name,
            labels={"app": "mrassistant-archive", "provider": self.claim},
            spec=self.pod,
        )

    def start(self):
        need(
            self.site.state.get("probe", {}).get("operator") == self.kube.operator(),
            "Use the installer identity recorded in the verified cluster probe",
        )
        need(
            not self.kube.json("get", "pods", "-n", self.ns)["items"],
            "A context still has a Pod",
        )
        super().start()

    def tree(self, volume, restore=False):
        need(volume == self.claim, "Wrong claim")
        return self.exec(
            "python3",
            "-IB",
            "-c",
            self.script,
            "unpack" if restore else "pack",
            "/data",
            stdin=restore,
        )


def declarations(site, kube):
    ref = "Deployment/" + r.CONTROL + "/sessions-provisioner"
    x = kube.get("Deployment", "sessions-provisioner", r.CONTROL)
    check_record(site, ref, x)
    name = next(
        v["configMap"]["name"]
        for v in x["spec"]["template"]["spec"]["volumes"]
        if v["name"] == "policy"
    )
    source = kube.get("ConfigMap", name, r.CONTROL)
    check_record(site, "ConfigMap/" + r.CONTROL + "/" + name, source)
    return json.loads(source["data"]["provisioner.json"])["resources"]


def catalog(db):
    return json.loads(
        db.sql("""
      SELECT COALESCE(json_agg(json_build_object(
        'workspace',i.workspace,'generation',w.generation,'writer',g.writer,
        'tip',(SELECT tip FROM pilot.session_git j WHERE j.workspace=i.workspace AND j.state='recorded' ORDER BY created DESC LIMIT 1),
        'receipts',(SELECT json_object_agg(resource,json_build_object('identity',identity,'volume',volume))
               FROM pilot.workspace_resources z WHERE z.workspace=i.workspace))
        ORDER BY i.workspace),'[]') FROM pilot.workspace_intents i JOIN pilot.workspaces w USING(workspace)
        LEFT JOIN pilot.workspace_writers g USING(workspace);
    """)
    )


def identities(kube, specs, expected=None):
    live = kube.lookup({key(v): v for v in specs.values()})
    result = {}
    for name, spec in specs.items():
        current = live.get(key(spec))
        need(current, "Incomplete workspace. Finish enrollment first · " + key(spec))
        try:
            row = provisioner.inspect(spec, current, (expected or {}).get(name))
        except (Fault, KeyError, ValueError):
            raise Error("Workspace identity or template drift · " + key(spec)) from None
        volume = row.get("volume")
        if volume:
            pv = kube.get("pv", volume)
            need(
                pv
                and pv["spec"]["persistentVolumeReclaimPolicy"] == "Retain"
                and pv["spec"]["claimRef"]["uid"] == row["identity"]
                and not pv["metadata"].get("deletionTimestamp")
                and current.get("status", {}).get("phase") == "Bound",
                "Inconsistent workspace volume · " + key(spec),
            )
            row["pv"] = pv["metadata"]["uid"]
            old = (expected or {}).get(name, {})
            need(old.get("pv", row["pv"]) == row["pv"], "Volume UID changed")
        result[name] = row
    return result


def topology(site, kube, db):
    rows = catalog(db)
    if not rows:
        return rows
    template = declarations(site, kube)
    for row in rows:
        workspace = row["workspace"]
        specs = {
            name: spec for name, _, spec in provisioner.render(template, workspace)
        }
        receipts = row["receipts"]
        if not receipts:
            need(
                not kube.get("namespace", pod.namespace(workspace)),
                "Unrecorded workspace resources. Finish provisioning first.",
            )
            continue
        need(
            receipts.keys() == specs.keys(),
            "Incomplete inventory. Resume provisioning before backup.",
        )
        row["observed"] = identities(kube, specs, receipts)
        need(
            not kube.json("get", "pods", "-n", pod.namespace(workspace))["items"],
            "A workspace is still in use",
        )
    return rows


def bound(rows):
    for row in rows:
        for name in CLAIMS:
            if row.get("observed", {}).get(name, {}).get("volume"):
                yield pod.namespace(row["workspace"]), name


def adapt(site, kube, rows, parts, restore):
    """Recreate with the provisioner's actual RBAC. Keep empty delayed claims unbound."""
    if not rows:
        return {}
    template = declarations(site, kube)
    history = site.state.setdefault("workspace_restore", {})
    result = {}
    for row in rows:
        workspace = row["workspace"]
        ns = pod.namespace(workspace)
        if not row.get("observed"):
            need(not kube.get("namespace", ns), "Unowned namespace collision")
            continue
        seen = history.setdefault(workspace, {})
        specs = {}
        for name, _, spec in provisioner.render(template, workspace):
            specs[name] = spec
            if name in seen:
                continue
            if name == "namespace":
                need(
                    not kube.get("namespace", ns),
                    "Refusing a populated context destination",
                )
            obj = kube.json("--as", fleet.ACTOR, "create", "-f", "-", data=spec)
            seen[name] = dict(identity=obj["metadata"]["uid"])
            site.save()
        # Admission, network policy and UID checks must precede any mount.
        identities(kube, specs, seen)
        for claim in CLAIMS:
            if not row["observed"][claim].get("volume"):
                continue
            with Archive(site, kube, ns, claim, True).open() as job:
                restore(job, parts[ns, claim])
        result[workspace] = identities(kube, specs, seen)
        for name in CLAIMS:
            need(
                bool(row["observed"][name]["volume"])
                == bool(result[workspace][name]["volume"]),
                "Unexpected workspace binding",
            )
    return result


def receipt_sql(db, rows, observed):
    need(
        catalog(db)
        == [{k: v for k, v in row.items() if k != "observed"} for row in rows],
        "Workspace database differs from its paired volume inventory",
    )
    records = []
    for row in rows:
        workspace = row["workspace"]
        if workspace not in observed:
            continue
        for resource, rowid in observed[workspace].items():
            records.append(
                dict(
                    workspace=workspace,
                    resource=resource,
                    old=row["receipts"][resource]["identity"],
                    identity=rowid["identity"],
                    volume=rowid["volume"],
                )
            )
    if not records:
        return ""
    payload = encode(records).hex()
    return (
        """DO $receipt$ DECLARE n bigint; BEGIN WITH incoming AS (
      SELECT * FROM jsonb_to_recordset(convert_from(decode('"""
        + payload
        + """','hex'),'utf8')::jsonb)
        x(workspace uuid,resource text,old uuid,identity uuid,volume text)
      ), switched AS (
       UPDATE pilot.workspace_resources r SET identity=i.identity,volume=i.volume FROM incoming i
       WHERE i.workspace=r.workspace AND i.resource=r.resource AND r.identity=i.old RETURNING r.identity
      ) SELECT count(*) INTO n FROM switched;
      IF n <> """
        + str(len(records))
        + """ THEN RAISE EXCEPTION 'Workspace reconciliation failed'; END IF;
      END $receipt$;"""
    )
