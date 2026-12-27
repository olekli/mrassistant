"""Install only the Linux CLI, sandbox helpers and rg from the SHA-512 pinned npm tarball."""

import base64
import hashlib
import platform
import shutil
import tarfile
import tempfile
import urllib.request
from pathlib import Path, PurePosixPath

VERSION = "0.172.0"
PINS = {
    "aarch64": (
        "arm64",
        "qLH5VdeTkPlknWgKkU11IlGMyyxKXp9vcj65libT3Zp4P3Kt7gEbK4YDXlDBqWtA09+fGnIUpWERs6BaNo86DA==",
    ),
    "x86_64": (
        "x64",
        "YJq6Wz3PFXV5LZ0OQc3/o+gpM3pLmQ/8n8uM2zF/m0O/8zED+uSPT8Ln1KGRrqR8Q6eon9YdWlhueAunVTZ+eg==",
    ),
}


def install(directory):
    machine = platform.machine()
    arch, expected = PINS[machine]
    url = f"https://registry.npmjs.org/@openai/codex/-/codex-{VERSION}-linux-{arch}.tgz"
    prefix = PurePosixPath(f"package/vendor/{machine}-unknown-linux-musl")
    with tempfile.TemporaryFile() as temp:
        with urllib.request.urlopen(url, timeout=120) as stream:
            shutil.copyfileobj(stream, temp)
        temp.seek(0)
        if hashlib.file_digest(temp, "sha512").digest() != base64.b64decode(expected):
            raise ValueError("Codex package digest mismatch")
        temp.seek(0)
        with tarfile.open(fileobj=temp, mode="r:gz") as tg:
            for entry in tg:
                path = PurePosixPath(entry.name)
                if (
                    path.parent == prefix / "bin" and path.name.startswith("codex")
                ) or path == prefix / "codex-path/rg":
                    if not entry.isfile():
                        raise ValueError("Expected a regular executable")
                    target = directory / path.name
                    with target.open("xb") as f, tg.extractfile(entry) as source:
                        shutil.copyfileobj(source, f)
                    target.chmod(0o755)
    for name in ("codex", "rg"):
        if not (directory / name).is_file():
            raise ValueError("Incomplete Linux CLI")


if __name__ == "__main__":
    install(Path("/usr/local/bin"))
