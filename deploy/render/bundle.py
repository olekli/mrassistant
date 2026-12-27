"""Verify the detached release signature and all local inputs before cluster mutation."""

import json
import jsonschema
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from store import DEPLOY, ROOT, Error, need, digest, read

sys.path.insert(0, str(DEPLOY / "images"))
import build


def roles(s):
    chosen = list(build.CORE)
    if s["desktop"]["identity"] == "bundled":
        chosen.extend(build.BUNDLED)
    if s["sessions"]["providers"]:
        chosen.append("control")
        for p in s["sessions"]["providers"]:
            chosen.extend([p, "owner-" + p])
    if s["models"]["background"] == "broker":
        chosen.append("inference")
    if s["models"]["embeddings"] == "enabled":
        chosen.append("embeddings")
    if s["mail"]["fetchmail"] == "enabled":
        chosen.append("fetchmail")
    return chosen


def verify(key, manifest):
    public = load_pem_public_key(key)
    need(isinstance(public, Ed25519PublicKey), "Expected an Ed25519 release key")
    data = manifest.read_bytes()
    try:
        public.verify(manifest.with_name(manifest.name + ".sig").read_bytes(), data)
    except InvalidSignature:
        raise Error(
            "Invalid release signature. Obtain the expected version and trusted key separately."
        ) from None
    return json.loads(data)


class Release:
    def __init__(self, base, site, directory):
        self.path = directory.resolve()
        self.data = d = verify(read(base / "release.pub"), self.path / "release.json")
        schema = json.loads((DEPLOY / "schema/release-v1.json").read_bytes())
        need(
            jsonschema.Draft202012Validator(schema).is_valid(d),
            "Invalid release metadata. Require the complete signed release-v1 inventory.",
        )
        self.id = digest(d)
        need(
            d["features"] == sorted(d["images"])
            and set(d["features"])
            <= set(build.CORE + build.BUNDLED + build.SESSIONS + build.EXTRAS)
            and all(d[k] == v for k, v in build.compatibility().items()),
            "Release capabilities, migrations or protocols differ from this operator",
        )

        need(
            d["version"] == build.VERSION
            and d["format"] == 1
            and d["platform"] in ("linux/amd64", "linux/arm64"),
            "Use the operator bundled with this release on a supported platform",
        )
        self.arch = d["platform"].split("/")[1]
        self.roles = roles(site)
        self.refs = {}
        for role in self.roles:
            need(role in d["images"], f"Missing required image {role}")
            ref = d["images"][role]["ref"]
            need(
                re.fullmatch(re.escape(build.TAG + role) + "@sha256:[0-9a-f]{64}", ref),
                "Unexpected image pin",
            )
            self.refs[role] = ref
        need(
            build.templates() == d["templates"],
            "Operator and template hashes differ from the signed bundle. Use a clean matching checkout.",
        )
        need(
            build.sha(ROOT / "Cargo.lock") == d["source"], "Mismatched dependency lock"
        )

    def verify_images(self):
        for r in self.roles:
            path = self.path / (r + ".oci.tar")
            need(
                not path.is_symlink() and path.is_file(),
                f"Missing image archive for {r}",
            )
            expected = self.data["images"][r]
            actual = build.inspect(path, r, self.arch)
            need(
                all(expected[k] == v for k, v in actual.items()),
                f"Archive mismatch for {r}",
            )

    def import_images(self, socket=None):
        self.verify_images()

        def run(tool, *args, check=True):
            if socket is None:
                command = ["k3s", tool]
            elif tool == "ctr":
                command = ["ctr", "--address", str(socket), "--namespace", "k8s.io"]
            else:
                address = "unix://" + str(socket)
                command = [
                    "crictl",
                    "--runtime-endpoint",
                    address,
                    "--image-endpoint",
                    address,
                ]
            return subprocess.run(
                [*command, *args],
                capture_output=True,
                timeout=420,
                check=check,
                text=True,
            )

        for r in self.roles:
            pin = self.refs[r]
            tag = build.TAG + r + ":" + build.VERSION
            print("Checking", r, flush=True)

            checksum = pin.split("@")[1]
            keep = build.TAG + r + ":keep-" + checksum.split(":")[1]

            def names():
                lines = run("ctr", "images", "list").stdout.splitlines()
                return {
                    row[0]: row[2] for line in lines if len(row := line.split()) >= 3
                }

            def loaded():
                result = run("crictl", "inspecti", pin, check=False)
                if result.returncode:
                    return False
                status = json.loads(result.stdout)["status"]
                return pin in (status.get("repoDigests") or []) and keep in (
                    status.get("repoTags") or []
                )

            tags = names()
            for alias in (pin, keep):
                need(
                    tags.get(alias, checksum) == checksum,
                    "Unrecognized durable image reference for " + r,
                )
            if pin not in tags and keep not in tags:
                # A temporary date-based reference from --digests may be
                # normalized differently by CRI. Import just the named image.
                run(
                    "ctr",
                    "images",
                    "import",
                    "--local",
                    "--base-name",
                    build.TAG + r,
                    str(self.path / (r + ".oci.tar")),
                )
                tags = names()
                need(tags.get(tag) == checksum, f"Imported manifest mismatch for {r}")
            # Never depend on a mutable version tag when a rollback reuses
            # an earlier build. Keep the tag as well as the exact reference.
            if keep not in tags:
                run("ctr", "images", "tag", pin if pin in tags else tag, keep)
            if pin not in tags:
                run("ctr", "images", "tag", keep, pin)
            tags = names()
            need(
                tags.get(pin) == tags.get(keep) == checksum,
                "Missing durable image reference for " + r,
            )
            for _ in range(60):
                if loaded():
                    break
                time.sleep(0.5)
            else:
                raise Error("The runtime cannot resolve " + pin)
        print("Verified", len(self.roles), "exact image references on this node")
