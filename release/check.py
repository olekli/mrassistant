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

# Only these reviewed captures of the synthetic inbox belong in the source.
# Replacing a capture requires another visual check for personal data.
SCREENSHOTS = {
    "docs/screenshots/briefing.png": "7371d96d3d4d81b341a1fcbf8da17c30eb4ce6bab81ae9d5547f13dde8bb9810",
    "docs/screenshots/calendar.png": "eb4e52421a8343e48d64fd688500788053ce238b274e57bcd31e99b9da0c9565",
    "docs/screenshots/invoices.png": "f89711657fa0cd1879f568dd047cf9e2104301df0a80dc9c330cf36619abd914",
    "docs/screenshots/orders.png": "740163c9ae264d0f230907f9ed3fc3db72a7efcf3f549255c19e888d7bebd107",
    "docs/screenshots/outbox.png": "62667de04d633bc5ccc5880ac5000e1f2e055c8111cd41adbcee7595f7b30fa0",
    "docs/screenshots/search.png": "86e2e83da72c57700cd3fa506c4603cedeb4bd7ce337ffa5dc4889c1d6340d75",
    "docs/screenshots/task.png": "6cf7dc39e9d7321c522a8d270add05083d1736460d5c80e7cad81250edcffdf6",
    "docs/screenshots/triage.png": "df01c001e0f55d4942fe08bccfbf90593432916c9399e28b25b1a8e164b943b1",
}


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


def check_content(name, blob):
    digest = hashlib.sha256(blob).hexdigest()
    if name in SCREENSHOTS:
        require(digest == SCREENSHOTS[name], "Review screenshot " + name)
    elif name != "examples/pilot/mrassistant.icns":
        require(b"\0" not in blob, "Review binary " + name)
        blob.decode("utf-8")
    return digest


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
        digest = check_content(name, blob)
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
            "sha256": digest,
            "size": len(blob),
        }
    require(SCREENSHOTS.keys() <= tracked.keys(), "Missing tracked screenshots")
    return revision, tracked


def guides():
    commands = blocks = links = 0
    images = set()
    docs = [*ROOT.glob("*.md"), *(ROOT / "docs").rglob("*.md")]
    for path in sorted(docs):
        body = path.read_text()
        for alt, ref in re.findall(r"!\[([^\]]*)\]\(([^)]+)\)", body):
            image = (path.parent / ref).resolve()
            require(
                alt.strip() and ROOT in image.parents, f"Check image in {path.name}"
            )
            name = image.relative_to(ROOT).as_posix()
            require(name in SCREENSHOTS, "Review image " + name)
            check_content(name, image.read_bytes())
            images.add(name)
        for ref in re.findall(r"\]\(([^)]+)\)", body):
            if ref.startswith("https://"):
                continue
            # A fragment-only link refers to the current guide.
            target = (path.parent / (ref.partition("#")[0] or path.name)).resolve()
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
    require(images == SCREENSHOTS.keys(), "Unreferenced screenshots")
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
