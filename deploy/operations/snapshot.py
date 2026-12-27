"""Encrypted, signed offline backups. No intermediate plaintext dump or tarball."""

import contextlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import time

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from store import (
    ROOT,
    obj,
    checked,
    read,
    need,
    digest,
    atomic,
    encode,
    durable,
    Error,
)
from workloads import STATE, FRONT
from volumes import Pg, Files, cleanup
from maintenance import stopped
from tree import safe, content, signature
import workspace_store as ws
from bundle import verify, build
from reconcile import apply, authorize


def signing_key(site):
    path = site.base / "backup.key"
    if not path.exists():
        need(
            not site.state.get("backup_key"), "Restore the missing snapshot signing key"
        )
        private = Ed25519PrivateKey.generate()
        atomic(
            path,
            private.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ),
        )
    key = serialization.load_pem_private_key(read(path), password=None)
    public = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    need(
        site.state.get("backup_key", digest(public)) == digest(public),
        "Backup signing key changed",
    )
    atomic(site.base / "backup.pub", public)
    site.state["backup_key"] = digest(public)
    site.save()
    return key


@contextlib.contextmanager
def encrypt(path, recipient):
    with path.open("xb") as f:
        p = subprocess.Popen(
            ["age", "-r", recipient],
            stdin=subprocess.PIPE,
            stdout=f,
            stderr=subprocess.DEVNULL,
        )
        try:
            yield p.stdin
            p.stdin.close()
            need(
                p.wait(timeout=45) == 0,
                "Backup encryption failed. Check destination space and recipient.",
            )
            f.flush()
            os.fsync(f.fileno())
        finally:
            if p.poll() is None:
                p.kill()
            p.wait()


@contextlib.contextmanager
def decrypt(path, identity):
    p = subprocess.Popen(
        [
            "age",
            "-d",
            "-i",
            str(checked(identity.absolute())),
            str(checked(path.absolute())),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
    )
    try:
        try:
            yield p.stdout
            with open(os.devnull, "wb") as null:
                shutil.copyfileobj(p.stdout, null)
        except (tarfile.TarError, EOFError, ValueError, json.JSONDecodeError):
            raise Error(
                "Cannot decrypt or extract the backup. Check recovery identity and storage."
            ) from None
        need(p.wait(timeout=45) == 0, "Backup decryption failed")
    finally:
        if p.poll() is None:
            p.kill()
        p.wait()
        p.stdout.close()


def stream_to(cmd, path, recipient):
    with encrypt(path, recipient) as stream:
        r = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=stream,
            stderr=subprocess.DEVNULL,
            timeout=14400,
        )
        need(
            r.returncode == 0,
            "Volume or database stream failed. Partial backup is unusable.",
        )


def stream_from(path, identity, cmd):
    with decrypt(path, identity) as fd:
        r = subprocess.run(
            cmd,
            stdin=fd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=14400,
        )
        need(r.returncode == 0, "Isolated database or volume restoration failed")


def archive_settings(site, folder, recipient, inventory):
    # Never archive an operator's home, kubeconfig, unrelated files or recovery identity.
    selected = [
        "core.json",
        "site.yaml",
        "binding.json",
        "release.pub",
        "journal.json",
        "backup.key",
        "backup.pub",
        "primary.json",
        "primary-password",
        "primary-ca.pem",
        "primary-commit.json",
        "sender.json",
        "seen.json",
        "features.json",
        "fetchmail.json",
        "session-config.json",
        "git.json",
        "last-applied.json",
        "certificates.json",
    ]
    for part in ("tls", "credentials", "session-keys", "integrations"):
        if (site.base / part).exists():
            selected.extend(
                str(p.relative_to(site.base))
                for p in (site.base / part).rglob("*")
                if not p.is_dir()
            )
    with (
        encrypt(folder / "operator.age", recipient) as output,
        tarfile.open(fileobj=output, mode="w|gz") as tg,
    ):
        for name in sorted(selected):
            p = site.base / name
            if p.exists():
                tg.add(checked(p), arcname=name, recursive=False)
        for key, data in [
            ("inventory.json", encode(inventory)),
            ("candidate.json", encode(site.release.data)),
        ]:
            info = tarfile.TarInfo(key)
            info.size = len(data)
            info.mode = 0o600
            tg.addfile(info, io.BytesIO(data))


def volume_sets(site):
    groups = {}
    for ident, row in site.state["objects"].items():
        kind, ns, name = ident.split("/")
        if kind != "PersistentVolumeClaim" or (ns, name) in [
            (STATE, "database"),
            (FRONT, "issuer"),
        ]:
            continue
        groups.setdefault(ns, []).append(name)
    return {ns: sorted(v) for ns, v in groups.items()}


def databases(site):
    return [STATE] + ([FRONT] if site.s["desktop"]["identity"] == "bundled" else [])


def backup(site, kube, args):
    started = time.monotonic()
    need(
        not any(
            site.state.get(k)
            for k in (
                "issuer_rotation",
                "git_rotation",
                "removal",
                "upgrading",
                "recovering",
            )
        ),
        "Finish pending operations before taking a new backup",
    )
    target = args.out.absolute()
    need(
        target == target.resolve()
        and not target.exists()
        and not target.is_symlink()
        and ROOT not in [target, *target.parents]
        and site.base not in target.parents,
        "Use a new private backup destination outside the checkout and installation",
    )
    need(
        re.fullmatch(r"age1[a-z0-9]{58}", args.recipient),
        "Expected a native age public recipient",
    )
    need(
        site.state["release"] == site.release.id
        and obj(site.base / "last-applied.json")["site"] == site.s,
        "Back up the active release and applied configuration before staging changes",
    )
    stopped(site, kube)
    cleanup(site, kube)
    key = signing_key(site)
    record = {
        "format": 1,
        "created": int(time.time()),
        "install": site.install,
        "fence": site.state["fence"],
        "release": site.state["release"],
        "schema": site.state["schema"],
        "key": site.state["backup_key"],
    }
    inventory = dict(volumes=[], databases={}, fingerprints={}, workspaces=[])

    def transfer(job, name):
        filename = f"claim-{len(inventory['volumes'])}.age"
        stream_to(job.tree(name), folder / filename, args.recipient)
        path = "/data" if isinstance(job, ws.Archive) else "/data/" + name
        checksum = (
            job.run("python3", "-IB", "-c", job.script, "fingerprint", path)
            .decode()
            .strip()
        )
        need(re.fullmatch("[0-9a-f]{64}", checksum), "Invalid tree receipt")
        inventory["volumes"].append(
            dict(namespace=job.ns, name=name, file=filename, content=checksum)
        )

    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".snapshot-") as tmp:
        folder = Path(tmp)
        for ns in databases(site):
            print("Exporting database", ns, flush=True)
            with Pg(site, kube, ns, mode="backup").open() as db:
                inventory["databases"][ns], inventory["fingerprints"][ns] = (
                    db.inventory()
                )
                if ns == STATE and record["schema"] >= 28:
                    inventory["workspaces"] = ws.topology(site, kube, db)
                stream_to(db.dump(), folder / (ns + ".age"), args.recipient)
        for ns, names in volume_sets(site).items():
            print("Archiving", len(names), "claims in", ns, flush=True)
            for start in range(0, len(names), 8):
                selected = names[start : start + 8]
                with Files(
                    site, kube, ns, selected, uid=61142 if ns == ws.r.CONTROL else 1004
                ).open() as helper:
                    for name in selected:
                        transfer(helper, name)
        for ns, name in ws.bound(inventory["workspaces"]):
            print("Archiving bound context volume", name, flush=True)
            with ws.Archive(site, kube, ns, name).open() as helper:
                transfer(helper, name)
        archive_settings(site, folder, args.recipient, inventory)
        record["files"] = {
            p.name: dict(bytes=p.stat().st_size, sha256=build.sha(p))
            for p in sorted(folder.glob("*.age"))
        }
        manifest = encode(record) + b"\n"
        atomic(folder / "index.json", manifest)
        atomic(folder / "index.json.sig", key.sign(manifest))
        durable(folder)
        os.rename(folder, target)
        durable(target.parent)
    site.state["backup"] = dict(
        id=digest(record),
        created=record["created"],
        fence=record["fence"],
        verified=False,
        bytes=sum(row["bytes"] for row in record["files"].values()),
    )
    site.save()
    print(
        "Encrypted",
        sum(row["bytes"] for row in record["files"].values()),
        "bytes in",
        round(time.monotonic() - started, 1),
        "seconds",
    )
    print(
        "Store the independent public verification key from",
        site.base / "backup.pub",
        "· SHA-256",
        record["key"],
    )
    print("Run verify-backup before upgrading.")


def authenticate(folder, public):
    checked(folder.absolute(), True)
    result = verify(public, folder / "index.json")
    need(
        result.get("format") == 1 and result["key"] == digest(public),
        "Backup identity mismatch",
    )
    for filename, row in result["files"].items():
        need(re.fullmatch("[a-z0-9-]+[.]age", filename), "Unexpected backup path")
        f = checked(folder.absolute() / filename)
        need(
            f.stat().st_size == row["bytes"] and build.sha(f) == row["sha256"],
            "Truncated or damaged backup",
        )
    return result


def read_operator(folder, identity, output=None):
    seen = {}
    inventory = None
    with (
        decrypt(folder / "operator.age", identity) as source,
        tarfile.open(fileobj=source, mode="r|gz") as tg,
    ):
        for entry in tg:
            safe(entry, seen)
            need(
                entry.isfile() and entry.size <= 64 * 1024 * 1024,
                "Unexpected operator archive",
            )
            raw = tg.extractfile(entry).read()
            if entry.name == "inventory.json":
                inventory = json.loads(raw)
            elif output is not None:
                p = output / entry.name
                p.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                atomic(p, raw)
    need(
        inventory is not None
        and {
            "binding.json",
            "site.yaml",
            "journal.json",
            "core.json",
            "backup.pub",
            "release.pub",
        }
        <= {str(path) for path in seen},
        "Incomplete recovery state",
    )
    return inventory


def verify_files(folder, identity, inventory):
    refs = set()
    rows = inventory.get("workspaces", [])
    needed = set(ws.bound(rows))
    tips = {
        ws.fleet.store(r["writer"]): (r["workspace"] + "/trusted.git/", r["tip"])
        for r in rows
        if r.get("writer") and r["tip"]
    }
    for index, part in enumerate(inventory["volumes"]):
        ns, name = part["namespace"], part["name"]
        need(
            (ns, name) not in refs and part["file"] == f"claim-{index}.age",
            "Unexpected volume archive",
        )
        refs.add((ns, name))
        receipt = tips.get(name) if ns == ws.r.CONTROL else None
        matched = False
        with (
            decrypt(folder / part["file"], identity) as source,
            tarfile.open(fileobj=source, mode="r|gz") as tg,
        ):
            seen = {}
            values = []
            for entry in tg:
                safe(entry, seen)
                if entry.isfile():
                    stream = tg.extractfile(entry)
                    if receipt and entry.name in (
                        receipt[0] + "refs/heads/main",
                        receipt[0] + "packed-refs",
                    ):
                        need(
                            entry.size < 1048576, "Unusually large checkpoint reference"
                        )
                        raw = stream.read()
                        head = receipt[1]
                        matched |= (
                            raw.strip() == head.encode()
                            or (head + " refs/heads/main").encode() in raw.splitlines()
                        )
                        value = content(io.BytesIO(raw))
                    else:
                        value = content(stream)
                elif entry.issym():
                    value = b"l" + os.fsencode(entry.linkname)
                else:
                    value = b"d"
                values.append((entry.name, value))
            if part.get("content"):
                need(
                    signature(values) == part["content"],
                    "File contents changed during backup",
                )
            if receipt:
                need(matched, "Checkpoint store does not match the recorded tip")
                tips.pop(name)
    need(
        needed == {k for k in refs if k[0].startswith("mra-ws-")} and not tips,
        "Incomplete context backup",
    )


def verify_backup(site, kube, a):
    started = time.monotonic()
    record = authenticate(a.backup, read(site.base / "backup.pub"))
    need(
        record["install"] == site.install and record["key"] == site.state["backup_key"],
        "Backup belongs to a different installation",
    )
    inventory = read_operator(a.backup, a.identity)
    need(
        set(inventory["databases"])
        == set(databases(site))
        == set(inventory.get("fingerprints", {})),
        "Require a complete current snapshot with content fingerprints",
    )
    verify_files(a.backup, a.identity, inventory)
    cleanup(site, kube)
    for ns, counts in inventory["databases"].items():
        need(ns in databases(site), "Unexpected issuer database")
        with Pg(site, kube, ns, mode="verify").open() as pg:
            stream_from(a.backup / (ns + ".age"), a.identity, pg.restore())
            pg.verify(inventory)
            if ns == STATE:
                need(
                    pg.sql("SELECT version FROM pilot.installation;")
                    == str(record["schema"]),
                    "Database schema mismatch",
                )
                need(
                    pg.sql("SELECT home FROM pilot.installation;")
                    == site.ids["marker"],
                    "Wrong installation in dump",
                )
            print("Verified", len(counts), "database tables in", ns, flush=True)
    tag = digest(record)
    if site.state.get("backup", {}).get("id") == tag:
        site.state["backup"].update(verified=True, verified_at=int(time.time()))
        site.save()
    print(
        "Verified encrypted backup",
        tag[:16],
        "including",
        len(inventory["volumes"]),
        "claims in",
        round(time.monotonic() - started, 1),
        "seconds",
    )


def upgrade(site, kube, a):
    from compatibility import check

    rollback = a.command == "rollback"
    check(site, rollback=rollback)
    snapshot = authenticate(a.backup, read(site.base / "backup.pub"))
    saved = site.state.get("backup", {})
    need(
        saved.get("id") == digest(snapshot)
        and saved["verified"]
        and saved["fence"] == site.state.get("fence")
        and snapshot["schema"] == site.state.get("schema")
        and snapshot["release"] == site.state["release"],
        "Require a verified backup from the current stop before upgrading",
    )
    token = site.state.get("upgrading")
    if token:
        need(token == a.plan, "Resume the interrupted upgrade with the original plan")
    else:
        stopped(site, kube)
        authorize(site, kube, a.plan)
        site.state["upgrading"] = a.plan
        site.save()
    apply(site, kube, a.plan, upgrade=True, rollback=rollback)
