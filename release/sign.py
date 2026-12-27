#!/usr/bin/env python3
"""Offline signing helper. Never run from an untrusted source tree or a pull request."""

import argparse
import os
from pathlib import Path
import stat

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("key", type=Path, help="Protected key outside the checkout")
    parser.add_argument(
        "--new-test-key", action="store_true", help="Generate a rehearsal key only"
    )
    parser.add_argument("files", nargs="*", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    path = args.key.resolve()
    if Path(__file__).resolve().parents[1] in path.parents or args.key.is_symlink():
        parser.error("Keep the key outside the source tree")
    if args.new_test_key:
        if path.exists() or path.with_suffix(".pub").exists() or args.files:
            parser.error("Use a new name and sign in a separate invocation")
        private = Ed25519PrivateKey.generate()
        with path.open("xb") as f:
            f.write(
                private.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            )
        with path.with_suffix(".pub").open("xb") as f:
            f.write(
                private.public_key().public_bytes(
                    serialization.Encoding.PEM,
                    serialization.PublicFormat.SubjectPublicKeyInfo,
                )
            )
        return
    info = path.stat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
        or info.st_nlink != 1
        or not args.files
    ):
        parser.error("Use an owner-only signing key and specify the files to sign")
    key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        parser.error("Use an Ed25519 signing key")
    for p in args.files:
        if not p.is_file() or p.is_symlink() or p.stat().st_size > 64 * 1024 * 1024:
            parser.error("Sign only regular manifests up to 64 MiB")
        sig = key.sign(p.read_bytes())
        with p.with_name(p.name + ".sig").open("xb") as f:
            f.write(sig)


if __name__ == "__main__":
    main()
