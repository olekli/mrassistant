#!/usr/bin/env python3
"""Build OCI archives locally using buildctl. No login, registry writes or cluster access."""

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
UPSTREAM = json.loads((HERE / "upstream.json").read_text())
CORE = ("application", "postgres", "gateway", "frontend", "busybox")
BUNDLED = ("identity", "hydra")
SESSIONS = ("control", "codex", "owner-codex", "vibe", "owner-vibe")
EXTRAS = ("inference", "embeddings", "fetchmail")
ARCH = {"aarch64": "arm64", "x86_64": "amd64", "arm64": "arm64"}
TAG = "local.mrassistant.invalid/"
VERSION = "0.2.0-rc.1"
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def sources(role):
    if role in UPSTREAM:
        return None, [], "."
    entry = json.loads((HERE / "inputs.json").read_bytes())[
        "control" if role in SESSIONS else role
    ]
    return entry["recipe"], entry["files"], entry["directory"]


def source_file(base, name):
    f = base / name
    if (
        not re.fullmatch(r"[a-zA-Z0-9._/-]+", name)
        or any(part.startswith(".") for part in Path(name).parts)
        or not f.is_file()
        or f.resolve() != f
        or ROOT not in f.parents
    ):
        raise ValueError(f"Unapproved or missing build input {name}")
    return f


def compatibility():
    h = hashlib.sha256()
    migrations = {}
    for version, f in enumerate(
        sorted((ROOT / "src/prototype").glob("[0-9][0-9][0-9].sql")), 1
    ):
        if int(f.stem) != version:
            raise ValueError("Noncontiguous migration history")
        h.update(f.read_bytes())
        migrations[str(version)] = h.hexdigest()
    if not migrations:
        raise ValueError("Missing state migrations")
    return dict(
        schema=len(migrations),
        protocol={"min": 7, "max": 7},
        desktop={"min": VERSION, "max": VERSION, "gateway": {"min": 1, "max": 1}},
        storage={"postgres": 16, "workspace": 1, "backup": 1},
        migrations=migrations,
        cluster={"minimum": "1.33", "rehearsal": ["v1.36.8+k3s1"]},
    )


def source_revision(roles):
    # A full Git ID binds official builds. Source archive builds identify the
    # actual build inputs, without relying on a parent checkout or a network.
    if (ROOT / ".git").exists():
        revision = subprocess.check_output(
            ["git", "-C", ROOT, "rev-parse", "HEAD"], text=True
        ).strip()
        dirty = subprocess.check_output(
            ["git", "-C", ROOT, "status", "--porcelain", "--untracked-files=normal"]
        )
        if not dirty and re.fullmatch("[a-f0-9]{40,64}", revision):
            return "git:" + revision
    data = dict(templates=templates(), roles={k: v["inputs"] for k, v in roles.items()})
    return (
        "sha256:"
        + hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    )


def manifest(arch, inventory, builder):
    return dict(
        version=VERSION,
        format=1,
        platform="linux/" + arch,
        images=inventory,
        templates=templates(),
        source=sha(ROOT / "Cargo.lock"),
        revision=source_revision(inventory),
        buildkit=builder,
        python=platform.python_version(),
        features=sorted(inventory),
        **compatibility(),
    )


def context(role, target):
    dockerfile, patterns, directory = sources(role)
    base = ROOT / directory
    if dockerfile:
        for name in patterns + [dockerfile]:
            source = source_file(base, name)
            dst = target / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, dst)
            dst.chmod(0o755 if source.stat().st_mode & 0o111 else 0o644)
        if dockerfile != "Dockerfile":
            (target / dockerfile).rename(target / "Dockerfile")
    else:
        pinned = UPSTREAM[role]
        if not DIGEST.fullmatch(pinned.split("@")[-1]):
            raise ValueError("Unpinned input")
        (target / "Dockerfile").write_text(f"FROM {pinned}\n")
    h = hashlib.sha256()
    for path in sorted(target.rglob("*")):
        os.utime(path, (0, 0))
        if path.is_file():
            h.update(
                f"{path.relative_to(target)} {sha(path)} {path.stat().st_mode:o}\n".encode()
            )
    return h.hexdigest()


def inspect(path, role, arch):
    """Only accept the single-platform, self-contained OCI layout we build."""
    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected a regular OCI archive")
    with tarfile.open(path, "r:") as tg:
        members = {}
        for item in tg:
            if item.name in members or len(members) >= 2048:
                raise ValueError("Duplicate or excessive archive entries")
            if item.name in {"blobs", "blobs/sha256"}:
                if not item.isdir() or item.size:
                    raise ValueError("Expected a blob directory")
            elif not item.isfile() or item.issparse():
                raise ValueError("Invalid archive entry type")
            members[item.name] = item
        used = {"index.json", "oci-layout", "blobs", "blobs/sha256"}

        def metadata(name):
            member = members.get(name)
            if not member or member.size > 16 * 1024**2:
                raise ValueError("Missing or oversized OCI metadata")
            with tg.extractfile(member) as f:
                return f.read()

        def resolve(descriptor, kind):
            digest = descriptor["digest"]
            if (
                not DIGEST.fullmatch(digest)
                or "urls" in descriptor
                or "data" in descriptor
                or descriptor["mediaType"] != "application/vnd.oci.image." + kind
            ):
                raise ValueError("Expected a local OCI " + kind)
            name = "blobs/sha256/" + digest[7:]
            member = members.get(name)
            if not member or member.size != descriptor["size"]:
                raise ValueError("Missing or short OCI blob")
            used.add(name)
            return name, digest[7:]

        def load(descriptor, kind):
            name, digest = resolve(descriptor, kind)
            data = metadata(name)
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError("Corrupt image descriptor")
            return json.loads(data)

        index = json.loads(metadata("index.json"))
        if (
            json.loads(metadata("oci-layout")) != {"imageLayoutVersion": "1.0.0"}
            or index["schemaVersion"] != 2
        ):
            raise ValueError("Unsupported OCI layout")
        (entry,) = index["manifests"]
        if (
            entry["annotations"]["io.containerd.image.name"]
            != TAG + role + ":" + VERSION
        ):
            raise ValueError("Unexpected image name")
        manifest = load(entry, "manifest.v1+json")
        config = load(manifest["config"], "config.v1+json")
        if manifest["schemaVersion"] != 2 or not manifest["layers"]:
            raise ValueError("Invalid OCI image manifest")
        for layer in manifest["layers"]:
            name, digest = resolve(layer, "layer.v1.tar+gzip")
            with tg.extractfile(members[name]) as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != digest:
                    raise ValueError("Corrupt OCI layer")
        if members.keys() - used:
            raise ValueError("Unreferenced file in OCI archive")
        if any(
            (p["os"], p["architecture"]) != ("linux", arch)
            for p in (entry["platform"], config)
        ):
            raise ValueError("Unexpected image platform")
        return {
            "ref": TAG + role + "@" + entry["digest"],
            "sha256": sha(path),
            "bytes": path.stat().st_size,
        }


def build(role, output, arch, refresh):
    target = output / (role + ".oci.tar")
    record = output / (role + ".json")
    with tempfile.TemporaryDirectory() as td:
        folder = Path(td)
        h = context(role, folder)
        tmp = target.with_suffix(".partial")
        if any(f.is_symlink() for f in (record, target, tmp)):
            raise ValueError("Rejecting a symlink in the image output")

        if not refresh and record.is_file() and target.is_file():
            data = json.loads(record.read_text())
            if data.get("inputs") == h and data == dict(
                inspect(target, role, arch), inputs=h
            ):
                print("Verified", role, flush=True)
                return data
        cmd = [
            "buildctl",
            "build",
            "--frontend",
            "dockerfile.v0",
            "--local",
            f"context={td}",
            "--local",
            f"dockerfile={td}",
            "--opt",
            "platform=linux/" + arch,
            "--opt",
            "build-arg:SOURCE_DATE_EPOCH=0",
            "--output",
            f"type=oci,name={TAG}{role}:{VERSION},dest={tmp}",
        ]
        if role in SESSIONS:
            cmd += ["--opt", "target=" + role]
        subprocess.run(cmd, check=True)
        data = dict(inspect(tmp, role, arch), inputs=h)
        tmp.chmod(0o600)
        tmp.replace(target)
        record.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n")
        return data


def templates():
    result = {}
    for folder in (ROOT / "deploy", ROOT / "examples/gateway"):
        for f in folder.rglob("*"):
            if (
                f.is_file()
                and not set(f.parts).intersection(
                    {"__pycache__", ".ruff_cache", ".pytest_cache"}
                )
                and f.suffix not in (".pyc", ".pyo")
            ):
                name = str(f.relative_to(ROOT))
                result[name] = sha(source_file(ROOT, name))
    for name in (
        "examples/pilot/default-contexts.toml",
        "examples/pilot/primary_sync.py",
        "examples/pilot/broker.py",
        "examples/pilot/usage_meter.py",
        "examples/pilot/accounts.py",
        "examples/pilot/icloud.py",
        "examples/pilot/slack_source.py",
        "src/imap_seen.py",
        "examples/pilot/mailbox_source.py",
        "examples/pilot/reading.py",
        "src/mail_retention.py",
        *(
            str(f.relative_to(ROOT))
            for f in (ROOT / "context-services/mra_sessions").glob("*.py")
        ),
    ):
        result[name] = sha(source_file(ROOT, name))
    return result


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--identity", choices=["bundled", "external"], default="bundled"
    )
    parser.add_argument(
        "--arch", choices=["amd64", "arm64"], default=ARCH.get(platform.machine())
    )
    parser.add_argument(
        "--with",
        dest="optional",
        choices=["codex", "vibe", *EXTRAS],
        action="append",
        default=[],
    )
    parser.add_argument(
        "--only",
        choices=CORE + BUNDLED + SESSIONS + EXTRAS,
        action="append",
        help="Build one role, without emitting a release",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Re-run BuildKit even for matching archives",
    )
    args = parser.parse_args()
    if not args.arch:
        parser.error("Choose a supported Linux target")
    output = args.out.resolve()
    if output == ROOT or (
        ROOT in output.parents and ROOT / "dist" not in output.parents
    ):
        parser.error(
            "Keep release files outside the source, or in a subdirectory under dist"
        )
    output.mkdir(parents=True, exist_ok=True)
    roles = list(CORE)
    if args.identity == "bundled":
        roles.extend(BUNDLED)
    for extra in args.optional:
        roles.extend(
            ["control", extra, "owner-" + extra]
            if extra in ("codex", "vibe")
            else [extra]
        )
    inventory = {
        r: build(r, output, args.arch, args.refresh)
        for r in dict.fromkeys(args.only or roles)
    }
    if args.only:
        return
    release = manifest(
        args.arch,
        inventory,
        subprocess.check_output(["buildctl", "--version"], text=True).strip(),
    )
    tmp = output / "release.partial"
    if tmp.is_symlink():
        raise ValueError("Unexpected manifest path")
    tmp.write_text(json.dumps(release, sort_keys=True, indent=2) + "\n")
    tmp.replace(output / "release.json")
    print("Release inventory", output / "release.json")


if __name__ == "__main__":
    main()
