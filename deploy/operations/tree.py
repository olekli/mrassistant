"""Byte-preserving volume streams. Only directories, private files and safe relative links."""

import hashlib
import os
from pathlib import Path
import stat
import shutil
import re
import sys
import tarfile


def members(root):
    for parent, dirs, names in os.walk(root, followlinks=False, onerror=fail):
        for name in sorted(dirs + names):
            p = Path(parent) / name
            st = p.lstat()
            if stat.S_ISSOCK(st.st_mode):
                continue
            if not (
                stat.S_ISDIR(st.st_mode)
                or stat.S_ISREG(st.st_mode)
                or stat.S_ISLNK(st.st_mode)
            ):
                raise ValueError("Unexpected device or pipe")
            if p.is_symlink() and (
                os.path.isabs(os.readlink(p)) or not p.resolve().is_relative_to(root)
            ):
                raise ValueError("Non-portable symlink")
            yield p


def fail(e):
    raise e


def pack(root):
    with tarfile.open(
        fileobj=sys.stdout.buffer, mode="w|gz", dereference=False
    ) as archive:
        for path in members(root):
            # A streaming restore cannot seek backwards for hardlinks.
            # Store a second regular file rather than follow any symlink.
            archive.inodes.clear()
            archive.add(path, arcname=path.relative_to(root), recursive=False)


def safe(member, seen):
    path = Path(member.name)
    if path.is_absolute() or not path.parts or ".." in path.parts or path in seen:
        raise ValueError("Invalid archive member")
    for parent in path.parents:
        if parent in seen and not seen[parent]:
            raise ValueError("Archive descends through a link or file")
    seen[path] = member.isdir()
    if member.issym():
        if (
            os.path.isabs(member.linkname)
            or ".." in Path(os.path.normpath(path.parent / member.linkname)).parts
        ):
            raise ValueError("Invalid relative link")
    elif member.islnk():
        raise ValueError("Unexpected hard link")
    elif not (member.isdir() or member.isfile()):
        raise ValueError("Unsafe member type")
    member.mode &= 0o777
    return member


def signature(rows):
    h = hashlib.sha256()
    for name, value in sorted(rows):
        h.update(os.fsencode(name) + b"\x00" + value + b"\x00")
    return h.hexdigest()


def content(stream):
    return b"f" + hashlib.file_digest(stream, "sha256").digest()


def fingerprint(root):
    rows = []
    for p in members(root):
        if p.is_symlink():
            value = b"l" + os.fsencode(os.readlink(p))
        elif p.is_dir():
            value = b"d"
        else:
            with p.open("rb") as f:
                value = content(f)
        rows.append((str(p.relative_to(root)), value))
    return signature(rows)


def sync(parent):
    d = os.open(parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(d)
    finally:
        os.close(d)


def unpack(root, stream, nonce=None):
    """Retry a journaled import without overwriting pre-existing members."""
    if nonce is not None and not re.fullmatch("[a-f0-9]{32}", nonce):
        raise ValueError("Invalid nonce")
    if nonce is None and any(root.iterdir()):
        raise ValueError("Expected an empty new volume")
    stage = root / (".mra-incomplete-" + (nonce or os.urandom(16).hex()))
    if os.path.lexists(stage):
        if not stat.S_ISREG(stage.lstat().st_mode):
            raise ValueError("Unexpected staging path")
        stage.unlink()
    seen = {}
    with tarfile.open(fileobj=stream, mode="r|gz") as archive:
        for member in archive:
            safe(member, seen)
            rel = Path(member.name)
            dest = root / rel
            if (
                dest == stage
                or (rel.parent.parts and not seen.get(rel.parent))
                or not dest.parent.resolve(strict=True).is_relative_to(root)
            ):
                raise ValueError("Missing or invalid directory")
            exists = os.path.lexists(dest)
            if member.isdir():
                if exists and not stat.S_ISDIR(dest.lstat().st_mode):
                    raise ValueError("Expected private directory")
                dest.mkdir(mode=0o700, exist_ok=True)
            elif member.issym():
                if exists:
                    if not dest.is_symlink() or os.readlink(dest) != member.linkname:
                        raise ValueError("Changed symlink")
                else:
                    dest.symlink_to(member.linkname)
            else:
                reader = archive.extractfile(member)
                if exists:
                    if not stat.S_ISREG(dest.lstat().st_mode):
                        raise ValueError("Changed file type")
                    with dest.open("rb") as f:
                        if content(reader) != content(f):
                            raise ValueError("Changed file")
                else:
                    with stage.open("xb") as f:
                        shutil.copyfileobj(reader, f)
                        f.flush()
                        os.fchmod(f.fileno(), 0o600 | (member.mode & 0o100))
                        os.fsync(f.fileno())
                    os.link(stage, dest)
                    stage.unlink()
            sync(dest.parent)
    sync(root)
    # Consume gzip trailer and any pending Kubernetes stream bytes.
    while stream.read(1024 * 1024):
        pass


if __name__ == "__main__":
    os.umask(0o077)
    try:
        root = Path(sys.argv[2]).resolve(strict=True)
        if sys.argv[1] == "pack":
            pack(root)
        elif sys.argv[1] == "fingerprint":
            print(fingerprint(root))
        elif sys.argv[1] == "unpack":
            unpack(root, sys.stdin.buffer, sys.argv[3] if len(sys.argv) > 3 else None)
        else:
            sys.exit(2)
    except Exception as exc:
        sys.exit("Volume stream failed · " + type(exc).__name__)
