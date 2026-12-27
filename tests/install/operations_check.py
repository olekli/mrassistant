"""Local offline backup, restart, rollback, private data and admission checks."""

import errno
import contextlib
import socket
import io
from pathlib import Path
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy/render"))
sys.path.insert(0, str(ROOT / "deploy/operations"))
from store import Error, atomic, digest
import compatibility
import tree
import volumes
import diagnostics
from bundle import build
from cluster import ipv4_node


def archive(items):
    result = io.BytesIO()
    with tarfile.open(fileobj=result, mode="w:gz") as tg:
        for path, kind, data in items:
            info = tarfile.TarInfo(path)
            info.type = kind
            info.mode = 0o7777
            if kind == tarfile.SYMTYPE:
                info.linkname = data.decode()
            elif kind == tarfile.REGTYPE:
                info.size = len(data)
            tg.addfile(info, io.BytesIO(data))
    result.seek(0)
    return result


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.rows = [
            ("files", tarfile.DIRTYPE, b""),
            ("files/one", tarfile.REGTYPE, b"1"),
            ("files/two", tarfile.REGTYPE, b"2"),
            ("link", tarfile.SYMTYPE, b"files/one"),
        ]

    def test_full_journal_device(self):
        state = self.root / "journal.json"
        atomic(state, b"committed")
        with patch("store.os.fsync", side_effect=OSError(errno.ENOSPC, "full")):
            with self.assertRaises(OSError) as exc:
                atomic(state, b"incomplete")
        self.assertEqual(exc.exception.errno, errno.ENOSPC)
        self.assertEqual(list(self.root.iterdir()), [state])
        self.assertEqual(state.read_bytes(), b"committed")
        atomic(state, b"recovered")

    def test_changed_node_and_dual_stack(self):
        internal = dict(type="InternalIP", address="192.168.3.9")
        block = "10.42.1.0/24"
        node = dict(
            status=dict(addresses=[internal]),
            spec=dict(podCIDR=block, podCIDRs=[block]),
        )
        ipv4_node(node, internal["address"], "10.42.0.0/16")
        with self.assertRaisesRegex(Error, "address changed"):
            ipv4_node(node, "192.168.3.8", "10.42.0.0/16")
        for bad in ["fd00::/64", "10.43.1.0/24"]:
            with self.subTest(bad=bad), self.assertRaisesRegex(Error, "IPv4-only"):
                node["spec"]["podCIDRs"] = [block, bad]
                ipv4_node(node, internal["address"], "10.42.0.0/16")
        node["spec"]["podCIDRs"] = [block]
        node["status"]["addresses"].append(dict(type="InternalIP", address="fd00::2"))
        with self.assertRaisesRegex(Error, "IPv4-only"):
            ipv4_node(node, internal["address"], "10.42.0.0/16")

    def test_interruption(self):
        nonce = "a" * 32
        tree.unpack(self.root, archive(self.rows[:2]), nonce)
        one = self.root / "files/one"
        self.assertEqual(one.stat().st_mode & 0o7777, 0o700)
        inode = one.stat().st_ino
        (self.root / (".mra-incomplete-" + nonce)).write_bytes(b"partial")
        with self.assertRaises(ValueError):
            tree.unpack(self.root, archive(self.rows))
        tree.unpack(self.root, archive(self.rows), nonce)
        self.assertEqual((self.root / "link").read_bytes(), b"1")
        self.assertEqual(inode, one.stat().st_ino)
        self.assertEqual((self.root / "files/two").read_bytes(), b"2")
        before = tree.fingerprint(self.root)
        tree.unpack(self.root, archive(self.rows), nonce)
        self.assertEqual(before, tree.fingerprint(self.root))
        one.write_bytes(b"irreconcilable")
        with self.assertRaises(ValueError):
            tree.unpack(self.root, archive(self.rows), nonce)
        self.assertEqual(one.read_bytes(), b"irreconcilable")

    def test_links_and_filenames(self):
        for row in [
            ("../bad", tarfile.REGTYPE, b""),
            ("/file", tarfile.REGTYPE, b""),
            ("link", tarfile.SYMTYPE, b"../outside"),
            ("bad", tarfile.FIFOTYPE, b""),
            ("bad", tarfile.LNKTYPE, b""),
        ]:
            with self.subTest(row=row), self.assertRaises(ValueError):
                tree.unpack(self.root, archive([row]))
        with self.assertRaises(ValueError):
            tree.unpack(
                self.root,
                archive(
                    [
                        ("alias", tarfile.SYMTYPE, b"x"),
                        ("alias/write", tarfile.REGTYPE, b"bad"),
                    ]
                ),
            )

    def test_changed_rows_same_count(self):
        base = dict(
            databases={"db": {"t": 1}}, fingerprints={"db": {"t": digest("one")}}
        )
        db = SimpleNamespace(
            ns="db", inventory=lambda: ({"t": 1}, {"t": digest("one")})
        )
        self.assertEqual(volumes.Pg.verify(db, base), 1)
        db.inventory = lambda: ({"t": 1}, {"t": digest("two")})
        with self.assertRaisesRegex(Error, "contents"):
            volumes.Pg.verify(db, base)

    def test_rollback(self):
        meta = build.compatibility()
        live = dict(
            meta,
            images={"postgres": {"ref": "pinned"}},
            platform="linux/arm64",
            version="0.2.0-rc.2",
        )
        target = dict(live, version="0.2.0-rc.1")
        current = dict(schema=live["schema"], release=digest(live))
        a = SimpleNamespace(
            base=self.root,
            state=current,
            s={},
            release=SimpleNamespace(id=digest(target), data=target, roles=["postgres"]),
        )
        atomic(self.root / "last-applied.json", dict(release=live, site={}))
        same_version = dict(live, images={"postgres": {"ref": "other"}})
        rebuilt = SimpleNamespace(
            id=digest(same_version), data=same_version, roles=["postgres"]
        )
        self.assertTrue(
            compatibility.check(SimpleNamespace(**(vars(a) | {"release": rebuilt})))
        )
        self.assertFalse(
            compatibility.check(
                SimpleNamespace(
                    **(
                        vars(a)
                        | {"release": SimpleNamespace(id=digest(live), data=live)}
                    )
                )
            )
        )
        with self.assertRaises(Error):
            compatibility.check(a, rollback=True)
        a.state["previous"] = dict(verified=True, release=a.release.id, site=digest({}))
        with self.assertRaises(Error):
            compatibility.check(a)
        self.assertTrue(compatibility.check(a, rollback=True))
        for change in (
            dict(schema=meta["schema"] - 1),
            dict(images={"postgres": {"ref": "changed"}}),
            dict(storage={}),
            dict(protocol={}),
            dict(platform="linux/amd64"),
        ):
            a.release.data = {**target, **change}
            a.release.id = a.state["previous"]["release"] = digest(a.release.data)
            with self.subTest(case=list(change)), self.assertRaises(Error):
                compatibility.check(a, rollback=True)

    def test_persistent_name_hint(self):
        with (
            patch("diagnostics.ssl.create_default_context"),
            patch("diagnostics.http.client.HTTPSConnection") as https,
            self.assertRaisesRegex(Error, "private DNS and persistent host entries"),
        ):
            https.return_value.request.side_effect = socket.gaierror()
            diagnostics.fetch("assistant.test", "/health", self.root)

    def test_workload_hints(self):
        site = SimpleNamespace(
            state={},
            s=dict(
                mail=dict(primary="disabled", smtp="disabled"),
                models=dict(background="off", embeddings="disabled"),
                sessions=dict(providers=[]),
                git=dict(mode="disabled"),
            ),
        )
        desired = {
            "Deployment/app/sync": dict(kind="Deployment", spec=dict(replicas=1))
        }
        for reason, hint in [
            ("ErrImageNeverPull", "images verify and images import"),
            ("ContainerCreating", "Check Pod events"),
        ]:
            waiting = dict(reason=reason, message="private unfiltered detail")
            item = dict(name="init", state=dict(waiting=waiting), restartCount=0)
            pods = dict(items=[dict(status=dict(initContainerStatuses=[item]))])
            kube = SimpleNamespace(get=lambda *a: {}, json=lambda *a: pods)
            out = io.StringIO()
            with (
                self.subTest(reason=reason),
                patch("diagnostics.render", return_value=desired),
                patch("diagnostics.summary"),
                contextlib.redirect_stdout(out),
                self.assertRaisesRegex(Error, hint),
            ):
                diagnostics.status(site, kube, "doctor")
            self.assertIn(reason, out.getvalue())
            self.assertNotIn(waiting["message"], out.getvalue())

    def test_redacted_status(self):
        def run(*a, **kwargs):
            return SimpleNamespace(stdout=b"[123,true,null,false]")

        kube = SimpleNamespace(cmd=run)
        self.assertEqual(diagnostics.counters(kube), [123, True, None, False])
        kube.cmd = lambda *a, **kw: SimpleNamespace(
            stdout=b'[123,"personal subject",null,false]'
        )
        with self.assertRaises(Error):
            diagnostics.counters(kube)


if __name__ == "__main__":
    unittest.main()
