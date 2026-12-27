"""Offline checks for guide examples, source metadata and an optional Git release tree."""

import argparse
import contextlib
import hashlib
import io
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tomllib

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy/render"))
import cli
from bundle import build


def require(ok, message):
    if not ok:
        raise ValueError(message)


def git(*arguments):
    return subprocess.check_output(
        ["git", "-c", "core.hooksPath=/dev/null", *arguments],
        cwd=ROOT,
        env={
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_NO_REPLACE_OBJECTS": "1",
        },
    )


def clean_source():
    require((ROOT / ".git").exists(), "Use a clean checkout for staging")
    require(
        Path(git("rev-parse", "--show-toplevel").decode().strip()).resolve() == ROOT,
        "Wrong Git root",
    )
    require(
        not git("status", "--porcelain", "--untracked-files=all"),
        "Use a clean checkout",
    )
    revision = git("rev-parse", "HEAD").decode().strip()
    require(re.fullmatch("[a-f0-9]{40,64}", revision), "Unexpected revision")
    tracked = {}
    folded = set()
    for entry in git("ls-tree", "-r", "-z", revision).split(b"\0"):
        if not entry:
            continue
        meta, name = entry.decode().split("\t", 1)
        mode, kind, oid = meta.split()
        require(
            kind == "blob" and mode in ("100644", "100755"),
            "Disallowed link or mode in Git",
        )
        require(
            re.fullmatch(r"[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)*", name)
            and name.casefold() not in folded,
            "Unexpected or ambiguous path",
        )
        folded.add(name.casefold())
        loc = ROOT / name
        require(
            loc.resolve() == loc and loc.is_file() and loc.stat().st_size < 2 * 1024**2,
            "Unexpected file or link",
        )
        require(
            (
                name in (".gitignore", ".gitattributes")
                or all(not p.startswith(".") for p in Path(name).parts)
            )
            and not name.endswith((".key", ".tar", ".pem", ".pyc", ".age", ".sig")),
            "Review " + name,
        )
        blob = loc.read_bytes()
        if name != "examples/pilot/mrassistant.icns":
            require(b"\0" not in blob, "Review binary " + name)
            blob.decode("utf-8")
        if mode == "100755":
            require(blob.startswith(b"#!"), "Review executable " + name)
        require(
            bool(loc.stat().st_mode & 0o111) == (mode == "100755"),
            "Working mode mismatch for " + name,
        )
        raw = b"blob " + str(len(blob)).encode() + b"\0" + blob
        actual = hashlib.new("sha1" if len(oid) == 40 else "sha256", raw).hexdigest()
        require(actual == oid, "Unchecked bytes for " + name)
        tracked[name] = {
            "mode": int(mode[-3:], 8),
            "sha256": hashlib.sha256(blob).hexdigest(),
            "size": len(blob),
        }
    return revision, tracked


def guides():
    commands = blocks = links = 0
    docs = [*ROOT.glob("*.md"), *(ROOT / "docs").rglob("*.md")]
    for path in sorted(docs):
        body = path.read_text()
        for ref in re.findall(r"\]\(([^)]+)\)", body):
            if ref.startswith("https://"):
                continue
            target = (path.parent / ref.partition("#")[0]).resolve()
            require(
                ROOT in target.parents
                and (target.is_file() or (target.is_dir() and any(target.iterdir()))),
                f"Broken link {ref} in {path.name}",
            )
            links += 1
        args = None
        for match in re.finditer(
            r"^```(sh|bash|yaml|json)\n(.*?)^```$", body, re.M | re.S
        ):
            lang, snippet = match.groups()
            blocks += 1
            if lang in ("yaml", "json"):
                yaml.safe_load(snippet)
                continue
            # Parse only. Documentation is not an executable test script.
            subprocess.run(
                ["bash", "--noprofile", "--norc", "-n"],
                input=snippet,
                text=True,
                env={"PATH": "/usr/bin:/bin"},
                check=True,
            )
            for raw in snippet.replace("\\\n", " ").splitlines():
                line = raw.strip()
                if line.startswith("ARGS=(") and line.endswith(")"):
                    args = shlex.split(line[6:-1])
                if not line.startswith(("mra ", "./deploy/mractl ")):
                    continue
                tokens = shlex.split(line, comments=True)[1:]
                tokens = ["1" if t == "$NANOS" else t for t in tokens]
                if tokens == ["--help"]:
                    continue
                if "${ARGS[@]}" in tokens:
                    i = tokens.index("${ARGS[@]}")
                    require(args, "No argument array for " + path.name)
                    tokens[i : i + 1] = args
                err = io.StringIO()
                try:
                    with contextlib.redirect_stderr(err):
                        cli.arguments(tokens)
                except SystemExit as error:
                    raise ValueError(
                        f"{path.name} · {line}\n{err.getvalue()}"
                    ) from error
                commands += 1
    require(commands > 30 and links > 30, "Incomplete operator guides")
    print(
        f"Checked {len(docs)} guides, {links} links, {blocks} examples and {commands} operator commands"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--git", action="store_true", help="Require an unmodified release checkout"
    )
    args = parser.parse_args()
    pkg = tomllib.loads((ROOT / "Cargo.toml").read_text())["package"]
    require(
        pkg["version"] == build.VERSION and pkg["license"] == "Apache-2.0",
        "Version or license mismatch",
    )
    require(pkg["publish"] is False, "Review publication settings")
    build.compatibility()
    build.templates()
    guides()
    if args.git:
        revision, tracked = clean_source()
        print(f"Verified {len(tracked)} source files at {revision}")


if __name__ == "__main__":
    main()
