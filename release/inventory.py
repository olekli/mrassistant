#!/usr/bin/env python3
"""Check offline public dependency metadata and produce a deterministic input inventory."""

import argparse
import ast
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tomllib

ROOT = Path(__file__).resolve().parents[1]
CARGO = Path(os.environ.get("CARGO_HOME", Path.home() / ".cargo")).resolve()
PUBLIC = "registry+https://github.com/rust-lang/crates.io-index"
LOCKS = [
    "tests/requirements.txt",
    "adapters/mistral-embeddings-adapter/requirements.txt",
    "deploy/images/vibe.txt",
]


def check(value, error):
    if not value:
        raise ValueError(error)
    return value


def sparse(pkg, version, checksum):
    """Read the crates.io sparse cache built by Cargo 1.88 without sending any requests."""
    name = pkg.lower()
    prefix = (
        str(len(name))
        if len(name) < 3
        else "3/" + name[0]
        if len(name) == 3
        else name[:2] + "/" + name[2:4]
    )
    archives = [
        f
        for f in (CARGO / "registry/cache").glob(
            "index.crates.io-*/" + pkg + "-" + version + ".crate"
        )
        if f.is_file()
    ]
    error = f"Fetch locked inputs in a new Cargo home for {pkg} {version}"
    check(len(archives) == 1, error)
    archive = archives[0]
    with archive.open("rb") as f:
        check(hashlib.file_digest(f, "sha256").hexdigest() == checksum, error)
    index = CARGO / "registry/index" / archive.parent.name / ".cache" / prefix / name
    fields = index.read_bytes().split(b"\0")
    check(version.encode() in fields, error)
    meta = json.loads(fields[fields.index(version.encode()) + 1])
    check(
        meta["name"] == pkg and meta["vers"] == version and meta["cksum"] == checksum,
        error,
    )
    check(meta["yanked"] is False, f"Yanked dependency {pkg} {version}")


def rust():
    crates = {}
    for folder in (ROOT, ROOT / "inference-broker"):
        manifest = folder / "Cargo.toml"
        lock = tomllib.loads((folder / "Cargo.lock").read_text())
        checksums = {}
        for item in lock["package"]:
            if item.get("source"):
                check(item["source"] == PUBLIC, "Unexpected Rust package registry")
                checksums[(item["name"], item["version"])] = item["checksum"]
        metadata = json.loads(
            subprocess.check_output(
                [
                    "cargo",
                    "metadata",
                    "--locked",
                    "--offline",
                    "--format-version",
                    "1",
                    "--all-features",
                    "--manifest-path",
                    str(manifest),
                ],
                cwd=folder,
            )
        )
        for pkg in metadata["packages"]:
            if pkg["source"] is None:
                check(
                    Path(pkg["manifest_path"]) == manifest,
                    "Unexpected local dependency",
                )
                continue
            key = pkg["name"], pkg["version"]
            checksum = checksums.pop(key)
            if key not in crates:
                sparse(*key, checksum)
                msrv = pkg["rust_version"]
                check(
                    not msrv or tuple(map(int, msrv.split(".")[:2])) <= (1, 88),
                    "Check MSRV for " + pkg["name"],
                )
                crates[key] = dict(
                    name=key[0],
                    version=key[1],
                    sha256=checksum,
                    license=check(pkg["license"], "Review license for " + key[0]),
                    rust=msrv,
                    manifests=[],
                )
            check(
                crates[key]["sha256"] == checksum,
                "Different archive for the same version",
            )
            crates[key]["manifests"].append(str(manifest.relative_to(ROOT)))
        check(not checksums, "Lock file and Cargo metadata differ")
    return [crates[key] for key in sorted(crates)]


def requirements(path):
    rows = (ROOT / path).read_text().replace("\\\n", " ").splitlines()
    result = []
    for line in rows:
        part = line.partition("#")[0].strip()
        if not part:
            continue
        name, *pins = part.split()
        match = re.fullmatch(r"([\w.-]+)==([a-zA-Z0-9+._-]+)", name)
        check(
            match
            and pins
            and all(re.fullmatch("--hash=sha256:[0-9a-f]{64}", s) for s in pins),
            "Unverified pin in " + path,
        )
        result.append(
            dict(
                name=match[1],
                version=match[2],
                sha256=sorted(s.split(":")[1] for s in pins),
            )
        )
    return result


def const(path, name):
    tree = ast.parse((ROOT / path).read_text())
    return next(
        ast.literal_eval(stmt.value)
        for stmt in tree.body
        if isinstance(stmt, ast.Assign)
        and isinstance(stmt.targets[0], ast.Name)
        and stmt.targets[0].id == name
    )


def inventory():
    inputs = json.loads((ROOT / "deploy/images/inputs.json").read_bytes())
    recipes = sorted({str(Path(v["directory"]) / v["recipe"]) for v in inputs.values()})
    bases = json.loads((ROOT / "deploy/images/upstream.json").read_bytes())
    for recipe in recipes + ["tests/gateway/keyring.Dockerfile"]:
        lines = (ROOT / recipe).read_text().splitlines()
        stages = {"scratch"}
        found = []
        for line in lines:
            if not line.startswith("FROM "):
                continue
            parts = line.split()
            image = parts[2] if parts[1].startswith("--platform") else parts[1]
            if image not in stages:
                found.append(image)
            if parts[-2].lower() == "as":
                stages.add(parts[-1])
        bases[recipe] = sorted(set(found))
    for group in bases.values():
        for image in [group] if isinstance(group, str) else group:
            check(
                re.fullmatch(r"[^@\s]+@sha256:[a-f0-9]{64}", image),
                "Unpinned image " + image,
            )
    decoder = "examples/pilot/install_upload_python.py"
    cli = "deploy/images/codex.py"
    return dict(
        format=1,
        version=tomllib.loads((ROOT / "Cargo.toml").read_text())["package"]["version"],
        crates=rust(),
        python={path: requirements(path) for path in LOCKS},
        images=bases,
        decoder=dict(zip=const(decoder, "PYTHON"), wheels=const(decoder, "WHEELS")),
        codex=dict(
            version=const(cli, "VERSION"),
            sha512={
                k: base64.b64decode(v[1], validate=True).hex()
                for k, v in const(cli, "PINS").items()
            },
        ),
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--out", type=Path, help="New file for the machine-readable input inventory"
    )
    args = p.parse_args()
    data = inventory()
    if args.out:
        with args.out.open("x") as f:
            json.dump(data, f, sort_keys=True, indent=2)
            f.write("\n")
    print(
        "Verified",
        len(data["crates"]),
        "locked registry archives and sparse records,",
        sum(len(r) for r in data["python"].values()),
        "Python pins and",
        len(data["images"]),
        "image inputs",
    )
