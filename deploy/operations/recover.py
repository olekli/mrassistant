"""Rebuild one stopped installation into an explicitly empty, isolated destination."""

from argparse import Namespace
import json
from pathlib import Path
import tempfile
import secrets
from uuid import UUID

import yaml
from store import need, atomic, read, obj, unique, digest, encode
from site_config import check_site, Site
from bundle import Release
from workloads import STATE, FRONT
from volumes import Pg, Files, cleanup
import snapshot as snap
from reconcile import plan, apply, fresh_probe, record_pvs
from sessions import identities, r
import workspace_store as ws


def options(command):
    p = command(
        "restore",
        "Stage a verified snapshot onto an empty, separately initialized target",
    )
    p.add_argument("--backup", required=True, type=Path)
    p.add_argument("--identity", type=Path, required=True)
    p.add_argument("--verification-key", type=Path, required=True)
    p.add_argument(
        "--fenced",
        metavar="SOURCE-UUID",
        help="Confirm this original installation is offline",
    )
    p.add_argument(
        "--plan", help="Provision and restore with this reviewed offline plan"
    )
    p = command(
        "recover", "Review a completed offline import and authorize a staged start"
    )
    p.add_argument("--accept")


def prepare(target, kube, source, tag, entry):
    fresh_probe(target)
    need(
        not target.state.get("schema")
        and not target.state["objects"]
        and not target.state.get("pending")
        and not target.state.get("removed"),
        "Restore requires an empty, freshly initialized target",
    )
    for ns in (STATE, FRONT, r.CONTROL, r.AUTH):
        need(not kube.get("namespace", ns), "Refusing populated destination · " + ns)
    need(
        not kube.json("get", "namespaces", "-l", "mrassistant.io/managed=session")[
            "items"
        ],
        "Refusing a target with existing context namespaces",
    )
    old = obj(source / "binding.json")
    journal = obj(source / "journal.json")
    cand = obj(source / "candidate.json")
    previous = check_site(unique(read(source / "site.yaml")))
    old_id = digest(b"mrassistant/installation/v1\0" + UUID(old["marker"]).bytes)
    need(
        old_id == journal["install"] == entry["install"]
        and journal["mode"] == "stopped"
        and journal["fence"] == entry["fence"]
        and journal["release"] == entry["release"],
        "Require the matched, stopped source installation",
    )
    need(
        cand["schema"] == target.release.data["schema"] == entry["schema"]
        and cand["version"] == target.release.data["version"]
        and cand["platform"] == target.release.data["platform"],
        "First restore the matching version, platform and database schema",
    )
    settings = target.s
    need(
        settings["desktop"]["identity"] == previous["desktop"]["identity"],
        "Preserve the issuer type",
    )
    if previous["desktop"]["identity"] == "external":
        need(
            old["owner"] == target.owner
            and previous["desktop"]["issuer"] == settings["desktop"]["issuer"],
            "Verify external issuer and owner identity before restoring",
        )
    need(
        settings["mail"]["primary"] == "disabled"
        and settings["models"]["background"] == "off"
        and settings["todoist"] == "disabled"
        and not settings["sessions"]["providers"]
        and settings["git"]["mode"] == "disabled"
        and not (target.base / "primary.json").exists(),
        "Do not configure accounts at the destination before restore",
    )
    need(
        all(settings["storage"][k] >= n for k, n in previous["storage"].items()),
        "Allocate capacity at least as large as the original claims",
    )
    settings["strictContexts"] = previous["strictContexts"]
    settings["sessions"] = dict(previous["sessions"], launchHold=True)
    git = None
    if previous["git"]["mode"] != "disabled":
        settings["git"]["mode"] = "paused"
        git = obj(source / "git.json")
        git.pop("automatic", None)
        git["token"] = ""
    # Reuse logical identity and message boundaries, not credentials. The new
    # installation has independent TLS, password, database logins and token keys.
    identity = dict(target.ids, owner=old["owner"], marker=old["marker"])
    stage = dict(
        target.state,
        version=1,
        mode="restoring",
        install=old_id,
        recovering=tag,
        hold_filing=previous["models"]["background"] == "broker"
        or bool(journal.get("hold_filing")),
        from_cluster=old["cluster"],
        old_site=old["site"],
        fence=secrets.token_hex(16),
        reauthorize=dict(
            mail=previous["mail"],
            models=previous["models"],
            git=previous["git"]["mode"],
        ),
    )
    if settings["sessions"]["providers"]:
        identities(target, settings["sessions"]["providers"], git)
        atomic(target.base / "session-config.json", dict(released=[]))
    for f in ("primary.json", "primary-ca.pem", "primary-commit.json"):
        if (source / f).exists():
            atomic(target.base / f, read(source / f))
    if git:
        atomic(target.base / "git.json", git)
    atomic(
        target.base / "site.yaml", yaml.safe_dump(settings, sort_keys=False).encode()
    )
    atomic(target.base / "binding.json", identity)
    atomic(target.base / "journal.json", stage)
    s = Site(target.base)
    s.release = Release(s.base, s.s, s.directory)
    return s


def restore_parts(site, kube, args, info):
    parts = {(part["namespace"], part["name"]): part for part in info["volumes"]}
    records = info.get("workspaces", [])
    required = {
        (ns, name)
        for ns, names in snap.volume_sets(site).items()
        for name in names
        if ns != r.AUTH
    }
    required.update(ws.bound(records))
    need(
        {k for k in parts if k[0] != r.AUTH} == required,
        "Backup and destination claim sets differ",
    )
    receipts = site.state.setdefault("restored", {})

    def restore(job, part):
        name = part["name"]
        destination = "/data" if isinstance(job, ws.Archive) else "/data/" + name
        need(part.get("content"), "Per-file receipts are required for restore")

        def fingerprint():
            return (
                job.run("python3", "-IB", "-c", job.script, "fingerprint", destination)
                .decode()
                .strip()
            )

        if part["file"] not in receipts and fingerprint() != part["content"]:
            attempts = site.state.setdefault("restoring_files", {})
            if part["file"] not in attempts:
                need(fingerprint() == snap.signature([]), "Expected an empty new claim")
                attempts[part["file"]] = secrets.token_hex(16)
                site.save()
            snap.stream_from(
                args.backup / part["file"],
                args.identity,
                [*job.tree(name, True), attempts[part["file"]]],
            )
        need(
            fingerprint() == part["content"],
            "File verification failed. Do not start any writers.",
        )
        receipts[part["file"]] = part["content"]
        site.save()

    for ns, names in snap.volume_sets(site).items():
        if ns == r.AUTH:
            continue
        print("Restoring", len(names), "protected claims in", ns, flush=True)
        for i in range(0, len(names), 8):
            group = names[i : i + 8]
            with Files(
                site,
                kube,
                ns,
                group,
                restore=True,
                uid=61142 if ns == r.CONTROL else 1004,
            ).open() as job:
                for name in group:
                    restore(job, parts[ns, name])
    print("Reconciling", len(records), "logical workspaces", flush=True)
    observed = ws.adapt(site, kube, records, parts, restore)
    record_pvs(site, kube, allow_vacant=True)
    need(len(receipts) == len(required), "Missing file receipts")
    return observed


def fence_effects(db, mapped, proof):
    # The proof and all modified authority/volume receipts commit together.
    # An interrupted operator can re-read the original counters without
    # rewriting receipts or reactivating a single authorization.

    # Reconciliation never dispatches an action. Preserve the prior audit rows.
    status = db.sql("""SELECT json_build_object(
        'pending_reviews',(SELECT count(*) FROM pilot.session_reviews WHERE state IN ('pending','approved','claimed')),
        'pending_flags',(SELECT count(*) FROM pilot.flag_queue),
        'uncertain_delivery',(SELECT count(*) FROM pilot.drafts WHERE state IN ('sending','queued','unknown')),
        'unfinished_models',(SELECT count(*) FROM pilot.model_calls WHERE finished_at IS NULL),
        'pending_git',(SELECT count(*) FROM pilot.session_git WHERE state IN ('queued','claiming')),
        'open_sessions',(SELECT count(*) FROM pilot.sessions WHERE state<>'closed'));""")
    report = json.loads(status)
    db.sql(
        "BEGIN;"
        + mapped
        + """
       UPDATE pilot.session_reviews SET state=CASE WHEN state='claimed' THEN 'uncertain' ELSE 'expired' END
           WHERE state IN ('pending','approved','claimed');
       UPDATE pilot.sessions SET state='closed',handle=NULL,epoch=NULL,pod=NULL,reason='restored' WHERE state<>'closed';
       DELETE FROM pilot.session_tickets;
       DELETE FROM pilot.session_lookups;
       DELETE FROM pilot.session_providers;
       UPDATE pilot.session_git SET state='failed' WHERE state IN ('queued','claiming');
       UPDATE pilot.workspace_installation SET launch_hold=true;
       DO $$ BEGIN
         IF to_regclass('pilot.todoist_account') IS NOT NULL THEN
           UPDATE pilot.todoist_account SET enabled=false,preview=NULL,preview_at=NULL;
         END IF;
       END $$;
       UPDATE pilot.workspace_intents SET attempt=NULL,deadline=NULL,retry_at=now();
       UPDATE pilot.workspace_writers SET attempt=NULL,deadline=NULL,checking=NULL,retry_at=now();
       UPDATE pilot.flag_queue SET retry_at='infinity',failure='recovery_review';
       UPDATE pilot.drafts SET state='unknown',revision=revision+1,problem='recovery_review' WHERE state IN ('sending','queued');
       CREATE SCHEMA IF NOT EXISTS mrassistant_recovery;
       CREATE TABLE IF NOT EXISTS mrassistant_recovery.completed(proof text PRIMARY KEY, report jsonb NOT NULL);
       INSERT INTO mrassistant_recovery.completed VALUES('"""
        + proof
        + """',
        convert_from(decode('"""
        + encode(report).hex()
        + """','hex'),'utf8')::jsonb);
       COMMIT;
    """
    )
    return report


def import_state(db, site, args, index, marker, info, observed):
    proof = digest(
        [site.state["recovering"], site.state["fence"], site.ids["cluster"], observed]
    )
    if (
        db.sql("SELECT to_regclass('mrassistant_recovery.completed') IS NOT NULL;")
        == "t"
    ):
        prior = db.sql(
            "SELECT report FROM mrassistant_recovery.completed WHERE proof='"
            + proof
            + "';"
        )
        if prior:
            need(
                db.sql("SELECT home FROM pilot.installation") == marker,
                "Unexpected recovery marker",
            )
            return json.loads(prior)
    if db.sql("SELECT to_regclass('pilot.installation') IS NULL;") == "t":
        need(
            not db.integrity(), "Unexpected data in the freshly initialized destination"
        )
        snap.stream_from(args.backup / (STATE + ".age"), args.identity, db.restore())
    db.verify(info)
    need(
        db.sql("SELECT home FROM pilot.installation") == marker
        and db.sql("SELECT version FROM pilot.installation") == str(index["schema"]),
        "Wrong database identity or schema",
    )
    return fence_effects(
        db, ws.receipt_sql(db, info.get("workspaces", []), observed), proof
    )


def restore(site, kube, args):
    key = args.verification_key.read_bytes()
    index = snap.authenticate(args.backup, key)
    tag = digest(index)
    need(
        not site.state.get("schema")
        and not site.state.get("removed")
        and (not site.state["objects"] or site.state.get("recovering") == tag),
        "Refusing populated destination. Use a fresh, empty target.",
    )
    with tempfile.TemporaryDirectory(dir=site.base) as tmp:
        source = Path(tmp)
        info = snap.read_operator(args.backup, args.identity, source)
        marker = obj(source / "binding.json")["marker"]
        need(read(source / "backup.pub") == key, "Snapshot trust mismatch")
        if not args.fenced:
            print(
                "Source",
                marker,
                "·",
                len(info["volumes"]),
                "claims · schema",
                index["schema"],
            )
            print(
                "Stop and fence the source including all external writers, then repeat with --fenced",
                marker,
            )
            return
        need(args.fenced == marker, "Wrong fenced installation")
        need(
            set(info.get("fingerprints", {}))
            == set(info["databases"])
            == set(snap.databases(site)),
            "Use a current verified snapshot with fingerprints for every database",
        )
        snap.verify_files(args.backup, args.identity, info)
        if not site.state.get("recovering"):
            need(not args.plan, "First stage and review the restore plan")
            site = prepare(site, kube, source, tag, index)
        need(
            site.state["recovering"] == tag and site.ids["marker"] == marker,
            "Resume with the original snapshot",
        )
    if not args.plan:
        print(
            "Recovery hold · no services will start and no old credentials will be activated."
        )
        print(
            "Verify and import the selected images. Supply this token to restore --plan."
        )
        return plan(site, kube)
    cleanup(site, kube)
    if not site.state.get("offline_ready"):
        apply(site, kube, args.plan, offline=True)
        site.state["offline_plan"] = args.plan
        site.save()
    need(
        site.state.get("offline_plan", args.plan) == args.plan,
        "Use the original recovery plan",
    )
    observed = restore_parts(site, kube, args, info)
    if FRONT in info["databases"]:
        # Validate all issuer data but never bring old grants back online.
        with Pg(site, kube, FRONT, mode="verify").open() as db:
            snap.stream_from(
                args.backup / (FRONT + ".age"), args.identity, db.restore()
            )
            db.verify(info)
    mode = "retry" if site.state.get("import_started") else "restore"
    site.state["import_started"] = True
    site.save()
    with Pg(site, kube, STATE, mode=mode).open() as db:
        report = import_state(db, site, args, index, marker, info, observed)
    record_pvs(site, kube, allow_vacant=True)
    reconciliation = dict(
        restore=tag,
        operator=site.state["probe"]["operator"],
        old_cluster=site.state["from_cluster"],
        new_cluster=site.ids["cluster"],
        old=info.get("workspaces", []),
        new=observed,
        external=report,
        files=site.state["restored"],
        static={
            k: v
            for k, v in site.state["objects"].items()
            if k.startswith("PersistentVolumeClaim/")
        },
    )
    atomic(site.base / "reconciliation.json", reconciliation)
    site.state.update(
        mode="recovered",
        recovery=digest(reconciliation),
        schema=index["schema"],
        release=site.release.id,
        versionName=site.release.data["version"],
    )
    site.state.pop("recovering")
    site.save()
    print(
        "Verified",
        len(site.state["restored"]),
        "file trees and",
        sum(len(v) for v in info["databases"].values()),
        "database tables",
    )
    return recover(site, kube, Namespace(accept=None))


def recover(site, kube, args):
    need(site.state.get("mode") == "recovered", "Complete the offline restore first")
    report = obj(site.base / "reconciliation.json")
    tag = digest(report)
    need(site.state["recovery"] == tag, "Recovery record changed")
    print(
        "Review",
        site.base / "reconciliation.json",
        "· external work",
        report["external"],
    )
    print(
        "Fresh sign-in required. Session launches are held. Mail, model and Git connections remain disabled."
    )
    if not args.accept:
        print(
            "After independently checking the source fence and receipts, run recover --accept",
            tag[:16],
        )
        return
    need(args.accept == tag[:16], "Review the current recovery record")
    record_pvs(site, kube, allow_vacant=True)
    site.state.update(mode="stopped", reconciled=True)
    site.save()
    atomic(
        site.base / "last-applied.json", dict(release=site.release.data, site=site.s)
    )
    print(
        "Offline recovery accepted. Use resume, verify and a fresh desktop login. Reauthorize each external service separately."
    )
