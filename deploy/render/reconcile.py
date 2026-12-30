"""Plan, dry-run, journal and reconcile without taking ownership of other installations."""

from copy import deepcopy
import secrets
import boundaries
from uuid import uuid4

from render import render, key
from workloads import OWNER, HASH
from site_config import inspect_tls
from store import atomic, obj, digest, need


GROUPS = {
    "Deployment": "apps/v1",
    "NetworkPolicy": "networking.k8s.io/v1",
    "StorageClass": "storage.k8s.io/v1",
    **{
        k: "rbac.authorization.k8s.io/v1"
        for k in ("ClusterRoleBinding", "ClusterRole", "RoleBinding", "Role")
    },
    **{
        k: "admissionregistration.k8s.io/v1"
        for k in ("ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding")
    },
}


def skeleton(ident):
    kind, ns, name = ident.split("/")
    return dict(
        apiVersion=GROUPS.get(kind, "v1"),
        kind=kind,
        metadata=dict(name=name, **({"namespace": ns} if ns != "-" else {})),
    )


def tracked(site, kube, keys):
    keys = list(keys)
    result = {}
    for i in range(0, len(keys), 64):
        result.update(kube.lookup({k: skeleton(k) for k in keys[i : i + 64]}))
    for k in keys:
        v = result.get(k)
        if v is None and site.state.get("deleting") == k:
            site.state["objects"].pop(k)
            site.state.pop("deleting")
            site.save()
            continue
        check_record(site, k, v)
    return result


def drop(site, kube, resource):
    ident = key(resource)
    check_record(site, ident, resource)
    site.state["deleting"] = ident
    site.save()
    kube.remove(resource)
    site.state["objects"].pop(ident)
    site.state.pop("deleting")
    site.save()


def retirement(site, kube, desired):
    stale = {
        k
        for k in site.state["objects"]
        if k not in desired and not k.startswith("PersistentVolumeClaim/")
    }
    # A deactivated provider or optional service must not keep running. Never
    # infer loss of a cluster boundary or a retained claim from a config edit.
    need(
        all(
            k.split("/")[0]
            in (
                "Deployment",
                "ServiceAccount",
                "NetworkPolicy",
                "Service",
                "ConfigMap",
                "Secret",
            )
            for k in stale
        ),
        "Removing a storage or session boundary requires an explicit migration. Keep the fleet on hold.",
    )
    return tracked(site, kube, sorted(stale))


def fresh_probe(site):
    import probe, time

    p = site.state.get("probe", {})
    need(
        p.get("method") == "userns-v2"
        and p.get("binding") == probe.binding(site)
        and p.get("operator")
        and 0 <= time.time() - p["at"] <= 72 * 3600,
        "Run probe --execute on this target before initial installation or first session enrollment",
    )


def normalized(data):
    x = deepcopy(data)
    x.pop("status", None)
    m = x["metadata"]
    annotations = m.get("annotations", {})
    for k in (
        "deployment.kubernetes.io/revision",
        "volume.kubernetes.io/selected-node",
        "volume.beta.kubernetes.io/storage-provisioner",
        "volume.kubernetes.io/storage-provisioner",
        "pv.kubernetes.io/bind-completed",
        "pv.kubernetes.io/bound-by-controller",
    ):
        annotations.pop(k, None)
    x["metadata"] = {
        k: m[k] for k in ("name", "namespace", "labels", "annotations") if k in m
    }
    if x["kind"] == "PersistentVolumeClaim":
        x["spec"].pop("volumeName", None)
    return digest(x)


def omitted_default(k, v):
    # Kubernetes omits explicit zero values on these API fields even when
    # supplied by a client. Never relax a requested true read-only mount.
    return (
        (k == "readOnly" and v is False)
        or (
            k
            in (
                "ingress",
                "egress",
                "env",
                "args",
                "volumeMounts",
                "volumes",
                "subjects",
                "initContainers",
                "ports",
                "resourceNames",
            )
            and v == []
        )
        or (k == "apiGroup" and v == "")
    )


def contains(want, found):
    if isinstance(want, dict):
        return isinstance(found, dict) and all(
            (k not in found and omitted_default(k, v)) or contains(v, found.get(k))
            for k, v in want.items()
        )
    if isinstance(want, list):
        return (
            isinstance(found, list)
            and len(want) == len(found)
            and all(contains(v, w) for v, w in zip(want, found))
        )
    return want == found


def check_record(site, identity, live):
    record = site.state["objects"].get(identity)
    if not record:
        need(
            live is None,
            "Existing resource has no ownership receipt. Refusing adoption of "
            + identity,
        )
        return
    need(
        live is not None,
        "Missing recorded resource. Restore the installation before continuing · "
        + identity,
    )
    m = live["metadata"]
    need(
        m["uid"] == record["uid"]
        and m.get("labels", {}).get(OWNER) == site.ids["marker"]
        and not m.get("deletionTimestamp"),
        "Object identity changed · " + identity,
    )
    need(normalized(live) == record["live"], "Unreviewed cluster drift · " + identity)
    if record.get("volume"):
        need(
            record["volume"] == live["spec"].get("volumeName"),
            "Bound storage changed · " + identity,
        )


def receipt(result):
    m = result["metadata"]
    r = {"uid": m["uid"], "hash": m["annotations"][HASH], "live": normalized(result)}
    if result["kind"] == "PersistentVolumeClaim" and result["spec"].get("volumeName"):
        r["volume"] = result["spec"]["volumeName"]
    return r


def record_pvs(site, kube, *, allow_vacant=False):
    for ident, r in site.state["objects"].items():
        kind, ns, name = ident.split("/")
        if kind != "PersistentVolumeClaim":
            continue
        claim = kube.get(kind, name, ns)
        check_record(site, ident, claim)
        volume = claim["spec"].get("volumeName")
        if not volume and allow_vacant and not r.get("volume"):
            continue
        need(volume, "Pending volume · " + ident)
        pv = kube.get("pv", volume)
        need(
            pv
            and pv["spec"]["persistentVolumeReclaimPolicy"] == "Retain"
            and pv["spec"]["claimRef"]["uid"] == r["uid"],
            "Volume retention or binding mismatch · " + ident,
        )
        uid = pv["metadata"]["uid"]
        need(r.get("pv", uid) == uid, "Replaced backing volume · " + ident)
        r.update(volume=volume, pv=uid)
    site.save()


def snapshot(site, kube, desired):
    actual = kube.lookup(desired)
    pending = site.state.get("pending")
    if pending:
        ident = pending["key"]
        found = actual.get(ident)
        if (
            found
            and found["metadata"].get("annotations", {}).get("mrassistant.io/operation")
            == pending["nonce"]
        ):
            need(
                ident in desired
                and contains(desired[ident], found)
                and pending["desired"]
                == desired[ident]["metadata"]["annotations"][HASH],
                "Resume with the exact interrupted inputs · " + ident,
            )
            boundaries.admitted(desired[ident], found)
            site.state["objects"][ident] = receipt(found)
            site.state.pop("pending")
            site.save()
    delta = {}
    for ident, x in desired.items():
        current = actual.get(ident)
        check_record(site, ident, current)
        if not current:
            delta[ident] = "create"
        elif current["metadata"]["annotations"][HASH] != x["metadata"]["annotations"][
            HASH
        ] or (
            x["kind"] == "Deployment"
            and current["spec"]["replicas"] != x["spec"]["replicas"]
        ):
            need(
                x["kind"]
                not in (
                    "Namespace",
                    "PersistentVolumeClaim",
                    "StorageClass",
                    "Secret",
                    "ConfigMap",
                ),
                "Immutable resource changed. Use a migration or rotation · " + ident,
            )
            delta[ident] = "replace"
    return delta, actual


def mutation(data, actual):
    x = deepcopy(data)
    if actual:
        m = actual["metadata"]
        x["metadata"].update(uid=m["uid"], resourceVersion=m["resourceVersion"])
        if x["kind"] == "Service":
            for k in ("clusterIP", "clusterIPs", "ipFamilies", "ipFamilyPolicy"):
                if k in actual["spec"]:
                    x["spec"].setdefault(k, actual["spec"][k])
    return x


def preflight(site, kube):
    import observer

    observer.preflight(site, kube)
    inspect_tls(site.base, site.s)
    kube.check(site, verbose=False)
    return render(site)


def storage_gib(size):
    return int(size[:-2]) / (1024 if size.endswith("Mi") else 1)


def plan(site, kube):
    import compatibility

    migration = compatibility.check(site, planning=True)
    desired = preflight(site, kube)
    changes, actual = snapshot(site, kube, desired)
    boundaries.exclusive(site, kube)
    retired = retirement(site, kube, desired)
    created = {
        desired[k]["metadata"]["name"]
        for k, v in changes.items()
        if k.startswith("Namespace/") and v == "create"
    }
    review = {}
    for k, v in changes.items():
        x = desired[k]
        available = x["metadata"].get("namespace") not in created
        if available:
            boundaries.admitted(x, kube.write(v, mutation(x, actual.get(k)), dry=True))
        review[k] = {
            "op": v,
            "check": "validated" if available else "after namespace creation",
        }
    before = site.state.get("schema", 0)
    version = site.release.data
    need(
        before <= version["schema"],
        "A newer database cannot be downgraded by applying older templates",
    )
    s = site.s
    report = dict(
        cluster=site.ids["cluster"],
        install=site.install,
        node=s["node"]["name"],
        version=version["version"],
        release=site.release.id,
        inputs=digest(site.inputs()),
        desired=digest(
            {k: x["metadata"]["annotations"][HASH] for k, x in desired.items()}
        ),
        migrations=[before, version["schema"]],
        changes=review,
        retire={k: site.state["objects"][k]["uid"] for k in retired},
        previous={
            k: dict(uid=v["uid"], hash=v["hash"])
            for k, v in site.state["objects"].items()
        },
        features=dict(
            mail=s["mail"]["primary"],
            strictContexts=s["strictContexts"],
            secondary=len(s["mail"]["extra"]),
            fetchmail=s["mail"]["fetchmail"],
            emailMe=s["mail"]["emailMe"],
            smtp=s["mail"]["smtp"],
            todoist=s["todoist"],
            seen=s["mail"]["writeSeen"],
            inference=s["models"]["background"],
            embeddings=s["models"]["embeddings"],
            sessions=s["sessions"],
            git=s["git"]["mode"],
        ),
    )
    token = digest(report)[:16]
    atomic(site.base / "plan.json", report)
    print(
        "Release",
        version["version"],
        version["platform"],
        "· node",
        report["node"],
        "· cluster",
        report["cluster"],
    )
    print(
        "Storage",
        sum(
            storage_gib(x["spec"]["resources"]["requests"]["storage"])
            for x in desired.values()
            if x["kind"] == "PersistentVolumeClaim"
        ),
        "GiB requested · migrations",
        before,
        "→",
        version["schema"],
    )
    print("Capabilities", report["features"])
    print("No host configuration changes. Desktop TLS is routed separately.")
    if s["sessions"]["providers"]:
        print(
            "Cluster-wide admission and limited RBAC for context provisioning. Terminals can use the public Internet."
        )
        if not s["sessions"]["launchHold"]:
            print(
                "Authenticated providers may receive selected context information when a session opens."
            )
        if s["git"]["mode"] in ("review", "automatic"):
            print(
                "Private repositories and permanent writer assignments enabled · push policy",
                s["git"]["mode"],
            )
    if s["mail"]["primary"] != "disabled":
        print(
            "Pull the full INBOX. Remote Seen writes",
            "for new decisions" if s["mail"]["writeSeen"] else "off",
        )
    print("Changed deployments restart. Retiring a service preserves its data claims.")
    for name in retired:
        print("  retire ", name)
    for k, v in review.items():
        print(f"  {v['op']:7s} {k} ({v['check']})")
    print(len(changes) + len(retired), "changes · review", site.base / "plan.json")
    if migration:
        verb = (
            "rollback"
            if site.state.get("previous", {}).get("release") == site.release.id
            else "upgrade"
        )
        print(
            "Back up the stopped installation. Use",
            verb,
            "--backup DIRECTORY --plan",
            token,
        )
    elif site.state.get("recovering"):
        print("Apply the reviewed recovery with restore --plan", token)
    elif site.state.get("mode") == "stopped":
        print(
            "Apply the reviewed changes with upgrade --backup DIRECTORY --plan", token
        )
    else:
        print("Apply the reviewed plan with apply --plan", token)
    return token


def authorize(site, kube, token):
    reviewed = obj(site.base / "plan.json")
    need(
        secrets.compare_digest(digest(reviewed)[:16], token),
        "Incorrect plan identifier",
    )
    desired = preflight(site, kube)
    need(
        reviewed["inputs"] == digest(site.inputs())
        and reviewed["desired"]
        == digest({k: x["metadata"]["annotations"][HASH] for k, x in desired.items()}),
        "Configuration, credentials, cluster or release changed. Run plan again.",
    )
    delta, actual = snapshot(site, kube, desired)
    boundaries.exclusive(site, kube)
    retiring = retirement(site, kube, desired)
    for k, resource in retiring.items():
        need(
            reviewed.get("retire", {}).get(k) == resource["metadata"]["uid"],
            "Re-plan before retiring " + k,
        )
    for k, v in delta.items():
        need(
            reviewed["changes"].get(k, {}).get("op") == v, "Plan no longer covers " + k
        )
        if v == "replace":
            record = site.state["objects"][k]
            need(
                reviewed["previous"][k] == dict(uid=record["uid"], hash=record["hash"]),
                "Changed receipt · " + k,
            )
    return desired, delta, actual


def write(site, kube, verb, x, old):
    ident = key(x)
    change = mutation(x, old)
    nonce = str(uuid4())
    change["metadata"]["annotations"]["mrassistant.io/operation"] = nonce
    site.state["pending"] = {
        "key": ident,
        "nonce": nonce,
        "desired": x["metadata"]["annotations"][HASH],
    }
    site.save()
    result = kube.write(verb, change)
    need(
        result["metadata"]["annotations"]["mrassistant.io/operation"] == nonce,
        "Unexpected admission result · " + ident,
    )
    boundaries.admitted(x, result)
    site.state["objects"][ident] = receipt(result)
    site.state.pop("pending")
    site.save()


def apply(site, kube, token, *, upgrade=False, offline=False, rollback=False):
    import compatibility

    changing = compatibility.check(site, rollback=rollback)
    need(
        not changing or upgrade,
        "Use a stopped installation and verified backup for a release change",
    )
    need(
        not site.state.get("git_rotation")
        and not site.state.get("issuer_rotation")
        and not site.state.get("helpers"),
        "Finish the interrupted maintenance operation first",
    )
    desired, changes, actual = authorize(site, kube, token)
    retiring = retirement(site, kube, desired)
    need(
        not site.state.get("removal") and not site.state.get("removed"),
        "Finish the interrupted removal",
    )
    need(
        offline == bool(site.state.get("recovering")),
        "Use restore for an installation under recovery",
    )
    if not site.state.get("schema") or any(
        k.startswith("Namespace/") and k.endswith("/mrassistant-sessions")
        for k in changes
    ):
        fresh_probe(site)
    if site.state.get("schema") and site.release.data["schema"] > site.state["schema"]:
        need(upgrade, "A schema migration requires a verified backup and upgrade")
    need(
        offline or upgrade or site.state.get("mode", "running") == "running",
        "Use resume or upgrade on a stopped installation",
    )

    def stage(x):
        kind = x["kind"]
        if kind == "Namespace":
            return 0
        if kind in ("RoleBinding", "ClusterRoleBinding", "Role", "ClusterRole"):
            return 2
        if kind == "Deployment":
            return 3
        return 1

    if not (upgrade or offline) and any(
        k.startswith("Deployment/") for k in [*changes, *retiring]
    ):
        from maintenance import activity

        state = actual.get("Deployment/mrassistant-state/mrassistant-pilot")
        if state and state.get("status", {}).get("readyReplicas"):
            busy = activity(kube)
            need(
                not any(
                    busy[k] for k in ("sessions", "claimed", "sending", "inference")
                ),
                "Close sessions and wait for outstanding work before restarting services",
            )
    if offline:
        for x in desired.values():
            if x["kind"] == "Deployment":
                x["spec"]["replicas"] = 0
    for name, x in retiring.items():
        if x["kind"] == "Deployment":
            print("retire", name, flush=True)
            drop(site, kube, x)
    for level in range(4):
        if level == 2:
            boundaries.exclusive(site, kube)
        if level == 2 and site.s["sessions"]["providers"]:
            import sessions

            sessions.verify_admission(kube, desired)
        group = [k for k in changes if stage(desired[k]) == level]
        for k in group:
            boundaries.admitted(
                desired[k],
                kube.write(changes[k], mutation(desired[k], actual.get(k)), dry=True),
            )
        for k in group:
            x = desired[k]
            print(changes[k], k, flush=True)
            write(site, kube, changes[k], x, actual.get(k))
            if (
                upgrade
                and x["kind"] == "Deployment"
                and x["metadata"]["name"] in ("mrassistant-pilot", "private-frontend")
            ):
                kube.rollout(x)
    for x in desired.values():
        if x["kind"] == "Deployment" and x["spec"]["replicas"]:
            kube.rollout(x)
    for name, x in retiring.items():
        if x["kind"] != "Deployment":
            drop(site, kube, x)
    record_pvs(site, kube, allow_vacant=offline)
    if offline:
        site.state["mode"] = "restoring"
        site.state["offline_ready"] = True
        site.save()
        print("Storage and policies staged with all services stopped.")
        return
    compatibility.replace(site)
    site.state.pop("fence", None)
    site.state.pop("upgrading", None)
    site.state.update(
        mode="running",
        schema=site.release.data["schema"],
        release=site.release.id,
        versionName=site.release.data["version"],
    )
    site.save()
    atomic(site.base / "bundle", str(site.directory.resolve()).encode())
    atomic(
        site.base / "last-applied.json", dict(release=site.release.data, site=site.s)
    )
    print(
        "Applied",
        len(changes) + len(retiring),
        "changes. Run verify after routing the private frontend.",
    )
    site.connection()
