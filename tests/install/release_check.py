"""Offline release checks. No sockets, Docker or operator credentials."""

import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy/render"))
sys.path.insert(0, str(ROOT / "release"))
from bundle import Error, build, verify
from check import SCREENSHOTS, check_content


def encoded(value):
    return json.dumps(value, sort_keys=True).encode()


class Artifacts(unittest.TestCase):
    def test_only_reviewed_reader_captures_are_accepted(self):
        name = "docs/screenshots/triage.png"
        image = (ROOT / name).read_bytes()
        self.assertEqual(check_content(name, image), SCREENSHOTS[name])
        with self.assertRaisesRegex(ValueError, "Review screenshot"):
            check_content(name, image + b"additional data")
        for path in ("docs/screenshots/other.png", "triage.png", "docs/reader.md"):
            with (
                self.subTest(path=path),
                self.assertRaisesRegex(ValueError, "Review binary"),
            ):
                check_content(path, image)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.oci = self.root / "probe.oci.tar"

    def image(
        self, *, extra=None, duplicate=False, link=False, external=False, corrupt=False
    ):
        items = {"oci-layout": encoded(dict(imageLayoutVersion="1.0.0"))}

        def descriptor(kind, data):
            checksum = hashlib.sha256(data).hexdigest()
            items["blobs/sha256/" + checksum] = data
            return dict(
                digest="sha256:" + checksum,
                size=len(data),
                mediaType="application/vnd.oci.image." + kind,
            )

        platform = dict(os="linux", architecture="arm64")
        layer = descriptor("layer.v1.tar+gzip", b"fixture layer bytes")
        if external:
            layer["urls"] = ["https://example.invalid/fixture"]
        if corrupt:
            items[next(reversed(items))] = b"x" * layer["size"]
        conf = descriptor("config.v1+json", encoded(platform))
        manifest = descriptor(
            "manifest.v1+json",
            encoded(dict(schemaVersion=2, config=conf, layers=[layer])),
        )
        manifest.update(
            platform=platform,
            annotations={
                "io.containerd.image.name": build.TAG + "probe:" + build.VERSION
            },
        )
        items["index.json"] = encoded(dict(schemaVersion=2, manifests=[manifest]))
        if extra:
            items[extra] = b"extra data"
        with tarfile.open(self.oci, "w:") as tg:
            for name, value in items.items():
                entry = tarfile.TarInfo(name)
                entry.size = len(value)
                if link and name == "index.json":
                    entry.type = tarfile.SYMTYPE
                    entry.size = 0
                    entry.linkname = "oci-layout"
                tg.addfile(entry, io.BytesIO(value))
                if duplicate:
                    tg.addfile(entry, io.BytesIO(value))

    def test_self_contained_inventory(self):
        self.image()
        result = build.inspect(self.oci, "probe", "arm64")
        self.assertEqual(
            result["sha256"], hashlib.sha256(self.oci.read_bytes()).hexdigest()
        )
        self.assertEqual(result["bytes"], self.oci.stat().st_size)
        self.assertTrue(result["ref"].startswith(build.TAG + "probe@sha256:"))
        for role, arch in [("wrong", "arm64"), ("probe", "amd64")]:
            with self.assertRaises(ValueError):
                build.inspect(self.oci, role, arch)
        symlink = self.root / "link.tar"
        symlink.symlink_to(self.oci)
        with self.assertRaises(ValueError):
            build.inspect(symlink, "probe", "arm64")

    def test_unexpected_content(self):
        for args in [
            dict(link=True),
            dict(duplicate=True),
            dict(extra="../extra"),
            dict(extra="blobs/sha256/" + "a" * 64),
            dict(external=True),
            dict(corrupt=True),
        ]:
            with self.subTest(case=list(args)), self.assertRaises(ValueError):
                self.image(**args)
                build.inspect(self.oci, "probe", "arm64")

    def test_pinned_key_and_signature(self):
        def public(k):
            return k.public_key().public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )

        key = Ed25519PrivateKey.generate()
        data = {"version": build.VERSION}
        path = self.root / "release.json"
        path.write_bytes(encoded(data))
        path.with_suffix(".json.sig").write_bytes(key.sign(path.read_bytes()))
        self.assertEqual(verify(public(key), path), data)
        with self.assertRaises(Error):
            verify(public(Ed25519PrivateKey.generate()), path)
        path.write_bytes(encoded(data) + b"\n")
        with self.assertRaises(Error):
            verify(public(key), path)

    def test_no_test_assets_in_build_context(self):
        for role in (*build.CORE, *build.BUNDLED, *build.EXTRAS, *build.SESSIONS):
            with tempfile.TemporaryDirectory() as name:
                target = Path(name)
                build.context(role, target)
                for f in target.rglob("*"):
                    rel = f.relative_to(target)
                    self.assertFalse(
                        any(
                            x in ("tests", "test", "fixtures", ".git", "target")
                            for x in rel.parts
                        ),
                        str(rel),
                    )
                    self.assertNotIn(
                        f.name,
                        {
                            "auth.json",
                            "site.yaml",
                            "binding.json",
                            "lab.pass",
                            "fixture_start.py",
                        },
                    )
                    self.assertFalse(f.is_symlink())


if __name__ == "__main__":
    unittest.main()
