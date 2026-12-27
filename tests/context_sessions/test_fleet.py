"""Model activity, catalog integrity and provisioning faults without providers or a cluster."""

import copy
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "context-services"), str(ROOT / "examples/context-runtime")]
import model_activity as model
from mra_sessions.common import Fault, encode, new_id
from mra_sessions import manager, provisioner


class Activity(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        replacement = patch.object(model, "PATH", Path(self.home.name) / "activity")
        replacement.start()
        self.addCleanup(replacement.stop)
        self.tracker = model.Activity()
        self.tracker.running = True
        self.assertEqual(self.tracker.state(), "unknown")
        self.tracker.ready()
        self.assertEqual(self.tracker.state(), "idle")

    def test_interleaving_and_no_text(self):
        update = self.tracker.observe
        update(
            True,
            dict(method="turn/start", id=4, params=dict(input="never expose this")),
        )
        self.assertEqual(model.snapshot()["state"], "working")
        update(False, dict(method="turn/started", params=dict(turnId="first")))
        update(False, dict(id=4, result=dict(turnId="first")))
        update(
            False,
            dict(
                method="item/tool/requestUserInput", id=10, params=dict(turnId="first")
            ),
        )
        self.assertEqual(model.snapshot()["state"], "waiting")
        update(False, dict(method="platformCredentials/resolve", id=11))
        update(True, dict(id=10, result={"answer": "never expose this"}))
        self.assertEqual(model.snapshot()["state"], "working")
        update(False, dict(method="turn/completed", params=dict(turn=dict(id="first"))))
        after = model.snapshot()
        self.assertEqual(after["state"], "idle")
        self.assertEqual(after["revision"], 6)
        self.assertEqual(set(after), {"state", "revision", "stream", "seq"})
        self.assertNotIn("first", str(after))
        self.assertNotIn("expose", str(after))
        update(True, dict(method="turn/start", id=22))
        update(False, dict(method="turn/started", params=dict(turnId="one")))
        update(False, dict(method="turn/completed", params=dict(turnId="one")))
        self.assertEqual(model.snapshot()["state"], "working")
        update(False, dict(id=22, result=dict(turn=dict(id="one"))))
        self.assertEqual(model.snapshot()["state"], "idle")
        self.assertGreater(model.snapshot()["revision"], after["revision"])

    def test_stale_or_invalid_cannot_authorize_stop(self):
        previous = model.snapshot()
        for data in [
            b"{}",
            b"wrong",
            encode(dict(previous, seq=time.monotonic_ns() - 15000000000)),
            encode(dict(previous, state="bad")),
            encode(dict(previous, stream="bad")),
        ]:
            model.PATH.write_bytes(data)
            self.assertIsNone(model.snapshot())
        model.PATH.unlink()
        model.PATH.symlink_to(os.devnull)
        self.assertIsNone(model.snapshot())

    def test_only_confirmed_completions_release_work(self):
        update = self.tracker.observe
        for turn in ("a", "b"):
            update(False, dict(method="turn/started", params=dict(turnId=turn)))
        update(False, dict(method="turn/failed", params=dict(turnId="a")))
        self.assertEqual(model.snapshot()["state"], "working")
        update(False, dict(method="turn/interrupted", params=dict(turnId="b")))
        self.assertEqual(model.snapshot()["state"], "idle")
        update(True, dict(method="turn/start", id=17))
        update(False, dict(id=17, result={}))
        self.assertEqual(model.snapshot()["state"], "working")
        update(False, dict(method="turn/cancelled", params={}))
        self.assertEqual(model.snapshot()["state"], "idle")


class Registry(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.m = manager.Manager(
            dict(
                version=2,
                node="node",
                images={
                    k: k + "@sha256:" + v * 64
                    for k, v in (("codex", "a"), ("vibe", "b"))
                },
            ),
            self.api,
            Mock(),
            Mock(),
        )
        self.addCleanup(self.m.executor.shutdown)
        self.w = new_id()
        self.row = dict(
            workspace=self.w,
            generation=new_id(),
            namespace=new_id(),
            providers=["codex", "vibe"],
            revision=1,
            register=False,
            claims={
                k: dict(uid=new_id(), volume="pvc-" + new_id())
                for k in ("workspace", "codex-history", "vibe-history")
            },
        )
        self.base = dict(complete=True, revision=9, count=1, workspaces=[self.row])
        self.m.receive_registry(dict(registry=self.base), {})

    def test_missing_stale_incomplete_or_conflicting_registry_never_drains(self):
        for changed in [
            dict(complete=False),
            dict(count=3),
            dict(revision=8),
            dict(workspaces=[]),
            dict(count=2, workspaces=[self.row] * 2),
            dict(workspaces=[dict(self.row, namespace=new_id())]),
            dict(workspaces=[dict(self.row, providers=["invalid"])]),
        ]:
            with self.assertRaises(Fault):
                self.m.receive_registry(dict(registry=dict(self.base, **changed)), {})
            self.assertEqual(self.m.registry, {self.w: self.row})
        changed = copy.deepcopy(self.base)
        changed["workspaces"][0]["claims"]["workspace"]["volume"] = "other"
        with self.assertRaises(Fault):
            self.m.receive_registry(dict(registry=changed), {})
        self.assertEqual(self.api.mock_calls, [])

    def test_disappearing_bound_namespace_is_quarantined(self):
        self.api.request.return_value = None
        p = provisioner.Provisioner(
            {"template": 1, "node": "node", "resources": {}}, self.api, Mock()
        )
        namespace = (
            "namespace",
            "/api/v1/namespaces",
            dict(metadata=dict(name="workspace")),
        )
        with (
            patch.object(provisioner, "render", return_value=[namespace]),
            self.assertRaisesRegex(Fault, "quarantine"),
        ):
            p.apply(
                dict(workspace=self.w, template=1),
                {"workspace": dict(identity=new_id())},
            )
        self.api.request.assert_called_once_with("GET", "/api/v1/namespaces/workspace")

    def test_manager_limit_includes_a_draining_workspace(self):
        # A complete 31-context catalog can coexist with a closing lease
        # from a previous catalog. Reject overflow without losing a binding.
        rows = [self.row]
        for _ in range(32):
            rows.append(
                dict(
                    self.row,
                    workspace=new_id(),
                    generation=new_id(),
                    namespace=new_id(),
                )
            )
        for count in (31, 32):
            batch = dict(self.base, workspaces=rows[:count], count=count)
            self.m.receive_registry(dict(registry=batch), {})
            self.assertEqual(len(self.m.registry), count)
        with self.assertRaises(Fault):
            self.m.receive_registry(
                dict(registry=dict(self.base, count=33, workspaces=rows)), {}
            )
        self.assertEqual(len(self.m.registry), 32)
        self.assertIn(self.w, self.m.registry)
        self.assertNotIn(rows[-1]["workspace"], self.m.registry)


if __name__ == "__main__":
    unittest.main()
