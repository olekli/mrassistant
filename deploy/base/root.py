"""Initialize only an empty pair of private volumes. Refuse mismatched markers."""

import os
from pathlib import Path
import stat
import sys
import uuid

os.umask(0o077)
identity = str(uuid.UUID(sys.argv[1]))


def private(p):
    p.mkdir(mode=0o700, exist_ok=True)
    st = p.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o007:
        sys.exit("Unexpected private directory. Verify ownership before proceeding.")
    # fsGroup can add group bits when remounting an existing claim.
    p.chmod(0o700)


def bind(p, name):
    private(p)
    marker = p / name
    if marker.is_symlink():
        sys.exit("Invalid marker")
    if not marker.exists():
        if list(p.iterdir()):
            sys.exit("Missing marker on non-empty storage. Restore a matched pair.")
        temporary = p / (name + ".pending")
        with temporary.open("x") as f:
            f.write(identity + "\n")
            f.flush()
            os.fsync(f.fileno())
        temporary.replace(marker)
    st = marker.stat()
    if (
        st.st_uid != os.geteuid()
        or st.st_nlink != 1
        or not stat.S_ISREG(st.st_mode)
        or marker.read_text().strip() != identity
    ):
        sys.exit("Storage belongs to another installation")
    marker.chmod(0o600)


bind(Path("/runtime/home"), ".prototype")
source = Path("/mail/source")
bind(source, ".installation")
for d in ("contexts", "maildir", "index"):
    private(source / d)
(source / "mail-sync.lock").touch(mode=0o600)
private(Path("/adapter/socket"))
