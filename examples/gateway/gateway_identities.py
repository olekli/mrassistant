#!/usr/bin/env python3
"""Generate and validate one versioned set of gateway TLS identities.

With --stage, create only missing immutable Secrets using the selected kubectl
context. Never update an existing key, print bytes, generate a last-applied
annotation, include a signing key or upload the proxy identity.
"""

import argparse
import base64
import datetime as dt
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gateway_cluster as gw  # noqa: E402
import pki  # noqa: E402

CLIENT = ("client.pem", "client.key", "ca.pem")
BACKEND = ("server.pem", "server.key", "clients.pem", "gateway.pem")
EDGE = (*BACKEND[:3], "proxy.pem")


def private(directory):
    st = directory.lstat()
    gw.require(
        stat.S_ISDIR(st.st_mode) and not st.st_mode & 0o077 and st.st_uid == os.geteuid(),
        "TLS directories must be private and owned by this operator",
    )


def read(path):
    st = path.lstat()
    mask = 0o077 if path.suffix == ".key" else 0o022
    gw.require(
        stat.S_ISREG(st.st_mode)
        and st.st_uid == os.geteuid()
        and st.st_nlink == 1
        and not st.st_mode & mask
        and 0 < st.st_size <= 16384,
        "Unsafe TLS material",
    )
    return path.read_bytes()


def certificate(raw, ca=False):
    # Reject bundles or files with an accidentally appended private key.
    cert = x509.load_pem_x509_certificate(raw)
    gw.require(
        cert.public_bytes(serialization.Encoding.PEM).strip() == raw.strip(),
        "Expected exactly one PEM certificate",
    )
    current = dt.datetime.now(dt.timezone.utc)
    if hasattr(cert, "not_valid_before_utc"):
        start, end = cert.not_valid_before_utc, cert.not_valid_after_utc
    else:
        start, end = (
            v.replace(tzinfo=dt.timezone.utc) for v in (cert.not_valid_before, cert.not_valid_after)
        )
    gw.require(
        start <= current and end > current + dt.timedelta(days=7),
        "Certificate not active or expiring within seven days",
    )
    gw.require(
        cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca == ca,
        "Unexpected certificate role",
    )
    return cert


def pair(files, role):
    server = role in gw.NAMES
    name = "server" if server else "client"
    leaf = certificate(files[name + ".pem"])
    root = certificate(files["clients.pem" if server else "ca.pem"], True)
    for cert in (root, leaf):
        gw.require(cert.issuer == root.subject, "Unexpected issuing authority")
        root.public_key().verify(
            cert.signature, cert.tbs_certificate_bytes, ec.ECDSA(cert.signature_hash_algorithm)
        )
    private_key = serialization.load_pem_private_key(files[name + ".key"], password=None)
    gw.require(
        private_key.public_key().public_numbers() == leaf.public_key().public_numbers(),
        "Private key does not match certificate",
    )
    usage = ExtendedKeyUsageOID.SERVER_AUTH if server else ExtendedKeyUsageOID.CLIENT_AUTH
    gw.require(
        list(leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value) == [usage],
        "Unexpected certificate usage",
    )
    if server:
        names = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        gw.require(list(names) == [pki.subject(gw.NAMES[role])], "Unexpected backend DNS identity")


def objects(cfg, root, issuer_ca=None):
    """Validate all identities and the two independent trust domains before any write."""
    gw.validate(cfg, allow_backends_only=True)
    private(root)
    roles = {"gateway": CLIENT, "proxy": CLIENT, "edge": EDGE, **dict.fromkeys(gw.LINKS, BACKEND)}
    material = {}
    for role, keys in roles.items():
        folder = root / role
        private(folder)
        gw.require({p.name for p in folder.iterdir()} == set(keys), "Unexpected identity files")
        material[role] = {k: read(folder / k) for k in keys}
        pair(material[role], role)
    for service in gw.NAMES:
        client = "proxy" if service == "edge" else "gateway"
        gw.require(
            material[service][client + ".pem"] == material[client]["client.pem"]
            and material[service]["clients.pem"] == material[client]["ca.pem"],
            "Mismatched client trust or leaf pin",
        )
    gw.require(
        material["proxy"]["ca.pem"] != material["gateway"]["ca.pem"],
        "Separate proxy and link issuers",
    )
    del material["proxy"]
    gw.require(
        bool(cfg.get("issuer_ca")) == (issuer_ca is not None),
        "Check the external issuer trust setting",
    )
    if issuer_ca:
        data = read(issuer_ca)
        certificate(data, True)
        material["issuer-ca"] = {"ca.pem": data}
    return [
        gw.item(
            "Secret",
            gw.LINKS[role][1] if role in gw.LINKS else gw.NS,
            gw.secret_name(cfg, role),
            type="Opaque",
            immutable=True,
            data={k: base64.b64encode(v).decode("ascii") for k, v in values.items()},
        )
        for role, values in material.items()
        if not cfg.get("backends_only") or role in gw.LINKS
    ]


def check(existing, wanted):
    gw.require(
        existing.get("data") == wanted["data"]
        and existing.get("type") == "Opaque"
        and existing.get("immutable") is True
        and "kubectl.kubernetes.io/last-applied-configuration"
        not in existing["metadata"].get("annotations", {}),
        "A TLS Secret already exists with different material or unsafe metadata. Use a new cohort.",
    )


def stage(resources, command):
    def invoke(namespace, args, data=None):
        # kubectl validation errors can echo input. Always capture them privately.
        completed = subprocess.run(
            [*command, "--request-timeout=12s", "-n", namespace, *args],
            input=json.dumps(data).encode() if data is not None else b"",
            capture_output=True,
            timeout=20,
            check=False,
        )
        if completed.returncode:
            raise RuntimeError("Cannot verify or stage this immutable TLS Secret")
        return completed.stdout

    def current(obj):
        name = obj["metadata"]["name"]
        data = invoke(
            obj["metadata"]["namespace"],
            ["get", "secret", name, "--ignore-not-found", "-o", "json"],
        )
        if not data.strip():
            return False
        check(json.loads(data), obj)
        return True

    missing = [obj for obj in resources if not current(obj)]
    for dry in (True, False):
        for obj in missing:
            opts = ["--dry-run=server"] if dry else []
            invoke(obj["metadata"]["namespace"], ["create", "-f", "-", "-o", "name", *opts], obj)
    gw.require(all(current(obj) for obj in resources), "Incomplete TLS cohort")
    print("TLS identities verified", len(resources), "created", len(missing))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--issuer-ca", type=Path)
    parser.add_argument("--generate", action="store_true", help="Create a new private directory")
    parser.add_argument(
        "--stage",
        action="store_true",
        help="Install Secrets after checking names and a server dry run",
    )
    parser.add_argument("--kubectl", type=Path, default=Path("kubectl"))
    parser.add_argument("--kube-context", help="Required with --stage")
    args = parser.parse_args()
    if args.stage and not args.kube_context:
        parser.error("Select the target explicitly with --kube-context")
    os.umask(0o077)
    cfg = gw.validate(json.loads(args.config.read_text()))
    if args.generate:
        pki.generate(args.directory, gw.NAMES)
    items = objects(cfg, args.directory, args.issuer_ca)
    print("Validated TLS cohort", cfg["cohort"], "for", cfg["origin"])
    if args.stage:
        stage(items, [str(args.kubectl), "--context", args.kube_context])


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(
            "Gateway TLS setup failed. Check the operator directory, permissions, cohort and selected cluster."
        )
