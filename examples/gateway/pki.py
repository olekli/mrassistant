#!/usr/bin/env python3
"""Issue one isolated set of reader link certificates in a new private directory.

Keep the CA keys offline. Only the exact component directories belong in Secrets.
The edge key is for the private proxy hop, never the public browser certificate.
"""

import argparse
import datetime as dt
import ipaddress
import os
from pathlib import Path
import re
import shutil

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization as ser
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

PEM = ser.Encoding.PEM


def key_bytes(key):
    return key.private_bytes(PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption())


def name(value):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, value)])


def subject(host):
    try:
        return x509.IPAddress(ipaddress.ip_address(host))
    except ValueError:
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,251}[a-z0-9]", host):
            raise ValueError("Expected a complete server DNS name")
        return x509.DNSName(host)


def base(who, issuer, key, days):
    now = dt.datetime.now(dt.timezone.utc)
    return (
        x509.CertificateBuilder()
        .subject_name(name(who))
        .issuer_name(name(issuer))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=days))
    )


def authority(path, title):
    key = ec.generate_private_key(ec.SECP256R1())
    ca = (
        base(title, title, key, 1095)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(False, False, False, False, False, True, True, False, False),
            critical=True,
        )
        .sign(key, hashes.SHA256())
    )
    path.mkdir(mode=0o700)
    certificate = ca.public_bytes(PEM)
    (path / "ca.key").write_bytes(key_bytes(key))
    (path / "ca.pem").write_bytes(certificate)

    def issue(folder, who, host=None):
        folder.mkdir(mode=0o700)
        private = ec.generate_private_key(ec.SECP256R1())
        usage = ExtendedKeyUsageOID.SERVER_AUTH if host else ExtendedKeyUsageOID.CLIENT_AUTH
        builder = (
            base(who, title, private, 180)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([usage]), critical=True)
        )
        if host:
            builder = builder.add_extension(
                x509.SubjectAlternativeName([subject(host)]), critical=False
            )
        filename = "server" if host else "client"
        (folder / (filename + ".key")).write_bytes(key_bytes(private))
        (folder / (filename + ".pem")).write_bytes(
            builder.sign(key, hashes.SHA256()).public_bytes(PEM)
        )
        (folder / ("clients.pem" if host else "ca.pem")).write_bytes(certificate)
        return folder / (filename + ".pem")

    return issue


def generate(path, names):
    path.mkdir(mode=0o700)
    internal = authority(path / "internal-ca", "mrassistant reader links")
    edge = authority(path / "edge-ca", "mrassistant private HTTPS")
    gateway = internal(path / "gateway", "mrassistant gateway")
    proxy = edge(path / "proxy", "mrassistant proxy")
    edge(path / "edge", "mrassistant edge", names["edge"])
    shutil.copyfile(proxy, path / "edge/proxy.pem")
    for role in ("state", "manager", "files"):
        internal(path / role, "mrassistant " + role, names[role])
        shutil.copyfile(gateway, path / role / "gateway.pem")
    for key in path.glob("*/*"):
        key.chmod(0o600)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    for service in ("edge", "state", "manager", "files"):
        parser.add_argument("--" + service, required=True, metavar="DNS")
    args = parser.parse_args()
    os.umask(0o077)
    generate(args.directory, vars(args))
