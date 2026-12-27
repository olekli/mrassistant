"""Remove only receipted objects. Retain the physical storage in both modes."""

from pathlib import Path

from store import obj, need, read, atomic, digest
from render import key
from reconcile import check_record, tracked
from maintenance import stopped
from snapshot import authenticate, read_operator
import workspace_store as ws


def options(command):
    p = command(
        "uninstall", "Preview removal from a stopped installation. Retain all data"
    )
    p.add_argument("--backup", required=True, type=Path)
    p.add_argument("--identity", required=True, type=Path)
    p.add_argument(
        "--release-claims",
        action="store_true",
        help="Also unbind retained volumes and remove empty namespaces",
    )
    p.add_argument(
        "--confirm", help="Installation UUID and exact removal preview token"
    )


def permitted(thing, release):
    k, ns, name = thing.split("/")
    if release:
        return True
    if k in (
        "PersistentVolumeClaim",
        "Namespace",
        "StorageClass",
        "ValidatingAdmissionPolicy",
        "ValidatingAdmissionPolicyBinding",
        "ResourceQuota",
    ):
        return False
    if k == "NetworkPolicy" and (
        name in ("isolate", "isolation") or ns.startswith("mra-ws-")
    ):
        return False
    return True


def binding(kube, obj, prev):
    name = obj["spec"].get("volumeName")
    need(name == prev.get("volume"), "Volume binding changed")
    if not name:
        return None
    data = kube.get("pv", name)
    spec = data["spec"]
    need(
        data["metadata"]["uid"] == prev["pv"]
        and not data["metadata"].get("deletionTimestamp")
        and spec["persistentVolumeReclaimPolicy"] == "Retain"
        and spec["claimRef"]["uid"] == obj["metadata"]["uid"],
        "Backing volume changed or no longer retained",
    )
    return dict(
        name=name,
        uid=prev["pv"],
        node=spec.get("local", spec.get("hostPath", {})).get("path"),
    )


def priority(k):
    kind = k.split("/")[0]
    return {
        "Deployment": 0,
        "RoleBinding": 1,
        "ClusterRoleBinding": 1,
        "Service": 2,
        "PersistentVolumeClaim": 5,
        "Namespace": 6,
        "StorageClass": 7,
        "ValidatingAdmissionPolicyBinding": 8,
        "ValidatingAdmissionPolicy": 9,
    }.get(kind, 3)


def preview(site, kube, args, index):
    stopped(site, kube)
    known = tracked(site, kube, site.state["objects"])
    entries = dict(site.state["objects"])
    inventory = read_operator(args.backup, args.identity)
    rows = inventory.get("workspaces", [])
    if rows:
        templates = ws.declarations(site, kube)
        for row in rows:
            if "observed" not in row:
                continue
            specs = {
                k: v for k, _, v in ws.provisioner.render(templates, row["workspace"])
            }
            observed = ws.identities(kube, specs, row["observed"])
            for name, resource in specs.items():
                entry = key(resource)
                known[entry] = resource
                entries[entry] = dict(
                    uid=observed[name]["identity"],
                    dynamic=True,
                    volume=observed[name].get("volume"),
                    pv=observed[name].get("pv"),
                )
        known.update(
            kube.lookup({k: v for k, v in known.items() if entries[k].get("dynamic")})
        )
    data = {}
    for k, v in known.items():
        if v["kind"] == "PersistentVolumeClaim":
            info = binding(kube, v, entries[k])
            if info:
                data[k] = info
        elif v["kind"] == "Namespace":
            need(
                not kube.json("get", "pods", "-n", v["metadata"]["name"])["items"],
                "Occupied namespace · " + k,
            )
    return dict(
        install=site.ids["marker"],
        backup=digest(index),
        release=args.release_claims,
        retained=data,
        entries={
            k: entries[k]
            for k in sorted(entries, key=lambda k: (priority(k), k))
            if permitted(k, args.release_claims)
        },
    )


def assert_empty(kube, ns):
    # Avoid a cascading delete of an extension, unrelated Secret or a workload
    # installed after the plan. Fail closed if API discovery is incomplete.
    api = kube.cmd(
        "api-resources", "--verbs=list", "--namespaced", "-o", "name", timeout=60
    )
    need(not api.stderr, "Resolve API discovery warnings before deleting namespaces")
    names = sorted(
        {
            n
            for n in api.stdout.decode().splitlines()
            if n.split(".")[0] != "events" and "/" not in n
        }
    )
    need("pods" in names and "secrets" in names, "Incomplete resource discovery")
    for step in range(0, len(names), 25):
        resources = ",".join(names[step : step + 25])
        present = kube.cmd(
            "get", resources, "-n", ns, "-o", "name", "--ignore-not-found", timeout=90
        )
        unexpected = set(present.stdout.decode().splitlines()) - {
            "serviceaccount/default",
            "configmap/kube-root-ca.crt",
        }
        need(
            not unexpected,
            "Namespace contains unrelated objects. Inspect "
            + ns
            + " before completing removal.",
        )


def run(site, kube, args):
    index = authenticate(args.backup, read(site.base / "backup.pub"))
    tag = digest(index)
    last = site.state.get("backup", {})
    need(
        last.get("verified")
        and last.get("id") == tag
        and last.get("fence") == site.state.get("fence")
        and index["install"] == site.install
        and not site.state.get("removed"),
        "Verify a fresh backup of this stopped installation first",
    )
    target = site.base / "retained.json"
    if not site.state.get("removal"):
        proposal = preview(site, kube, args, index)
        atomic(target, proposal)
    else:
        proposal = obj(target)
        need(
            proposal["release"] == args.release_claims
            and proposal["backup"] == tag
            and digest(proposal) == site.state["removal"]["digest"],
            "Continue with the original removal and backup",
        )
    token = site.ids["marker"] + "-" + digest(proposal)[:16]
    print(
        "Keep", len(proposal["retained"]), "backing volumes and paths listed in", target
    )
    print(
        "Desktop mirrors, private backups, credentials, repositories, operator files and host routes remain."
    )
    if args.release_claims:
        print(
            "Release all bound and unbound claims. Reuse will require a verified restore."
        )
    else:
        print(
            "Keep claims, storage class, isolated namespaces and workspace admission protections."
        )
    if not args.confirm:
        print(
            "Review the",
            len(proposal["entries"]),
            "objects then repeat with --confirm",
            token,
        )
        return
    need(args.confirm == token, "Installation or removal request changed")
    record = site.state.setdefault("removal", dict(digest=digest(proposal), done=[]))
    site.save()
    for ident, row in sorted(
        proposal["entries"].items(), key=lambda i: (priority(i[0]), i[0])
    ):
        if ident in record["done"]:
            continue
        kind, ns, name = ident.split("/")
        live = kube.get(kind, name, None if ns == "-" else ns)
        if live:
            need(live["metadata"]["uid"] == row["uid"], "Resource replaced · " + ident)
            if not row.get("dynamic"):
                check_record(site, ident, live)
            if kind == "PersistentVolumeClaim":
                need(
                    binding(kube, live, row) == proposal["retained"].get(ident),
                    "Retention evidence changed",
                )
            if kind == "Namespace":
                assert_empty(kube, name)
            record["pending"] = ident
            site.save()
            kube.remove(live)
        else:
            need(record.get("pending") == ident, "Resource disappeared · " + ident)
        record["done"].append(ident)
        record.pop("pending", None)
        site.state["objects"].pop(ident, None)
        site.save()
    for item in proposal["retained"].values():
        v = kube.get("pv", item["name"])
        need(
            v
            and v["metadata"]["uid"] == item["uid"]
            and not v["metadata"].get("deletionTimestamp"),
            "Retained volume missing",
        )
    site.state.update(mode="removed", removed=True)
    site.save()
    print(
        "Removed application services. Verified the retained storage objects. Disable the host socket and revoke any old provider and forge access."
    )
