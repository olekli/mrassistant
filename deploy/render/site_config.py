"""Typed single-owner site settings and first-use credential generation."""

import datetime as dt
import getpass
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import argon2
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
import jsonschema
import yaml

from store import DEPLOY, ROOT, Error, need, digest, atomic, read, obj, unique, durable

sys.path.insert(0, str(ROOT / "examples/gateway"))
import pki
import gateway_cluster as gw


def private(n):
    return any(
        n.subnet_of(ipaddress.IPv4Network(v))
        for v in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    )


def check_site(s):
    if isinstance(s, dict):
        s.setdefault("strictContexts", [])
        s.setdefault("todoist", "disabled")
    schema = json.loads((DEPLOY / "schema/site-v1.json").read_bytes())
    for issue in jsonschema.Draft202012Validator(schema).iter_errors(s):
        raise Error(
            f"Invalid settings at {issue.json_path} ({issue.validator}). See deploy/schema/site-v1.json"
        )
    c, n, d = s["cluster"], s["node"], s["desktop"]
    for field in [n["name"], c["storageClass"], d["origin"][8:], d["issuer"][8:]]:
        need(
            all(
                re.fullmatch(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?", label)
                for label in field.split(".")
            ),
            "Use lowercase DNS names",
        )
    need(
        d["origin"] != d["issuer"]
        and all(
            "." in h and not h.split(".")[-1].isdigit()
            for h in (d["origin"], d["issuer"])
        ),
        "Use separate HTTPS DNS names for the desktop and issuer",
    )
    need(
        d["frontendAccess"]
        == dict(local="local", server="private", existing="passthrough")[s["profile"]],
        "Conflicting placement and frontend",
    )
    try:
        nets = [
            ipaddress.IPv4Network(a)
            for a in [c["podCIDR"], c["serviceCIDR"], n["address"]]
        ]
        need(
            all(private(v) for v in nets)
            and all(
                not x.overlaps(y) for i, x in enumerate(nets) for y in nets[i + 1 :]
            ),
            "Use non-overlapping private IPv4 networks",
        )
        services = [ipaddress.IPv4Address(c[k]) for k in ("gateway", "frontend", "dns")]
        need(
            len(set(services)) == 3
            and all(
                addr in nets[1]
                and addr != nets[1].broadcast_address
                and int(addr) > int(nets[1].network_address) + 1
                for addr in services
            ),
            "Choose distinct in-range Service IPs",
        )
        need(
            private(ipaddress.IPv4Network(c["api"]))
            and not any(ipaddress.IPv4Address(c["api"]) in v for v in nets[:2]),
            "Specify the private Kubernetes API endpoint address",
        )
        need(
            d["peers"] if s["profile"] == "existing" else not d["peers"],
            "Existing clusters require explicit private ingress peers",
        )
        for peer in d["peers"]:
            need(
                private(ipaddress.IPv4Network(peer)),
                "Ingress peers must be private CIDRs",
            )
        issuer = ipaddress.IPv4Address(d["issuerIP"])
        need(
            str(issuer) == c["frontend"]
            if d["identity"] == "bundled"
            else (
                not issuer.is_loopback
                and not issuer.is_link_local
                and issuer not in services
                and not issuer.is_multicast
                and not issuer.is_unspecified
            ),
            "Invalid issuer address",
        )
        ZoneInfo(n["timezone"])
    except (ValueError, ZoneInfoNotFoundError) as e:
        raise Error("Check the IPv4 networks and IANA timezone") from e
    need(
        s["profile"] == "existing" or c["storageClass"] == "mrassistant-retained",
        "Use the dedicated class for fresh K3s",
    )
    need(
        s["sessions"]["providers"] or s["git"]["mode"] == "disabled",
        "Git needs sessions",
    )
    need(
        s["mail"]["primary"] == "active"
        or not (s["mail"]["writeSeen"] or s["mail"]["emailMe"]),
        "Mail actions require an active primary mailbox",
    )
    need(
        not s["mail"]["emailMe"] or s["models"]["background"] == "broker",
        "Voice tasks require an approved broker route",
    )
    need("briefing" not in s["strictContexts"], "Reserved context name")
    return s


def settings(a):
    existing = a.profile == "existing"
    if existing:
        need(
            a.kubeconfig and a.context and a.storage_class and a.peer and a.api,
            "Specify kubeconfig, context, storage class, private ingress peer and API IP for existing clusters",
        )
    ip = a.address
    s = dict(
        version=1,
        profile=a.profile,
        cluster=dict(
            kubeconfig=str(
                (a.kubeconfig or Path("/etc/rancher/k3s/k3s.yaml")).absolute()
            ),
            context=a.context or "default",
            storageClass=a.storage_class or "mrassistant-retained",
            podCIDR=a.pod_cidr,
            serviceCIDR=a.service_cidr,
            dns=a.dns,
            api=a.api or ip,
            apiPort=a.api_port,
            gateway=a.gateway_ip,
            frontend=a.frontend_ip,
        ),
        node=dict(name=a.node, address=ip, timezone=a.timezone),
        desktop=dict(
            origin=a.origin,
            issuer=a.issuer,
            identity="external" if a.external_owner else "bundled",
            issuerIP=a.issuer_ip or a.frontend_ip,
            frontendAccess=dict(
                local="local", server="private", existing="passthrough"
            )[a.profile],
            peers=a.peer or [],
            tls="supplied" if a.tls_dir else "generated",
        ),
        mail=dict(
            primary="disabled",
            writeSeen=False,
            smtp="disabled",
            extra=[],
            emailMe=False,
            fetchmail="disabled",
        ),
        models=dict(background="off", embeddings="disabled"),
        sessions=dict(providers=[], capacity=2, launchHold=True),
        git=dict(mode="disabled"),
        storage=dict(stateGiB=2, identityGiB=1, mailGiB=4, filesGiB=2),
    )
    return check_site(s)


def password(path=None):
    if path:
        raw = read(path).decode().removesuffix("\n")
    else:
        need(
            sys.stdin.isatty(),
            "Use an interactive operator terminal or a protected password file",
        )
        raw = getpass.getpass("Owner password (16–256 characters): ")
        need(raw == getpass.getpass("Confirm password: "), "Passwords did not match")
    need(
        16 <= len(raw) <= 256 and raw.isprintable(),
        "Use a password of 16–256 printable characters",
    )
    return argon2.PasswordHasher(time_cost=3, memory_cost=65536, parallelism=2).hash(
        raw
    )


def tls_files(base, s, source=None):
    target = base / "tls"
    pki.generate(target, gw.NAMES)
    issue = (
        None
        if source
        else pki.authority(
            target / "browser-ca", "mrassistant desktop trust " + base.name[-8:]
        )
    )
    roles = (
        ["origin", "issuer"] if s["desktop"]["identity"] == "bundled" else ["origin"]
    )
    for role in roles:
        host = s["desktop"][role][8:]
        if source:
            folder = target / role
            folder.mkdir(mode=0o700)
            for filename in ("server.pem", "server.key"):
                atomic(folder / filename, read(source / role / filename))
        else:
            issue(target / role, host, host)
    if source:
        (target / "browser-ca").mkdir(mode=0o700)
        atomic(target / "browser-ca/ca.pem", (source / "ca.pem").read_bytes())
    for entry in target.glob("*/*"):
        entry.chmod(0o600)
    if s["desktop"]["identity"] == "external":
        need(
            source,
            "Supply a verified TLS chain and issuer-ca.pem for external identity",
        )
        atomic(target / "issuer-ca.pem", (source / "issuer-ca.pem").read_bytes())


def binding(s):
    keys = ("origin", "issuer", "identity", "issuerIP", "tls")
    return {
        **{k: s["desktop"][k] for k in keys},
        "node": s["node"]["name"],
        "storage": s["cluster"]["storageClass"],
    }


def initialize(base, a, kube):
    need(
        not base.exists()
        and not base.is_symlink()
        and base.resolve() == base
        and ROOT not in [base, *base.parents],
        "Use a new private installation directory outside the checkout",
    )
    s = settings(a)
    key = a.release_key.read_bytes()
    need(
        isinstance(serialization.load_pem_public_key(key), Ed25519PublicKey),
        "Supply a trusted release verification key",
    )
    cluster = kube(s).identity()
    need(
        not (a.external_owner and a.password_file),
        "External identity has no local password",
    )
    owner = str(UUID(a.external_owner)) if a.external_owner else str(uuid4())
    need(UUID(owner).int, "Empty owner identity")
    ids = dict(
        marker=str(uuid4()),
        owner=owner,
        cluster=cluster,
        site=binding(s),
        key=digest(key),
    )
    secrets_db = {
        k: secrets.token_urlsafe(36) for k in ["admin", "migrator", "runtime"]
    }
    if not a.external_owner:
        secrets_db.update(
            {
                k: secrets.token_urlsafe(36)
                for k in ["issuer-admin", "issuer-db", "system", "cookie"]
            }
        )
        secrets_db.update(password=password(a.password_file))
    base.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=base.parent, prefix=".mrassistant-") as tmp:
        folder = Path(tmp)
        atomic(folder / "site.yaml", yaml.safe_dump(s, sort_keys=False).encode())
        atomic(folder / "binding.json", ids)
        atomic(folder / "release.pub", key)
        atomic(folder / "core.json", secrets_db)
        tls_files(folder, s, a.tls_dir)
        inspect_tls(folder, s)
        from bundle import Release

        Release(folder, s, a.release)
        atomic(folder / "bundle", str(a.release.resolve()).encode())
        os.rename(folder, base)
        durable(base.parent)
    print("Initialized", base, "for cluster", cluster)
    print("Owner", owner, "· installation", ids["marker"])
    print("Run check, import the signed images on the selected node, then plan.")


def inspect_tls(base, s):
    certs = base / "tls"
    ca = x509.load_pem_x509_certificate(read(certs / "browser-ca/ca.pem"))
    for role in (
        "origin",
        "issuer",
        "state",
        "files",
        "manager",
        "gateway",
        "edge",
        "proxy",
    ):
        if role == "issuer" and s["desktop"]["identity"] == "external":
            continue
        name = "client" if role in ("gateway", "proxy") else "server"
        cert = x509.load_pem_x509_certificate(read(certs / role / (name + ".pem")))
        key = serialization.load_pem_private_key(
            read(certs / role / (name + ".key")), None
        )
        fmt = (
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        need(
            key.public_key().public_bytes(*fmt) == cert.public_key().public_bytes(*fmt),
            "Certificate and key differ for " + role,
        )
        if name == "server":
            host = (
                s["desktop"][role][8:]
                if role in ("origin", "issuer")
                else gw.NAMES[role]
            )
            san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
            need(
                host in san.value.get_values_for_type(x509.DNSName),
                "Wrong certificate for " + role,
            )
        now = dt.datetime.now(dt.timezone.utc)
        before = (
            cert.not_valid_before_utc
            if hasattr(cert, "not_valid_before_utc")
            else cert.not_valid_before.replace(tzinfo=dt.timezone.utc)
        )
        after = (
            cert.not_valid_after_utc
            if hasattr(cert, "not_valid_after_utc")
            else cert.not_valid_after.replace(tzinfo=dt.timezone.utc)
        )
        need(
            before <= now < after,
            "Certificate expired or not yet valid for " + role + ". Rotate TLS.",
        )
        trust = (
            "browser-ca"
            if role in ("origin", "issuer")
            else "edge-ca"
            if role in ("edge", "proxy")
            else "internal-ca"
        )
        leaf = certs / role / (name + ".pem")
        # Verify the exact chain we will serve, independent of host trust stores.
        check = subprocess.run(
            [
                "openssl",
                "verify",
                "-no-CApath",
                "-no-CAstore",
                "-CAfile",
                certs / trust / "ca.pem",
                "-untrusted",
                leaf,
                "-purpose",
                "sslserver" if name == "server" else "sslclient",
                *(["-verify_hostname", host] if name == "server" else []),
                leaf,
            ],
            capture_output=True,
            timeout=10,
        )
        need(
            check.returncode == 0, "Invalid or incomplete certificate chain for " + role
        )
        if after - now < dt.timedelta(days=21):
            print("Certificate needs renewal within 21 days for", role, file=sys.stderr)
    return ca.fingerprint(hashes.SHA256()).hex()


class Site:
    def __init__(self, base, release=None):
        self.base = base
        self.s = check_site(unique(read(base / "site.yaml")))
        self.ids = obj(base / "binding.json")
        need(
            binding(self.s) == self.ids["site"],
            "Immutable site identity changed. Use the recovery procedure.",
        )
        need(
            digest(read(base / "release.pub")) == self.ids["key"], "Release key changed"
        )
        self.install = digest(
            b"mrassistant/installation/v1\0" + UUID(self.ids["marker"]).bytes
        )
        self.owner = self.ids["owner"]
        self.core = obj(base / "core.json")
        self.ca = base / "tls/browser-ca/ca.pem"
        self.directory = release or Path(read(base / "bundle").decode())
        self.state = obj(
            base / "journal.json",
            {"objects": {}, "version": 1, "install": self.install},
        )
        need(
            self.state["install"] == self.install,
            "Operator journal belongs to another installation",
        )

    def save(self):
        atomic(self.base / "journal.json", self.state)

    def inputs(self):
        return {
            "site": self.s,
            "binding": self.ids,
            "release": self.release.id,
            "install": self.install,
        }

    def connection(self):
        print(self.s["desktop"]["origin"], "· issuer", self.s["desktop"]["issuer"])
        print("Desktop CA SHA-256", inspect_tls(self.base, self.s))
        print("Trust only the verified public certificate from", self.ca)
        print("Reader · cargo install --locked --path . --bin mrassistant")
        print("Then run mrassistant login", self.s["desktop"]["origin"])
