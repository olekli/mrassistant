"""Generate replacements under an installation lock and activate them as one cohort."""

import ctypes
import os
from pathlib import Path
import tempfile

from store import need, checked, read, atomic, durable, obj
from site_config import pki, gw, inspect_tls, tls_files, password


def options(command):
    p = command("rotate", "Prepare replacements for the next reviewed rollout")
    p.add_argument("target", choices=("links", "tls", "password", "sessions", "issuer"))
    p.add_argument("--accept", help="Confirmation printed by rotate issuer")
    p.add_argument("--tls-dir", type=Path)
    p.add_argument("--password-file", type=Path)


def exchange(a, b):
    # Linux renameat2(RENAME_EXCHANGE). Never leave an installation without either set.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renameat2(-100, os.fsencode(a), -100, os.fsencode(b), 2) != 0:
        raise OSError(ctypes.get_errno(), "Unable to exchange identity cohorts")
    durable(a.parent)
    durable(b.parent)


def rotate_links(site, base):
    old = checked(site.base / "tls", directory=True)
    pki.generate(base / "tls", gw.NAMES)
    for role in ("origin", "issuer", "browser-ca", "issuer-ca.pem"):
        path = old / role
        if not path.exists():
            continue
        if path.is_dir():
            checked(path, directory=True)
            out = base / "tls" / role
            out.mkdir(mode=0o700)
            for f in path.iterdir():
                atomic(out / f.name, read(f))
        else:
            atomic(base / "tls" / role, read(path))


def run(site, kube, args):
    need(
        args.target == "password" or not args.password_file,
        "Password option requires password rotation",
    )
    need(
        args.target == "tls" or not args.tls_dir,
        "TLS option requires frontend rotation",
    )
    if args.target == "issuer":
        return issuer(site, kube, args.accept)
    need(not args.accept, "Confirmation is for issuer rotation only")
    if args.target == "password":
        need(
            site.s["desktop"]["identity"] == "bundled",
            "The external issuer owns this account",
        )
        site.core["password"] = password(args.password_file)
        atomic(site.base / "core.json", site.core)
        print("Staged new login password. Existing grants remain valid until revoked.")
    else:
        with tempfile.TemporaryDirectory(dir=site.base) as tmp:
            root = Path(tmp)
            if args.target == "sessions":
                from sessions import identities
                from maintenance import stopped
                from types import SimpleNamespace

                stopped(site, kube)
                need(site.s["sessions"]["providers"], "No provider configured")
                scope = SimpleNamespace(base=root, state=dict(objects={}))
                git = (
                    obj(site.base / "git.json")
                    if site.s["git"]["mode"] != "disabled"
                    else None
                )
                identities(scope, site.s["sessions"]["providers"], git)
                exchange(root / "session-keys", site.base / "session-keys")
            else:
                if args.target == "links":
                    rotate_links(site, root)
                else:
                    need(
                        (args.tls_dir is not None)
                        == (site.s["desktop"]["tls"] == "supplied"),
                        "Use the same trust mode as the original installation",
                    )
                    tls_files(root, site.s, args.tls_dir)
                inspect_tls(root, site.s)
                exchange(root / "tls", site.base / "tls")
                site.connection()
    print(
        "Run plan and review the restart impact. Distribute any changed CA separately."
    )


def issuer(site, kube, confirm):
    from copy import deepcopy
    from issuer_admin import SETS
    from maintenance import stopped, deployments
    from volumes import Helper, cleanup
    from workloads import FRONT, FRONT_APP, mount, container, exec_probe
    from store import DEPLOY, encode, digest
    import secrets

    need(
        site.s["desktop"]["identity"] == "bundled", "Use the external identity operator"
    )
    stopped(site, kube)
    backup = site.state.get("backup", {})
    need(not site.state.get("git_rotation"), "Finish Git key rotation first")
    if confirm and site.state.get("completed_rotation") == confirm:
        print("Issuer already rotated for this backup.")
        return
    need(
        backup.get("verified") and backup.get("fence") == site.state["fence"],
        "Verify a fresh backup of this stopped installation first",
    )
    key = digest([site.install, site.state["fence"], backup["id"], "issuer"])[:16]
    if not confirm:
        print(
            "Replace both signing keys and revoke desktop consent for the owner. Every reader must log in again."
        )
        print("To proceed, repeat rotate issuer --accept", key)
        return
    need(confirm == key, "Verify the current rotation plan")
    cleanup(site, kube)
    plan = site.state.setdefault(
        "issuer_rotation", {name: secrets.token_hex(16) for name in SETS}
    )
    site.save()
    spec = deployments(site, kube)[FRONT, FRONT_APP]["spec"]["template"]["spec"]
    helper = Helper(site, kube, FRONT)
    pg = deepcopy(next(c for c in spec["initContainers"] if c["name"] == "postgres"))
    hydra = deepcopy(next(c for c in spec["containers"] if c["name"] == "hydra"))
    allowed = {v["name"] for c in (pg, hydra) for v in c.get("volumeMounts", [])}
    helper.pod["volumes"] = [v for v in spec["volumes"] if v["name"] in allowed]
    check = container(
        site,
        "existing",
        "postgres",
        ["sh", "-ec", "test -s /db/main/PG_VERSION"],
        uid=999,
    )
    mount(check, "db", "/db", True)
    helper.pod["initContainers"] = [check, pg]
    client = container(
        site,
        "rotate",
        "identity",
        ["sleep", "300"],
        readinessProbe=exec_probe(
            "python3",
            "-IB",
            "-c",
            "import socket; socket.create_connection(('127.0.0.1',4445),2).close()",
            period=2,
        ),
    )
    helper.pod["containers"] = [client, hydra]
    with helper.open():
        result = kube.cmd(
            "exec",
            "-n",
            FRONT,
            helper.name,
            "-i",
            "-c",
            "rotate",
            "--",
            "python3",
            "-IB",
            "-c",
            (DEPLOY / "operations/issuer_admin.py").read_text(),
            raw=encode([site.owner, plan]),
            timeout=120,
            quiet=True,
        )
        need(
            result.returncode == 0 and result.stdout.strip() == b"rotated",
            "Issuer rotation incomplete. Keep writers stopped and repeat the same command.",
        )
    site.state["fence"] = secrets.token_hex(16)
    site.state["completed_rotation"] = key
    site.state.pop("issuer_rotation")
    site.save()
    print(
        "Rotated issuer signing keys and revoked owner grants. Resume and verify a fresh login."
    )
