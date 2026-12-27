"""Private Gitea provisioning with a dedicated setup token and per-workspace keys."""

import http.client
import ipaddress
import json
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys

from store import ROOT, Error, atomic, need, read, obj, digest
from workloads import env, secret
from mail import save

sys.path.insert(0, str(ROOT / "context-services"))
from mra_sessions import checkpoints
from mra_sessions.git_setup import public
from mra_sessions.common import Fault


def options(command):
    p = command("git", "Configure private context repositories")
    sub = p.add_subparsers(dest="action", required=True)
    s = sub.add_parser("configure", help="Verify Gitea and stage reviewed pushes")
    for x in ("origin", "account", "organization", "address"):
        s.add_argument("--" + x, required=True)
    s.add_argument("--organization-id", type=int, required=True)
    s.add_argument("--ssh-port", type=int, default=22)
    s.add_argument("--ssh-host-key-file", type=Path, required=True)
    s.add_argument("--token-file", type=Path, required=True)
    s.add_argument("--ca", type=Path)
    s.add_argument("--writers", type=int, required=True, metavar="1..64")
    sub.add_parser(
        "pause", help="Stop setup and all pushes while keeping repository bindings"
    )
    sub.add_parser("status", help="Check setup, writer slots and pending pushes")
    rot = sub.add_parser(
        "rotate", help="Replace one repository deploy key while stopped"
    )
    rot.add_argument("--writer", required=True, metavar="writer-NN")
    rot.add_argument("--accept")
    sub.add_parser("review", help="Stage explicit review for future pushes")
    s = sub.add_parser(
        "automatic", help="Preview file eligibility and stage automatic pushes"
    )
    s.add_argument("--accept")


def check_target(cfg, *, paused=False):
    origin = cfg["origin"]
    need(
        re.fullmatch(r"https://[a-z0-9][a-z0-9.-]{1,250}[a-z0-9]", origin)
        and ".." not in origin,
        "Use an HTTPS hostname without port, path or credentials",
    )
    need(
        all(re.fullmatch("[a-zA-Z0-9_-]{1,64}", cfg[k]) for k in ("account", "owner"))
        and cfg["owner_id"] > 0
        and cfg["writers"] in range(1, 65)
        and cfg["port"] in range(1, 65536),
        "Check the account, organization, number of writers and SSH port",
    )
    ip = ipaddress.IPv4Address(cfg["address"])
    need(
        not any(
            (
                ip.is_loopback,
                ip.is_link_local,
                ip.is_multicast,
                ip.is_reserved,
                ip.is_unspecified,
            )
        ),
        "Use the reachable Gitea IPv4 address",
    )
    if not paused:
        need(
            re.fullmatch("[a-zA-Z0-9]{24,128}", cfg["token"]),
            "Invalid Gitea token file",
        )
    try:
        public(cfg["host_key"])
    except (Fault, ValueError):
        raise Error(
            "Provide the Ed25519 host public key from a trusted source"
        ) from None


def api(cfg, path, method="GET", body=None, expected=200):
    host = cfg["origin"][8:]
    context = ssl.create_default_context(cadata=cfg["ca"] or None)
    conn = http.client.HTTPSConnection(host, context=context, timeout=10)
    try:
        # Pin the endpoint, verify TLS and never follow a redirect with the bearer.
        with socket.create_connection((cfg["address"], 443), timeout=10) as sock:
            conn.sock = context.wrap_socket(sock, server_hostname=host)
            conn.request(
                method,
                "/api/v1/" + path,
                body=None if body is None else json.dumps(body),
                headers={
                    "Authorization": "token " + cfg["token"],
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
            )
            result = conn.getresponse()
            data = result.read(1048577)
            need(
                result.status == expected and len(data) <= 1048576,
                "Unexpected Gitea response. Check the setup account and repository permissions.",
            )
            return json.loads(data) if data else None
    except (OSError, http.client.HTTPException, ValueError):
        raise Error(
            "Gitea operation unconfirmed. Verify availability, then retry the same operation."
        ) from None
    finally:
        conn.close()


def verify_account(cfg):
    check_target(cfg)

    def get(path):
        return api(cfg, path)

    try:
        user = get("user")
        org = get("orgs/" + cfg["owner"])
        need(
            user["login"] == cfg["account"] and user["is_admin"] is False,
            "Use the named, dedicated non-admin setup account",
        )
        need(
            org["username"] == cfg["owner"]
            and org["id"] == cfg["owner_id"]
            and org["visibility"] == "private",
            "Expected a private organization with the specified ID and name",
        )
        scan = subprocess.run(
            [
                "ssh-keyscan",
                "-T",
                "6",
                "-t",
                "ed25519",
                "-p",
                str(cfg["port"]),
                cfg["address"],
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=12,
        )
        keys = {
            " ".join(v.split()[1:3])
            for v in scan.stdout.decode().splitlines()
            if v and not v.startswith("#")
        }
        need(
            scan.returncode == 0 and keys == {cfg["host_key"]},
            "SSH host key differs or host is unavailable",
        )
    except (
        http.client.HTTPException,
        OSError,
        ValueError,
        KeyError,
        subprocess.TimeoutExpired,
    ):
        raise Error(
            "Gitea unreachable or unexpected response. Check TLS, host key, address and permissions."
        ) from None


def consent(site, cfg):
    return digest(
        [
            site.install,
            {k: cfg[k] for k in ("owner", "owner_id", "origin", "writers")},
            digest(Path(checkpoints.__file__).read_bytes()),
        ]
    )[:16]


def command(site, kube, a):
    import sessions

    providers = site.s["sessions"]["providers"]
    need(providers, "Configure at least one session provider first")
    mode = site.s["git"]
    path = site.base / "git.json"
    cfg = obj(path, {})
    if a.action == "rotate":
        from rekey import rotate

        return rotate(site, kube, cfg, a)
    need(
        not site.state.get("git_rotation") or a.action == "status",
        "Finish the interrupted deploy-key rotation first",
    )
    if a.action == "status":
        if mode["mode"] == "disabled":
            print("Git disabled")
            return
        from maintenance import query

        if mode["mode"] == "paused":
            print("Git paused. Run git configure with a fresh token before resuming.")
            return
        verify_account(cfg)
        print("Verified setup identity and endpoints ·", mode["mode"])
        print(
            query(
                kube,
                "SELECT state,count(*) FROM pilot.workspace_writers GROUP BY 1 ORDER BY 1",
            )
        )
        print(
            "Waiting for a slot",
            query(
                kube,
                "SELECT count(*) FROM pilot.workspace_intents i WHERE desired='active' AND NOT EXISTS(SELECT FROM pilot.workspace_writers w WHERE w.workspace=i.workspace)",
            ),
        )
        print(
            "Push reviews",
            query(
                kube,
                "SELECT state,count(*) FROM pilot.session_reviews WHERE kind='git' GROUP BY 1 ORDER BY 1",
            ),
        )
        return
    if a.action == "configure":
        candidate = dict(
            origin=a.origin,
            account=a.account,
            owner=a.organization,
            owner_id=a.organization_id,
            address=a.address,
            port=a.ssh_port,
            host_key=" ".join(a.ssh_host_key_file.read_text().split()[:2]),
            token=read(a.token_file.absolute()).decode().strip(),
            ca=a.ca.read_text() if a.ca else "",
            writers=a.writers,
        )
        if cfg:
            need(
                all(cfg[k] == candidate[k] for k in ("owner", "owner_id", "origin"))
                and a.writers >= cfg["writers"],
                "Keep the original private destination and all reserved writers",
            )
        verify_account(candidate)
        sessions.identities(site, providers, candidate)
        if mode["mode"] == "automatic":
            need(
                cfg.get("automatic") == consent(site, candidate),
                "Return to reviewed pushes before changing automatic coverage",
            )
            candidate["automatic"] = cfg["automatic"]
        else:
            mode["mode"] = "review"
        print(
            "Verified private organization and host identity. Each slot reserves a retained 2 GiB volume."
        )
        cfg = candidate
    else:
        need(mode["mode"] != "disabled" and cfg, "Run git configure first")
        need(
            a.action == "pause" or mode["mode"] != "paused",
            "Run git configure with a fresh token to resume",
        )
        if a.action == "automatic":
            approval = consent(site, cfg)
            print(
                "Destination",
                cfg["origin"] + "/" + cfg["owner"],
                "· slots",
                cfg["writers"],
            )
            print(
                "All assigned contexts, including current work and future assignments. UTF-8 files ≤256 KiB, snapshot ≤4 MiB."
            )
            print(
                "Includes AGENTS.md, Makefile and",
                " ".join(sorted(checkpoints.SUFFIXES)),
            )
            print("Skips hidden paths and", " ".join(sorted(checkpoints.EXCLUDE)))
            print(
                "Content checks can miss secrets. A push can publish earlier eligible checkpoints to this private organization."
            )
            if not a.accept:
                print("To accept, repeat with --accept", approval)
                return
            need(
                a.accept == approval, "Review the current automatic push preview first"
            )
            cfg["automatic"] = approval
        else:
            cfg.pop("automatic", None)
        mode["mode"] = "paused" if a.action == "pause" else a.action
    atomic(path, cfg)
    save(site)


def configure(site, cfg):
    g = obj(site.base / "git.json")
    check_target(g, paused=site.s["git"]["mode"] == "paused")
    automatic = site.s["git"]["mode"] == "automatic"
    need(
        not automatic or g.get("automatic") == consent(site, g),
        "Run git automatic to review the current policy",
    )
    cfg.update(
        git={k: g[k] for k in ("origin", "account", "owner", "owner_id")},
        git_gateway_ipv4=g["address"],
        git_ingress_ipv4=g["address"],
        git_ssh=dict(ipv4=g["address"], port=g["port"], host_key=g["host_key"]),
    )
    cfg["installation"].update(
        writers=g["writers"], owner=g["owner"], git_auto_push=automatic
    )


def mount_owner(site, deployment):
    g = obj(site.base / "git.json")
    data = {"password": g["token"]}
    spec = deployment["spec"]["template"]["spec"]
    if g["ca"]:
        data["ca.pem"] = g["ca"]
        env(spec["containers"][0], SSL_CERT_FILE="/run/owner/ca.pem")
    name = "sessions-repo-owner-" + digest(data)[:16]
    next(v for v in spec["volumes"] if v["name"] == "owner")["secret"]["secretName"] = (
        name
    )
    return secret(deployment["metadata"]["namespace"], name, data)
