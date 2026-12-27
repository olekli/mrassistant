"""Assemble reviewed source and platform directories. Signing is a separate offline step."""

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile

import jsonschema
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import inventory
from check import ROOT, build, clean_source, git, guides, require
import bundle

SYFT = "1.58.0"
VERSION = build.VERSION
LABEL = "mrassistant-" + VERSION
SUMS = "SHA256SUMS"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write(path, record):
    with path.open("x") as f:
        json.dump(record, f, sort_keys=True, indent=2)
        f.write("\n")


def plain(path):
    info = path.lstat()
    require(
        stat.S_ISREG(info.st_mode) and not info.st_mode & 0o7000,
        "Expected a regular release file",
    )
    return path


def calculate(folder):
    result = []
    for f in sorted(folder.iterdir()):
        plain(f)
        require(
            re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", f.name), "Unrecognized filename"
        )
        if f.name not in (SUMS, SUMS + ".sig"):
            result.append(f"{build.sha(f)}  {f.name}\n")
    require(result, "No release files")
    return "".join(result).encode()


def verify_files(folder, public):
    key = serialization.load_pem_public_key(plain(public).read_bytes())
    require(isinstance(key, Ed25519PublicKey), "Expected an Ed25519 public key")
    checksum = plain(folder / SUMS)
    require(checksum.stat().st_size <= 65536, "Unexpected checksum length")
    data = checksum.read_bytes()
    sig = plain(folder / (SUMS + ".sig")).read_bytes()
    key.verify(sig, data)
    require(data == calculate(folder), "Checksum or release file list mismatch")
    provenance = json.loads((folder / "provenance.json").read_bytes())
    require(
        provenance["version"] == VERSION, "Use the matching release verification tool"
    )
    if provenance["kind"] == "images":
        manifest = bundle.verify(public.read_bytes(), folder / "release.json")
        require(
            manifest["revision"] == "git:" + provenance["commit"]
            and manifest["version"] == VERSION
            and manifest["platform"] == provenance["platform"],
            "Mismatched image provenance",
        )
        for role, record in manifest["images"].items():
            require(
                re.fullmatch("[a-z0-9-]+", role)
                and build.sha(folder / (role + ".oci.tar")) == record["sha256"],
                "Mismatched image checksum",
            )
    else:
        require(provenance["kind"] == "source", "Unknown release kind")
        listed = json.loads((folder / "source-files.json").read_bytes())
        archive = folder / (LABEL + ".tar.gz")
        inspect_source(archive, listed)
        require(
            provenance["archiveSha256"] == build.sha(archive)
            and provenance["files"] == len(listed)
            and provenance["dependenciesSha256"]
            == build.sha(folder / "dependencies.json"),
            "Source and provenance differ",
        )
        handoff = folder / (LABEL + ".bundle")
        if handoff.exists():
            check_bundle(handoff.resolve(), provenance["commit"])
    print(
        "Verified",
        len(data.splitlines()),
        "files",
        provenance["kind"],
        provenance["commit"],
    )


def inspect_source(path, listed, materialize=None):
    seen = set()
    with tarfile.open(path, "r:gz") as tg:
        for member in tg:
            parts = member.name.split("/")
            require(
                parts[0] == LABEL
                and all(
                    re.fullmatch("[a-zA-Z0-9_.-]+", p) and p not in (".", "..")
                    for p in parts
                ),
                "Invalid source path",
            )
            require(
                member.name not in seen and member.uid == member.gid == 0,
                "Duplicate file or unknown ownership",
            )
            seen.add(member.name)
            if member.isdir():
                require(
                    member.mode == 0o755
                    and any(
                        (LABEL + "/" + f).startswith(member.name + "/") for f in listed
                    ),
                    "Unexpected directory",
                )
                continue
            name = "/".join(parts[1:])
            require(
                name in listed
                and member.isfile()
                and not member.issparse()
                and member.size < 2 * 1024**2,
                "Unrecognized source member",
            )
            with tg.extractfile(member) as f:
                data = f.read()
            require(
                listed[name]
                == dict(size=len(data), mode=member.mode, sha256=sha(data)),
                "Mismatched source file " + name,
            )
            if materialize:
                target = materialize / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as f:
                    f.write(data)
                target.chmod(member.mode)
    require(all((LABEL + "/" + k) in seen for k in listed), "Missing source file")


def syft(out, role, target):
    # No inherited application settings, account credentials or user Syft config.
    with tempfile.TemporaryDirectory() as working:
        env = {
            "PATH": os.environ["PATH"],
            "HOME": working,
            "SYFT_CHECK_FOR_APP_UPDATE": "false",
            "SYFT_PARALLELISM": "2",
            "GOMAXPROCS": "2",
        }

        def call(*args):
            return subprocess.check_output(
                ["syft", *args], cwd=working, env=env, timeout=420
            )

        version = json.loads(call("version", "-o", "json"))
        require(version["version"] == SYFT, "Use Syft " + SYFT)
        data = call(
            "scan",
            "-q",
            "--scope",
            "all-layers",
            "--source-name",
            "mrassistant-" + role,
            "--source-version",
            VERSION,
            "-o",
            "spdx-json",
            target,
        )
        doc = json.loads(data)
        require(
            doc["spdxVersion"].startswith("SPDX-2.") and doc["packages"],
            "Empty or invalid SPDX document for " + role,
        )
        for directory in [
            ROOT,
            Path(working),
            Path(target.split(":", 1)[1]).absolute(),
        ]:
            require(
                str(directory).encode() not in data,
                "Review a local path in the SPDX report",
            )
        (out / (role + ".spdx.json.gz")).write_bytes(gzip.compress(data, mtime=0))
        print("SPDX", role, len(doc["packages"]), "entries", flush=True)


def check_bundle(handoff, revision):
    refs = git("bundle", "list-heads", str(handoff)).splitlines()
    require(
        sorted(refs)
        == sorted(
            (revision + " " + ref).encode() for ref in ("HEAD", "refs/heads/main")
        ),
        "Unexpected bundle refs",
    )


def source(out, provenance, args):
    revision, listed = clean_source()
    require(revision == provenance["commit"], "Source changed")
    raw = git(
        "-c",
        "tar.umask=0022",
        "archive",
        "--format=tar",
        "--prefix=" + LABEL + "/",
        revision,
    )
    archive = out / (LABEL + ".tar.gz")
    archive.write_bytes(gzip.compress(raw, mtime=0))
    write(out / "source-files.json", listed)
    write(out / "dependencies.json", inventory.inventory())
    with tempfile.TemporaryDirectory() as d:
        inspect_source(archive, listed, Path(d))
        syft(out, "source", "dir:" + d)
    if args.initial_bundle:
        require(
            git("rev-list", "--all", "--count").strip() == b"1"
            and not git("remote")
            and git("rev-parse", "refs/heads/main").decode().strip() == revision,
            "An initial bundle needs one reviewed root commit on main, without remotes",
        )
        handoff = out / (LABEL + ".bundle")
        # A clone on a machine whose initial branch is master also needs HEAD.
        git("bundle", "create", str(handoff), "refs/heads/main", "HEAD")
        git("bundle", "verify", str(handoff))
        check_bundle(handoff, revision)
    provenance.update(
        files=len(listed),
        cargo=subprocess.check_output(["cargo", "-V"], text=True).strip(),
        rustc=subprocess.check_output(["rustc", "-V"], text=True).strip(),
        archiveSha256=build.sha(archive),
        dependenciesSha256=build.sha(out / "dependencies.json"),
    )


def images(out, provenance, args):
    manifest = plain(args.input / "release.json")
    signature = plain(args.input / "release.json.sig")
    key = plain(args.key).read_bytes()
    data = bundle.verify(key, manifest)
    schema = json.loads((ROOT / "deploy/schema/release-v1.json").read_bytes())
    jsonschema.Draft202012Validator(schema).validate(data)
    roles = set(data["images"])
    require(
        data["revision"] == "git:" + provenance["commit"]
        and data["version"] == VERSION
        and data["templates"] == build.templates()
        and data["source"] == build.sha(ROOT / "Cargo.lock")
        and data["features"] == sorted(roles)
        and set(build.CORE)
        <= roles
        <= set(build.CORE + build.BUNDLED + build.SESSIONS + build.EXTRAS)
        and all(data[k] == v for k, v in build.compatibility().items()),
        "Build from this exact clean revision and sign its manifest first",
    )
    arch = data["platform"].split("/")[1]
    for f in [manifest, signature]:
        shutil.copyfile(f, out / f.name)
    copied = bundle.verify(key, out / manifest.name)
    require(copied == data, "Manifest changed")
    for role, expected in sorted(data["images"].items()):
        with tempfile.TemporaryDirectory() as work:
            require(
                build.context(role, Path(work)) == expected["inputs"],
                "Stale inputs for " + role,
            )
        src = plain(args.input / (role + ".oci.tar"))
        target = out / src.name
        require(src.stat().st_size == expected["bytes"], "Unexpected image size")
        shutil.copyfile(src, target)
        require(build.sha(target) == expected["sha256"], "Mismatched image checksum")
        require(
            dict(build.inspect(target, role, arch), inputs=expected["inputs"])
            == expected,
            "Unexpected image metadata",
        )
        syft(out, role, "oci-archive:" + str(target))
    provenance.update(
        platform=data["platform"],
        images=data["images"],
        buildkit=data["buildkit"],
        buildPython=data["python"],
        releaseSha256=build.sha(out / manifest.name),
    )


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    cmd = parser.add_subparsers(dest="action", required=True)
    for name in ("source", "images", "verify"):
        op = cmd.add_parser(name)
        if name != "verify":
            op.add_argument(
                "--out",
                type=Path,
                required=True,
                help="New output directory outside this tree",
            )
        if name != "source":
            op.add_argument("--input", type=Path, required=True)
            op.add_argument(
                "--key", type=Path, required=True, help="Trusted Ed25519 public key"
            )
        else:
            op.add_argument("--initial-bundle", action="store_true")
    args = parser.parse_args()
    if args.action == "verify":
        verify_files(args.input, args.key)
        return
    guides()
    revision, tracked = clean_source()
    out = args.out.resolve()
    require(
        not out.exists()
        and not args.out.is_symlink()
        and out != ROOT
        and ROOT not in out.parents,
        "Choose a new directory outside the source",
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    provenance = dict(
        format=1,
        kind=args.action,
        version=VERSION,
        commit=revision,
        tree=git("rev-parse", "HEAD^{tree}").decode().strip(),
        assemblyPython=platform.python_version(),
        syft=SYFT,
    )
    with tempfile.TemporaryDirectory(dir=out.parent) as temp:
        dest = Path(temp) / "release"
        dest.mkdir()
        (source if args.action == "source" else images)(dest, provenance, args)
        require(
            clean_source() == (revision, tracked), "Source tree changed during assembly"
        )
        write(dest / "provenance.json", provenance)
        (dest / SUMS).write_bytes(calculate(dest))
        dest.rename(out)
    print("Review before signing", out / SUMS)


if __name__ == "__main__":
    main()
