"""Separate PKIs for services and the ephemeral workspace identities."""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization as ser
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from .common import atomic, require, uid

PREFIX = "spiffe://mrassistant/"
SERVICES = (
    "manager",
    "owner-codex",
    "owner-vibe",
    "git",
    "coordinator",
    "provisioner",
    "git-setup",
)


def service(name):
    return name in SERVICES or re.fullmatch(r"writer-[0-9]{2}", name) is not None


PEM = ser.Encoding.PEM


@dataclass(frozen=True)
class Peer:
    role: str
    lease: str = ""
    pod: str = ""
    generation: str = ""

    def claim(self):
        require(self.role == "workspace", "denied")
        return {"lease": self.lease, "pod": self.pod, "generation": self.generation}


def peer(cert):
    names = cert.get("subjectAltName", [])
    require(len(names) == 1 and names[0][0] == "URI", "denied")
    value = names[0][1]
    require(value.startswith(PREFIX), "denied")
    parts = value[len(PREFIX) :].split("/")
    issuer = dict(item for rdn in cert["issuer"] for item in rdn).get("commonName")
    if len(parts) == 2 and parts[0] == "service":
        require(issuer == "mrassistant-services" and service(parts[1]), "denied")
        return Peer(parts[1])
    require(
        len(parts) == 4 and parts[0] == "workspace" and issuer == "mrassistant-workloads", "denied"
    )
    return Peer("workspace", *(uid(v) for v in parts[1:]))


def name(label):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, label)])


def key_bytes(key):
    return key.private_bytes(PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption())


def cert(subject, key, issuer, public, seconds, *, root=False, san=None, server=False):
    now = dt.datetime.now(dt.timezone.utc)
    build = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(public)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(seconds=30))
        .not_valid_after(now + dt.timedelta(seconds=seconds))
        .add_extension(
            x509.BasicConstraints(ca=root, path_length=0 if root else None), critical=True
        )
        .add_extension(
            x509.KeyUsage(True, False, False, False, False, root, root, False, False), critical=True
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(public), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), critical=False
        )
    )
    if not root:
        purpose = ExtendedKeyUsageOID.SERVER_AUTH if server else ExtendedKeyUsageOID.CLIENT_AUTH
        build = build.add_extension(
            x509.SubjectAlternativeName([san]), critical=False
        ).add_extension(x509.ExtendedKeyUsage([purpose]), critical=True)
    return build.sign(key, hashes.SHA256()).public_bytes(PEM)


def create_root(path, kind):
    require(kind in ("services", "workloads"))
    path.mkdir(mode=0o700)
    key = ec.generate_private_key(ec.SECP256R1())
    subject = name("mrassistant-" + kind)
    atomic(path / "ca.key", key_bytes(key))
    atomic(path / "ca.pem", cert(subject, key, subject, key.public_key(), 63072000, root=True))


def issue(root: Path, label, public, san, seconds, server=False):
    issuer = x509.load_pem_x509_certificate((root / "ca.pem").read_bytes())
    key = ser.load_pem_private_key((root / "ca.key").read_bytes(), None)
    return cert(name(label), key, issuer.subject, public, seconds, san=san, server=server)


def service_files(home, role, host=None):
    require(service(role))
    target = home / role
    target.mkdir(mode=0o700)
    services, workloads = home / "services", home / "workloads"
    trust = (services / "ca.pem").read_bytes()
    atomic(target / "ca.pem", trust)
    if host:
        atomic(target / "clients.pem", trust + (workloads / "ca.pem").read_bytes())
    for key_type in ["client", "server"] if host else ["client"]:
        key = ec.generate_private_key(ec.SECP256R1())
        server = key_type == "server"
        san = (
            x509.DNSName(host)
            if server
            else x509.UniformResourceIdentifier(PREFIX + "service/" + role)
        )
        atomic(target / (key_type + ".key"), key_bytes(key))
        atomic(
            target / (key_type + ".pem"),
            issue(services, role, key.public_key(), san, 15552000, server),
        )


def request(path):
    # Never export the private key. The manager chooses every certificate field.
    key = ser.load_pem_private_key(path.read_bytes(), None)
    return (
        x509.CertificateSigningRequestBuilder()
        .subject_name(name("session"))
        .sign(key, hashes.SHA256())
        .public_bytes(PEM)
        .decode()
    )


def workload_cert(root, csr, claim):
    require(isinstance(csr, str) and len(csr) <= 4096)
    signed = x509.load_pem_x509_csr(csr.encode())
    public = signed.public_key()
    require(
        isinstance(public, ec.EllipticCurvePublicKey)
        and isinstance(public.curve, ec.SECP256R1)
        and signed.is_signature_valid
        and not signed.extensions
    )
    path = "/".join(uid(claim[k]) for k in ("lease", "pod", "generation"))
    return issue(
        root, "session", public, x509.UniformResourceIdentifier(PREFIX + "workspace/" + path), 900
    )
