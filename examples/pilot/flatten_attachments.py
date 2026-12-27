"""Explicit, local migration of the old one-directory-per-attachment layout."""

import contextlib
import errno
import fcntl
import os
import re
import stat
from pathlib import Path

from attachment_downloads import host_folder, mirror, numbered_name


def _move(parent, folder, name):
    source = os.stat(name, dir_fd=folder, follow_symlinks=False)
    if not stat.S_ISREG(source.st_mode) or source.st_nlink != 1 or source.st_uid != os.getuid():
        return False
    try:
        numbered_name(name, 1)
    except ValueError:
        return False
    for copy in range(1, 10000):
        target = numbered_name(name, copy)
        try:
            # link never overwrites an existing name, including on a
            # case-insensitive filesystem. Keep dates and extended attributes.
            os.link(name, target, src_dir_fd=folder, dst_dir_fd=parent, follow_symlinks=False)
        except FileExistsError:
            continue
        if not all(
            os.path.samestat(source, os.stat(path, dir_fd=fd, follow_symlinks=False))
            for fd, path in ((parent, target), (folder, name))
        ):
            raise OSError("File changed during migration, original retained")
        os.unlink(name, dir_fd=folder)
        return True
    return False


def flatten(host, context):
    if not re.fullmatch(r"[a-z0-9_-]{1,64}", context):
        raise ValueError("Invalid context name")
    parts = ["mrassistant-artifacts", host_folder(host), context, "files", "attachments"]
    path = Path.home().joinpath(*parts)
    moved = skipped = 0
    with contextlib.ExitStack() as stack:
        # Open existing directories only. An unknown context must create nothing.
        parent = os.open(Path.home(), mirror.DIRECTORY)
        stack.callback(os.close, parent)
        for part in parts:
            parent = os.open(part, mirror.DIRECTORY, dir_fd=parent)
            stack.callback(os.close, parent)
        fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for token in sorted(os.listdir(parent)):
            if not mirror.DIGEST.fullmatch(token):
                continue
            try:
                folder = os.open(token, mirror.DIRECTORY, dir_fd=parent)
            except OSError:
                skipped += 1
                continue
            try:
                for name in sorted(os.listdir(folder)):
                    if name.startswith("."):
                        continue
                    if _move(parent, folder, name):
                        moved += 1
                    else:
                        skipped += 1
                if os.path.samestat(os.fstat(folder), os.stat(token, dir_fd=parent, follow_symlinks=False)):
                    try:
                        os.rmdir(token, dir_fd=parent)
                    except OSError as error:
                        if error.errno != errno.ENOTEMPTY:
                            raise
            finally:
                os.close(folder)
    print(f"Moved {moved} files into {path}. Skipped {skipped} entries.")
    return 0
