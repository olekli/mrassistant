"""Stop producers before copying state. Never kill a session to make a backup."""

import copy
import json
import secrets
import subprocess
import time

from store import Error, need, atomic, obj, digest
from workloads import APP, STATE, FRONT, FRONT_APP, PG, OWNER, HASH
from reconcile import check_record, receipt, record_pvs, normalized, write
from render import key


def deployments(site, kube):
    objects = {}
    for ident in site.state["objects"]:
        kind, ns, name = ident.split("/")
        if kind == "Deployment":
            x = kube.get(kind, name, ns)
            check_record(site, ident, x or None)
            objects[(ns, name)] = x
    need(objects, "No installation to manage")
    return objects


def query(kube, sql):
    # Fixed SQL only. Never return operator credentials or user content.
    response = kube.cmd(
        "exec",
        "-n",
        STATE,
        "deployment/" + APP,
        "-c",
        "postgres",
        "--",
        "sh",
        "-ec",
        'export PGPASSWORD="$POSTGRES_PASSWORD"; exec psql -X -Atq -v ON_ERROR_STOP=1 -U postgres -d "$POSTGRES_DB" -c "$1"',
        "sh",
        sql,
    )
    return response.stdout.decode().strip()


def activity(kube):
    return json.loads(
        query(
            kube,
            """SELECT json_build_object(
        'sessions',(SELECT count(*) FROM pilot.sessions WHERE state<>'closed'),
        'approvals',(SELECT count(*) FROM pilot.session_reviews WHERE state='pending'),
        'claimed',(SELECT count(*) FROM pilot.session_reviews WHERE state='claimed'),
        'sending',(SELECT count(*) FROM pilot.drafts WHERE state IN ('queued','sending')),
        'uncertain',(SELECT count(*) FROM pilot.drafts WHERE state='unknown'),
        'skip_flags',(SELECT count(*) FROM pilot.flag_queue WHERE failure IS NOT NULL),
        'flags',(SELECT count(*) FROM pilot.flag_queue),
        'inference',(SELECT count(*) FROM pilot.model_calls WHERE finished_at IS NULL AND started_at>now()-interval '10 minutes'),
        'worker',coalesce(worker_checked>now()-interval '50 seconds',false),
        'blocked',(SELECT count(*) FROM jsonb_object_keys(coalesce(inference_blocked,'{}'::jsonb))),
        'held',(SELECT count(*) FROM pilot.sources WHERE failure IS NOT NULL AND NOT suppressed),
        'unknown_models',(SELECT count(*) FROM pilot.model_calls WHERE outcome='unknown' OR finished_at IS NULL),
        'last_scan',floor(extract(epoch from (now()-mail_checked)))::bigint,
        'deferred_flags',(SELECT count(*) FROM pilot.flag_queue WHERE failure IN ('duplicate','missing','recovery_review')),
        'session_waiters',(SELECT count(*) FROM pilot.session_demand WHERE expires>now()),
        'providers_fresh',(SELECT count(*) FROM pilot.session_providers WHERE checked>now()-interval '90 seconds'),
        'free_git_keys',(SELECT count(*) FROM pilot.workspace_writers WHERE state='spare'),
        'unfiled',(SELECT count(*) FROM pilot.sources WHERE NOT routed AND NOT suppressed),
        'imported', imported_at IS NOT NULL,
        'schema',(SELECT version FROM pilot.installation)
        ) FROM pilot.live""",
        )
    )


def scale(site, kube, x, target):
    ident = key(x)
    live = kube.get("deployment", x["metadata"]["name"], x["metadata"]["namespace"])
    check_record(site, ident, live)
    if live["spec"]["replicas"] != target:
        patch = {
            "metadata": {
                "resourceVersion": live["metadata"]["resourceVersion"],
                "uid": live["metadata"]["uid"],
            },
            "spec": {"replicas": target},
        }
        record = site.state["objects"][ident]
        site.state["scaling"] = dict(
            key=ident, target=target, uid=record["uid"], prior=record["live"]
        )
        site.save()
        changed = kube.json(
            "patch",
            "deployment",
            live["metadata"]["name"],
            "-n",
            live["metadata"]["namespace"],
            "--type=merge",
            "-p",
            json.dumps(patch),
        )
        live["spec"]["replicas"] = target
        need(
            normalized(live) == normalized(changed),
            "Unexpected change while scaling " + ident,
        )
        site.state["objects"][ident] = receipt(changed)
        site.state.pop("scaling")
        site.save()
    if target:
        kube.rollout(x)
    else:
        wait_empty(kube, x)


def wait_empty(kube, x):
    m = x["metadata"]
    label = ",".join(
        f"{k}={v}" for k, v in x["spec"]["selector"]["matchLabels"].items()
    )
    for _ in range(120):
        if not kube.json("get", "pods", "-n", m["namespace"], "-l", label)["items"]:
            return
        time.sleep(1)
    raise Error("Workload did not stop · " + m["name"])


def reconcile_scale(site, kube):
    r = site.state.get("scaling")
    if not r:
        return
    _, ns, name = r["key"].split("/")
    x = kube.get("deployment", name, ns)
    need(x and x["metadata"]["uid"] == r["uid"], "Workload disappeared during drain")
    prior = copy.deepcopy(x)
    prior["spec"]["replicas"] = 1 - r["target"]
    need(normalized(prior) == r["prior"], "Deployment changed during drain")
    site.state["objects"][r["key"]] = receipt(x)
    site.state.pop("scaling")
    site.save()


def stopped(site, kube):
    need(site.state.get("mode") == "stopped", "Run stop --drain to stop writers first")
    for x in deployments(site, kube).values():
        need(x["spec"]["replicas"] == 0, "A deployment is still active")
        wait_empty(kube, x)
    record_pvs(site, kube)


def order(item):
    ns, name = item[0]
    if name == "desktop-gateway":
        return 100
    if name == APP:
        return 0
    if name == FRONT_APP:
        return 10
    return 40


def stop(site, kube, drain):
    need(
        not site.state.get("recovering")
        and not site.state.get("removal")
        and site.state.get("mode") != "recovered",
        "Finish recovery or removal before stopping",
    )
    reconcile_scale(site, kube)
    objects = deployments(site, kube)
    if objects[STATE, APP]["spec"]["replicas"]:
        report = activity(kube)
        print("Current activity", report)
        need(
            not any(report[k] for k in ("sessions", "claimed", "sending", "inference")),
            "Close active sessions and let in-flight effects finish. Review uncertain effects before continuing.",
        )
    need(drain, "To interrupt desktop access after saving work, repeat with --drain")
    if site.state.get("mode") != "stopped":
        site.state.setdefault("fence", secrets.token_hex(16))
        site.state["mode"] = "draining"
        site.save()
    for (ns, name), x in sorted(objects.items(), key=order, reverse=True):
        if name == APP and x["spec"]["replicas"]:
            report = activity(kube)
            need(
                not any(
                    report[k] for k in ("sessions", "claimed", "sending", "inference")
                ),
                "New work started during drain. Retry after completion.",
            )
        scale(site, kube, x, 0)
    site.state["mode"] = "stopped"
    site.save()
    stopped(site, kube)
    print("All application writers stopped. Claims and pending work retained.")


def resume(site, kube):
    reconcile_scale(site, kube)
    need(
        site.state.get("mode") in ("stopped", "resuming", "draining")
        and not site.state.get("recovering")
        and not site.state.get("removal")
        and not site.state.get("upgrading")
        and not site.state.get("git_rotation")
        and not site.state.get("issuer_rotation")
        and not site.state.get("helpers"),
        "Check restore or upgrade state before resuming",
    )
    site.state.update(mode="resuming")
    site.state.pop("fence", None)
    site.save()
    for _, x in sorted(deployments(site, kube).items(), key=order):
        scale(site, kube, x, 1)
    record_pvs(site, kube)
    site.state.update(mode="running")
    site.save()
    print("Writers resumed. Verify reader and sync status.")


def command_options(command):
    for name in ("pause", "stop"):
        command(name, "Show active work, then drain and stop writers").add_argument(
            "--drain", action="store_true"
        )
    command("resume", "Restart stopped workloads in dependency order")
    p = command(
        "backup", "Stream a stopped installation into an encrypted backup directory"
    )
    p.add_argument("--out", type=__import__("pathlib").Path, required=True)
    p.add_argument("--recipient", required=True)
    p = command(
        "verify-backup", "Authenticate the snapshot and test a database restore"
    )
    p.add_argument("--backup", type=__import__("pathlib").Path, required=True)
    p.add_argument("--identity", type=__import__("pathlib").Path, required=True)
    for name in ("upgrade", "rollback"):
        p = command(
            name,
            (
                "Apply a new release"
                if name == "upgrade"
                else "Reinstall the previous verified release without modifying the schema"
            )
            + " on a stopped, backed-up installation",
        )
        p.add_argument("--plan", required=True)
        p.add_argument("--backup", type=__import__("pathlib").Path, required=True)


def run(site, kube, a):
    if a.command in ("pause", "stop"):
        stop(site, kube, a.drain)
    elif a.command == "resume":
        resume(site, kube)
    elif a.command == "backup":
        from snapshot import backup

        backup(site, kube, a)
    elif a.command == "verify-backup":
        from snapshot import verify_backup

        verify_backup(site, kube, a)
    elif a.command in ("upgrade", "rollback"):
        from snapshot import upgrade

        upgrade(site, kube, a)
    else:
        raise Error("Unsupported maintenance command")
