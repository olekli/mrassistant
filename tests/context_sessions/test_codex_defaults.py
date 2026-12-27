"""Use throwaway homes to exercise the /model save and recovery boundary."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "context-services"), str(ROOT / "examples/context-runtime")]
import codex_bridge as cb


class ModelDefaults(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        root = Path(area.name)
        self.home = root / "home"
        self.scratch = root / "scratch"
        self.scratch.mkdir()
        self.config = self.home / "config.toml"
        history = root / "history"
        history.mkdir()
        self.retained = history / cb.DEFAULTS
        for override in (
            patch.object(cb, "HISTORY", history),
            patch.dict(os.environ, CODEX_HOME=str(self.home)),
        ):
            override.start()
            self.addCleanup(override.stop)
        cb.config(self.home)
        self.initial = self.config.read_bytes()
        self.bridge = cb.Bridge(None, [])
        self.bridge.send = AsyncMock()
        self.choice = {"model": "gpt-6.2-sol", "model_reasoning_effort": "high"}
        self.params = dict(
            edits=[
                dict(keyPath=k, value=v, mergeStrategy="replace") for k, v in self.choice.items()
            ],
            reloadUserConfig=True,
            expectedVersion=None,
            filePath=None,
        )
        self.req = dict(id=45, method="config/batchWrite", params=self.params)
        self.failed = dict(
            id=45,
            error=dict(
                code=-32603,
                message=f"failed to persist config.toml: failed to persist config at {self.config}",
            ),
        )
        self.ok = dict(id=45, result=dict(status="ok", filePath=str(self.config), version="v"))

    def test_only_plugin_cache_and_staging_use_the_private_scratch_directory(self):
        cb.isolate_plugin_cache(self.home, self.scratch)
        cache = (self.home / "plugins").resolve().parent
        self.assertEqual(cache.parent, self.scratch)
        self.assertEqual(cache.stat().st_mode & 0o777, 0o700)
        for folder in (".tmp", "plugins"):
            self.assertEqual((self.home / folder).resolve(strict=True), cache / folder)
        self.assertEqual(self.config.resolve(), self.config)
        self.assertEqual(self.config.read_bytes(), self.initial)
        self.assertEqual((self.home / "sessions").resolve(), cb.HISTORY / "sessions")
        self.assertEqual(
            (self.home / "archived_sessions").resolve(), cb.HISTORY / "archived_sessions"
        )

    def test_plugin_cache_does_not_follow_a_preexisting_link(self):
        (self.home / ".tmp").symlink_to(cb.HISTORY)
        with self.assertRaises(FileExistsError):
            cb.isolate_plugin_cache(self.home, self.scratch)
        self.assertEqual((self.home / ".tmp").readlink(), cb.HISTORY)
        self.assertFalse((cb.HISTORY / "plugins").exists())

    def test_only_model_edits_are_eligible(self):
        for diff in (
            {"filePath": "/work/config.toml"},
            {"expectedVersion": "changed"},
            {"edits": self.params["edits"] + [dict(keyPath="approval_policy", value="never")]},
            {"edits": self.params["edits"][:1] * 2},
            {"edits": [dict(e, mergeStrategy="upsert") for e in self.params["edits"]]},
            {"edits": [dict(e, value='x"\n[features]') for e in self.params["edits"]]},
        ):
            self.assertIsNone(cb.model_choice(dict(self.params, **diff)))

    def test_corrupted_or_linked_preference_does_not_change_config(self):
        for value in (
            dict(self.choice, model='a"\napproval_policy = "never'),
            dict(self.choice, model_reasoning_effort="unrecognized"),
            dict(self.choice, cli_auth_credentials_store="keyring"),
            None,
            "x" * 1024,
        ):
            self.retained.write_text(json.dumps(value))
            cb.config(self.home)
            self.assertEqual(self.config.read_bytes(), self.initial)
        self.retained.unlink()
        target = self.home / "other"
        target.write_text(json.dumps(self.choice))
        self.retained.symlink_to(target)
        cb.config(self.home)
        self.assertEqual(self.config.read_bytes(), self.initial)

    async def test_native_success_saves_only_validated_settings(self):
        self.bridge.track_save(self.req, self.params)
        self.config.write_bytes(
            cb.model_lines(self.choice).encode() + self.initial + b'\n[tui]\ntheme = "dark"\n'
        )
        self.assertEqual(await self.bridge.finish_save(self.ok), self.ok)
        self.bridge.send.assert_not_awaited()
        self.assertEqual(json.loads(self.retained.read_bytes()), self.choice)
        self.assertEqual(self.retained.stat().st_mode & 0o777, 0o600)
        cb.config(self.home)
        self.assertEqual(
            self.config.read_bytes(), cb.model_lines(self.choice).encode() + self.initial
        )

    async def test_failed_replace_reloads_once_and_preserves_every_other_setting(self):
        self.config.write_bytes(
            b'model = "old"\nmodel_reasoning_effort = "low"\n'
            + self.initial
            + b'\n[tui]\ntheme = "dark"\n'
        )
        before = cb.tomllib.loads(self.config.read_text())
        self.bridge.track_save(self.req, self.params)
        self.assertIsNone(await self.bridge.finish_save(self.failed))
        self.bridge.send.assert_awaited_once_with(self.req)
        self.assertIsNone(self.req["params"]["expectedVersion"])
        self.assertEqual(cb.tomllib.loads(self.config.read_text()), before | self.choice)
        self.assertFalse(self.retained.exists())
        self.assertEqual(await self.bridge.finish_save(self.failed), self.failed)
        self.assertFalse(self.retained.exists())
        self.assertFalse(self.bridge.saves)
        self.bridge.send.assert_awaited_once()

    async def test_other_errors_never_retry(self):
        for error in (
            dict(code=-32603, message="Cannot reload settings"),
            dict(self.failed["error"], code=-32602),
            dict(code=-32603, message="failed to persist config at /work/config.toml"),
        ):
            self.bridge.track_save(self.req, self.params)
            failure = dict(id=45, error=error)
            self.assertEqual(await self.bridge.finish_save(failure), failure)
        self.bridge.send.assert_not_awaited()
        self.assertFalse(self.retained.exists())
        self.assertEqual(self.config.read_bytes(), self.initial)

    async def test_concurrent_edits_and_storage_failure_are_visible(self):
        self.bridge.track_save(self.req, self.params)
        other = self.initial + b'\n[tui]\ntheme = "different"\n'
        self.config.write_bytes(other)
        self.assertEqual(await self.bridge.finish_save(self.failed), self.failed)
        self.assertEqual(self.config.read_bytes(), other)
        self.bridge.send.assert_not_awaited()
        self.bridge.track_save(self.req, self.params)
        self.config.write_bytes(cb.model_lines(self.choice).encode() + other)
        with patch.object(cb, "atomic", side_effect=OSError("disk full")):
            response = await self.bridge.finish_save(self.ok)
        self.assertIn("error", response)
        self.assertNotIn("result", response)
        self.assertFalse(self.retained.exists())


if __name__ == "__main__":
    unittest.main()
